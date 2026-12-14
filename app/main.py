from .host_metrics import load_metrics
from .errors import safe_error
from .build import build_info
from contextlib import asynccontextmanager
from datetime import date, datetime, time as day_time, timezone, timedelta
import time
import asyncio
from contextlib import suppress
from email_validator import validate_email, EmailNotValidError
from fastapi import FastAPI, Request, Form, Query, Depends, BackgroundTasks
from typing import Literal
from fastapi.responses import RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy import String, cast, select, desc, update, delete, func
from sqlalchemy.exc import IntegrityError
from .config import settings
from .db import SessionLocal, init_db, RegistrationRequest, RegistrationReservation, RegistrationOperation, ManagedUser, AuditLog, Delivery, audit
from .security import encrypt_secret, decrypt_secret, generate_password
from .matrix import MatrixClient, MatrixError
from .mail import send_moderation_notice, send_password_notice
from .guards import csrf_token, protect_forms
from .admin_views import router, fmt_time, user_url
from .recovery import router as recovery_router
from .notifications import router as settings_router, notify_registration, registration_pause_message
from .updates import synapse_update_status
from .expiry import router as expiry_router, expire_requests, expiry_loop, cutoff
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError


async def serialize_mutations(request: Request):
    if request.method in ('POST','PUT','PATCH','DELETE'):
        async with request.app.state.mutation_lock:
            yield
    else:
        yield


def check_access(request: Request):
    from .access import allowed
    response=allowed(request)
    if response is not None:
        from fastapi import HTTPException
        raise HTTPException(303, headers={'Location':'/login'})


@asynccontextmanager
async def lifespan(app):
    app.state.mutation_lock=asyncio.Lock()
    init_db()
    await asyncio.to_thread(expire_requests)
    task = asyncio.create_task(expiry_loop())
    from .outbox import worker
    delivery_task = asyncio.create_task(worker())
    from .status_checks import worker as checks_worker
    checks_task = asyncio.create_task(checks_worker())
    try:
        yield
    finally:
        checks_task.cancel()
        with suppress(asyncio.CancelledError):
            await checks_task
        delivery_task.cancel()
        with suppress(asyncio.CancelledError):
            await delivery_task
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

app = FastAPI(title=settings.app_name, lifespan=lifespan, dependencies=[Depends(serialize_mutations), Depends(protect_forms), Depends(check_access)])
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, https_only=settings.app_base_url.startswith("https://"), same_site="lax", max_age=28800)
from .proxy import TrustedProxyMiddleware
app.add_middleware(TrustedProxyMiddleware,trusted=settings.trusted_proxies)
templates = Jinja2Templates(directory="app/templates")
templates.env.globals.update(matrix_homeserver=settings.matrix_homeserver.rstrip("/"), matrix_server_name=settings.matrix_server_name)
templates.env.globals["csrf_token"] = csrf_token
templates.env.globals["build_info"] = build_info
templates.env.globals.update(fmt_time=fmt_time, user_url=user_url)
app.include_router(router)
app.include_router(recovery_router)
app.include_router(settings_router)
from .telegram_bridge import router as telegram_router
app.include_router(telegram_router)
app.include_router(expiry_router)
from .access import router as access_router, allowed, can
from .backups import router as backup_router
app.include_router(access_router)
app.include_router(backup_router)
from .outbox import router as outbox_router
from .password_links import router as links_router
app.include_router(outbox_router)
app.include_router(links_router)
from .status_checks import router as status_router
app.include_router(status_router)
from .host_operations import router as host_router
app.include_router(host_router)
from .reports import REPORT_ACTIONS, router as reports_router
app.include_router(reports_router)

templates.env.globals['can'] = can
password_hasher = PasswordHasher()
app.mount("/static", StaticFiles(directory="app/static"), name="static")

def admin_required(request: Request):
    from .access import role
    return role(request) is not None

def login_redirect(): return RedirectResponse("/login", status_code=303)
def actor(request): return request.session.get("username", "unknown")
def client_ip(request): return request.client.host if request.client else "-"

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request): return templates.TemplateResponse("login.html", {"request": request})

@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    from .access import authenticate
    session=authenticate(username,password)
    if session:
        request.session.clear()
        request.session.update(session)
        return RedirectResponse('/',303)

    return templates.TemplateResponse(
        "login.html",
        {"request": request, "error": "Неверный логин или пароль"},
        status_code=401,
    )

@app.post("/logout")
def logout(request: Request): request.session.clear(); return RedirectResponse("/login", status_code=303)

@app.get("/")
def dashboard(request: Request):
    if not admin_required(request): return login_redirect()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    with SessionLocal() as db:
        statuses = dict(db.execute(select(RegistrationRequest.status, func.count()).group_by(RegistrationRequest.status)).all())
        errors = db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.ts >= cutoff, AuditLog.action.like("%ERROR")))
        recent_query = select(AuditLog)
        if not can(request, "requests"):
            recent_query = recent_query.where(AuditLog.action.notin_(REPORT_ACTIONS))
        recent = db.scalars(recent_query.order_by(desc(AuditLog.ts)).limit(10)).all()
    from .status_checks import load_snapshot
    snapshot=load_snapshot()
    return templates.TemplateResponse('dashboard.html',dict(request=request,statuses=statuses,errors=errors,recent=recent,
        available=snapshot.get('available',False) and int(time.time())-snapshot.get('checked_at',0)<900,users_checked_at=snapshot.get('users_checked_at'),total=snapshot.get('total'),active=snapshot.get('active'),deactivated=snapshot.get('deactivated'),seen=snapshot.get('seen'),
        checked_at=snapshot.get('checked_at'),synapse_update=snapshot.get('synapse_update',dict(version_error=True,release_error=True))))

@app.get("/request")
def request_page(request: Request):
    return templates.TemplateResponse("request.html", {"request": request,
        "pause_message": registration_pause_message()}, headers={"Cache-Control": "no-store"})

@app.post("/request")
def create_request(request: Request, background_tasks: BackgroundTasks, username: str = Form(...), displayname: str = Form(""),
                   requester: str = Form(...), password: str = Form(...),
                   password_confirm: str = Form(...)):
    def invalid(message, code=400):
        return templates.TemplateResponse("request.html", {"request": request, "error": message}, status_code=code)

    pause_message = registration_pause_message()
    if pause_message:
        return templates.TemplateResponse("request.html", {"request": request, "pause_message": pause_message},
                                          status_code=503, headers={"Cache-Control": "no-store"})

    username = username.strip().lower().lstrip("@").split(":")[0]
    if not username or len(username) > 200 or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789._=-" for c in username):
        return invalid("Недопустимый Matrix username")
    if password != password_confirm:
        return invalid("Пароли не совпадают")
    if not 8 <= len(password) <= 128:
        return invalid("Пароль должен содержать от 8 до 128 символов")
    if not requester.strip() or len(requester) > 255 or len(displayname) > 255:
        return invalid("Укажите контакт заявителя; поля имени и контакта — не более 255 символов")
    try:
        requester = validate_email(requester.strip(), check_deliverability=False).normalized
    except EmailNotValidError:
        return invalid("Укажите корректный email заявителя")
    expire_requests()
    uid = f"@{username}:{settings.matrix_server_name}"
    try:
        if MatrixClient().user_exists(uid):
            return invalid("Логин уже занят", 409)
    except MatrixError:
        return invalid("Не удалось проверить логин на сервере. Попробуйте позже", 502)
    with SessionLocal() as db:
        # Include old requests created before username reservations were introduced.
        existing = db.scalar(select(RegistrationRequest.id).where(
            RegistrationRequest.username == username,
            RegistrationRequest.status.notin_(("REJECTED", "EXPIRED"))))
        if existing is not None:
            return invalid("Заявка на этот логин уже существует", 409)
        req = RegistrationRequest(requester=requester.strip(), username=username,
                                  displayname=displayname.strip(), password_enc=encrypt_secret(password),
                                  is_admin=False, status="PENDING")
        try:
            db.add(req)
            db.flush()
            db.add(RegistrationReservation(username=username, request_id=req.id))
            audit(db, requester.strip(), "REGISTRATION_REQUEST", f"request:{req.id}", client_ip(request), f"username={username}")
            from .outbox import queue_registration
            queue_registration(db,req)
            db.commit()
        except IntegrityError:
            db.rollback()
            return invalid("Заявка на этот логин уже существует", 409)
        rid = req.id
    return templates.TemplateResponse("result.html", {"request": request, "message": f"Заявка #{rid} создана и отправлена на модерацию. После одобрения войдите с выбранным паролем. Статус уточните у администратора."})

APPROVAL_EMAIL_PREFIX = "approval-email:"
INVITE_PENDING = "Учётная запись создана. Приглашение в Global ожидает отправки."
INVITE_FAILED = "Учётная запись создана. Приглашение в Global не отправлено; можно повторить отдельно."


@app.get("/requests")
def requests_page(request: Request, status: Literal["pending", "problems", "all"] = "pending"):
    from .expiry import ttl_hours

    expire_requests()
    query = select(RegistrationRequest, Delivery).outerjoin(
        Delivery, Delivery.key == APPROVAL_EMAIL_PREFIX + cast(RegistrationRequest.id, String))
    if status == "pending":
        query = query.where(RegistrationRequest.status == "PENDING")
    elif status == "problems":
        query = query.where(RegistrationRequest.status.in_(("ERROR", "CREATING", "CREATED", "RECOVERING"))
            | ((RegistrationRequest.status == "APPROVED") & (RegistrationRequest.error_message.is_not(None)
                | Delivery.status.in_(("ERROR", "FAILED", "UNCERTAIN", "EXPIRED")))))
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        pairs = db.execute(query.order_by(RegistrationRequest.created_at, RegistrationRequest.id)).all()
        rows = [row for row, _ in pairs]
        deliveries = {row.id: delivery for row, delivery in pairs if delivery}
        ttl = timedelta(hours=ttl_hours(db))
    minutes = {
        row.id: max(0, int((row.created_at.replace(tzinfo=timezone.utc) + ttl - now).total_seconds() // 60))
        for row in rows if row.status == "PENDING"
    }
    return templates.TemplateResponse("requests.html", dict(request=request, rows=rows, status=status, minutes=minutes, deliveries=deliveries,
        now_timestamp=int(now.timestamp())))

@app.post("/requests/{rid}/approve")
def approve(request: Request, rid: int, is_admin: bool = Form(False), confirmed: bool = Form(False)):
    if is_admin and not can(request,'admin'):
        from fastapi import HTTPException
        raise HTTPException(403,'Только администратор панели может назначать администратора Matrix')
    if not admin_required(request): return login_redirect()
    expire_requests()
    with SessionLocal() as db:
        req = db.get(RegistrationRequest, rid)
        if not req or req.status not in ("PENDING", "ERROR"):
            return RedirectResponse("/requests", 303)
        if not req.password_enc:
            return templates.TemplateResponse("result.html", {"request": request,
                "message": "Пароль заявки удалён. Сверьте аккаунт с Synapse; при его отсутствии отклоните заявку и создайте новую."}, status_code=409)
        if req.created_at.replace(tzinfo=timezone.utc) <= cutoff(db):
            db.close()
            expire_requests()
            return RedirectResponse("/requests", 303)
        if is_admin and not confirmed:
            return confirm_action(request, req.username, "Создать администратора Matrix",
                "Пользователь получит права управления сервером Synapse.", {"is_admin": "true"}, "/requests")
        reservation = db.get(RegistrationReservation, req.username)
        if reservation and reservation.request_id != rid:
            req.error_message = "Этот логин зарезервирован другой заявкой. Отклоните дубликат."
            db.commit()
            return RedirectResponse("/requests", 303)
        try:
            if not reservation:
                db.add(RegistrationReservation(username=req.username, request_id=rid))
                db.flush()
            claimed = db.execute(update(RegistrationRequest).where(
                RegistrationRequest.id == rid,
                RegistrationRequest.status.in_(("PENDING", "ERROR")),
                RegistrationRequest.password_enc.is_not(None), RegistrationRequest.created_at > cutoff(db)
            ).values(status="CREATING", error_message=None), execution_options={"synchronize_session": False})
            if claimed.rowcount == 1:
                operation = db.get(RegistrationOperation, rid)
                if operation:
                    operation.started_at = int(time.time())
                else:
                    db.add(RegistrationOperation(request_id=rid, started_at=int(time.time())))
            db.commit()
        except IntegrityError:
            db.rollback()
            return RedirectResponse("/requests", 303)
        if claimed.rowcount != 1:
            return RedirectResponse("/requests", 303)
        db.refresh(req)
        uid = f"@{req.username}:{settings.matrix_server_name}"
        m = MatrixClient()
        try:
            password = decrypt_secret(req.password_enc)
            try:
                email = validate_email(req.requester, check_deliverability=False).normalized
            except EmailNotValidError:
                email = None  # Legacy applications may contain a name instead of email.
            if email:
                m.create_user(uid, password, req.displayname, is_admin, email=email)
            else:
                m.create_user(uid, password, req.displayname, is_admin)
        except Exception:
            # Do not save upstream error bodies: they may contain credentials.
            req.status = "ERROR"
            req.error_message = "Создание не подтверждено. Проверьте наличие учётной записи в Synapse перед повтором; существующая запись не будет изменена."
            audit(db, actor(request), "APPROVE_ERROR", f"request:{rid}", client_ip(request))
            db.commit()
            return RedirectResponse(f"/requests?status=problems#request-{rid}", 303)
        # Commit account creation and secret deletion before attempting the invite.
        req.password_enc = None
        if not db.scalar(select(ManagedUser).where(ManagedUser.user_id == uid)):
            db.add(ManagedUser(user_id=uid, username=req.username, displayname=req.displayname, active=True))
        req.status = "APPROVED"
        req.is_admin = is_admin
        req.decided_by = actor(request)
        req.decided_at = datetime.now(timezone.utc)
        req.error_message = INVITE_PENDING
        if email and (settings.smtp_from or settings.smtp_user):
            from .outbox import enqueue
            enqueue(db, f"{APPROVAL_EMAIL_PREFIX}{rid}", "approval", email, {"user_id": uid})
        audit(db, actor(request), "APPROVE_REGISTRATION", uid, client_ip(request), f"request={rid}")
        db.commit()
        return send_request_invite(request, db, req, m)


def send_request_invite(request, db, req, matrix):
    uid = f"@{req.username}:{settings.matrix_server_name}"
    try:
        matrix.invite_to_room(settings.global_room_id, uid, actor(request))
    except Exception:
        req.error_message = INVITE_FAILED
        action = "INVITE_ERROR"
    else:
        req.error_message = None
        action = "INVITE_USER"
    audit(db, actor(request), action, uid, client_ip(request), f"request={req.id}")
    db.commit()
    suffix = "problems" if req.error_message else "all"
    return RedirectResponse(f"/requests?status={suffix}#request-{req.id}", 303)


@app.post("/requests/{rid}/invite")
def retry_invite(request: Request, rid: int):
    if not admin_required(request): return login_redirect()
    with SessionLocal() as db:
        req = db.get(RegistrationRequest, rid)
        if not req or req.status != "APPROVED" or not req.error_message:
            return RedirectResponse("/requests", 303)
        return send_request_invite(request, db, req, MatrixClient())


@app.post("/requests/{rid}/email")
def retry_approval_email(request: Request, rid: int):
    from .guards import consume_limit
    from .outbox import requeue

    if not admin_required(request): return login_redirect()
    consume_limit("delivery-retry:" + actor(request), 10, 60)
    with SessionLocal() as db:
        delivery_id = db.scalar(select(Delivery.id).where(Delivery.key == f"{APPROVAL_EMAIL_PREFIX}{rid}"))
        requeue(db, delivery_id, actor(request))
    return RedirectResponse(f"/requests?status=all#request-{rid}", 303)


@app.post("/requests/{rid}/reject")
def reject(request: Request, rid: int, reason: str = Form("")):
    if not admin_required(request): return login_redirect()
    with SessionLocal() as db:
        req=db.get(RegistrationRequest,rid)
        if req and req.status in ("PENDING", "ERROR"):
            claimed = db.execute(update(RegistrationRequest).where(
                RegistrationRequest.id == rid, RegistrationRequest.status.in_(("PENDING", "ERROR"))
            ).values(status="REJECTED"), execution_options={"synchronize_session": False})
            if claimed.rowcount != 1:
                db.rollback()
                return RedirectResponse("/requests", 303)
            db.execute(delete(RegistrationReservation).where(RegistrationReservation.request_id == rid))
            req.status="REJECTED"; req.decided_by=actor(request); req.reject_reason=reason; req.decided_at=datetime.now(timezone.utc); req.password_enc=None
            audit(db,actor(request),"REJECT_REGISTRATION",f"request:{rid}",client_ip(request),reason); db.commit()
    return RedirectResponse("/requests",303)

def global_status(members, user_id):
    return {"join": "joined", "invite": "invited", "ban": "banned",
            "knock": "knocked", "leave": "missing", None: "missing"}.get(
                members.get(user_id), "unknown")


def local_user(user_id):
    return user_id.startswith("@") and user_id.partition(":")[2] == settings.matrix_server_name


@app.get("/users")
def users_page(request: Request, q: str = "", status: Literal["active", "deactivated", "all"] = "active",
               page: int = Query(1, ge=1),
               global_filter: Literal["off", "all", "joined", "invited", "missing"] = "off"):
    if not admin_required(request): return login_redirect()
    matrix = MatrixClient()
    try:
        data = matrix.list_users(include_deactivated=status != "active").get("users", [])
    except MatrixError:
        return templates.TemplateResponse("users.html", {"request": request, "users": [], "q": q,
            "status": status, "page": 1, "pages": 1, "total": 0,
            "error": "Не удалось получить пользователей из Synapse. Попробуйте позже."}, status_code=502)
    if status != "all":
        data = [u for u in data if bool(u.get("deactivated")) == (status == "deactivated")]
    if q.strip():
        query = q.strip().casefold()
        data = [u for u in data if query in u.get("name", "").casefold()
                or query in (u.get("displayname") or "").casefold()]
    membership = {}
    membership_error = None
    if global_filter != "off":
        try:
            members = matrix.room_membership(settings.global_room_id)
        except MatrixError:
            membership_error = "Не удалось сверить Global. Проверьте, что владелец токена панели состоит в комнате."
        else:
            membership = {u["name"]: global_status(members, u["name"]) for u in data
                          if local_user(u["name"])}
        if global_filter != "all":
            data = [u for u in data if membership.get(u["name"]) == global_filter]
    total = len(data)
    pages = max(1, (total + 49) // 50)
    page = min(page, pages)
    return templates.TemplateResponse("users.html", {"request": request, "users": data[(page-1)*50:page*50],
        "q": q, "status": status, "page": page, "pages": pages, "total": total,
        "global_filter": global_filter, "membership": membership, "membership_error": membership_error})

@app.post("/users/{user_id:path}/reset_password", include_in_schema=False)
@app.post("/users/{user_id:path}/password")
def reset_password(request: Request, user_id: str, confirmed: bool = Form(False)):
    from .password_links import issue_link
    if not confirmed:
        return confirm_action(request, user_id, "Создать ссылку для сброса пароля",
            "Старый пароль и сеансы действуют до задания нового пароля. Ссылка действует 30 минут.")
    return issue_link(request, user_id, matrix=MatrixClient())

@app.post("/users/{user_id:path}/deactivate")
def deactivate(request: Request, user_id: str, confirmed: bool = Form(False)):
    if not admin_required(request): return login_redirect()
    if not confirmed:
        return confirm_action(request, user_id, "Деактивировать пользователя",
            "Пользователь потеряет доступ к аккаунту. Это действие не является удалением всех его данных.")
    try: MatrixClient().update_user(user_id,deactivated=True); msg="деактивирован"; action="DEACTIVATE"
    except Exception as e: return templates.TemplateResponse("result.html", {"request":request,"message":"Не удалось деактивировать пользователя. Проверьте доступность Synapse."},status_code=502)
    with SessionLocal() as db: audit(db,actor(request),action,user_id,client_ip(request)); db.commit()
    return RedirectResponse("/users",303)

@app.post("/users/{user_id:path}/activate")
def activate(request: Request,user_id:str):
    if not admin_required(request): return login_redirect()
    password = generate_password()
    try:
        matrix = MatrixClient()
        matrix.update_user(user_id, deactivated=False, password=password)
        action="ACTIVATE"
    except MatrixError: return templates.TemplateResponse("result.html", {"request": request, "message": "Не удалось активировать учётную запись. Проверьте её статус в Synapse перед повтором."}, status_code=502)
    with SessionLocal() as db: audit(db,actor(request),action,user_id,client_ip(request)); db.commit()
    from .password_links import issue_link
    return issue_link(request, user_id, activated=True, matrix=matrix)

@app.get("/audit")
def audit_page(request: Request, target: str = Query("", max_length=255),
               executor: str = Query("", max_length=255), action: str = Query("", max_length=100),
               since: str = "", until: str = "", page: int = Query(1, ge=1)):
    from fastapi import HTTPException

    try:
        since = date.fromisoformat(since) if since else None
        until = date.fromisoformat(until) if until else None
    except ValueError:
        raise HTTPException(400, "Некорректная дата") from None
    if since and until and since > until:
        raise HTTPException(400, "Начальная дата позже конечной")
    query = select(AuditLog)
    if not can(request, "requests"):
        query = query.where(AuditLog.action.notin_(REPORT_ACTIONS))
    for column, value in ((AuditLog.target, target), (AuditLog.actor, executor), (AuditLog.action, action)):
        if value.strip():
            query = query.where(column.icontains(value.strip(), autoescape=True))
    if since:
        query = query.where(AuditLog.ts >= datetime.combine(since, day_time.min, timezone.utc))
    if until:
        query = query.where(AuditLog.ts <= datetime.combine(until, day_time.max, timezone.utc))
    with SessionLocal() as db:
        rows = db.scalars(query.order_by(AuditLog.ts.desc(), AuditLog.id.desc()).offset((page-1)*50).limit(51)).all()
    return templates.TemplateResponse("audit.html", dict(request=request, rows=rows[:50], more=len(rows)>50,
        page=page, target=target, executor=executor, action=action, since=since, until=until))

@app.get("/health")
def health(): return {"status":"ok","service":"synapse-user-manager"}

@app.get("/diagnostics")
def diagnostics(request: Request, federation: bool = False):
    if not admin_required(request): return login_redirect()
    if not settings.enable_diagnostics: return HTMLResponse("disabled", status_code=404)
    checks=[]
    try:
        MatrixClient().health()
        checks.append(("Synapse client API / TLS", True, "OK"))
    except Exception as e:
        checks.append(("Synapse client API / TLS", False, safe_error(e)))
    try:
        MatrixClient().admin_health()
        checks.append(("Synapse Admin API + token", True, "OK"))
    except Exception as e:
        checks.append(("Synapse Admin API + token", False, safe_error(e)))
    try:
        with SessionLocal() as db:
            db.execute(select(AuditLog).limit(1)).all()
        checks.append(("Database", True, "OK"))
    except Exception as e:
        checks.append(("Database", False, safe_error(e)))
    from .federation import federation_checks

    return templates.TemplateResponse("diagnostics.html", {
        "request": request, "checks": checks, "metrics": load_metrics(settings.host_metrics_file),
        "federation": federation_checks() if federation and can(request, "admin") else None,
    })


@app.get("/about")
def about(request: Request):
    if not admin_required(request): return login_redirect()
    return templates.TemplateResponse("about.html", {"request": request, "build": build_info()})


@app.post("/users/{user_id:path}/invite-global")
def invite_global(request: Request, user_id: str, reconcile: bool = Form(False)):
    if not admin_required(request): return login_redirect()
    matrix = MatrixClient()
    code = 200
    action = "INVITE_GLOBAL"
    try:
        user = matrix.get_user(user_id)
        if user.get("deactivated"):
            return templates.TemplateResponse("result.html", {"request": request,
                "message": "Сначала активируйте учётную запись."}, status_code=400)
        if reconcile:
            if not local_user(user_id):
                return templates.TemplateResponse("result.html", {"request": request,
                    "message": "Сверка Global доступна для локальных пользователей."}, status_code=400)
            membership = global_status(matrix.room_membership(settings.global_room_id), user_id)
        else:
            rooms = matrix.user_rooms(user_id).get("joined_rooms", [])
            membership = "joined" if settings.global_room_id in rooms else "missing"
        if membership != "missing":
            message = {"joined": f"{user_id} уже состоит в Global.",
                       "invited": f"Приглашение для {user_id} уже ожидает принятия."}.get(
                           membership, "Текущий статус пользователя не позволяет отправить приглашение.")
            action = "INVITE_GLOBAL_SKIPPED"
        else:
            matrix.invite_to_room(settings.global_room_id, user_id, actor(request))
            message = f"Приглашение в Global отправлено для {user_id}. Пользователю нужно принять его в Element."
    except MatrixError:
        code = 502
        action = "INVITE_GLOBAL_ERROR"
        message = "Не удалось отправить приглашение в Global. Проверьте доступность Synapse и права отправителя."
    with SessionLocal() as db:
        audit(db, actor(request), action, user_id, client_ip(request))
        db.commit()
    return templates.TemplateResponse("result.html", {"request": request, "message": message}, status_code=code)


def confirm_action(request, target, title, consequence, fields=None, cancel_url="/users"):
    return templates.TemplateResponse("confirm.html", {"request": request, "target": target,
        "title": title, "consequence": consequence, "fields": fields or {}, "cancel_url": cancel_url},
        headers={"Cache-Control": "no-store"})
