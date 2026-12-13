import hashlib
import json
import re

from email_validator import EmailNotValidError, validate_email
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError

from .config import settings
from .db import NotificationRoom, PanelSetting, RegistrationRequest, SessionLocal, audit
from .matrix import MatrixClient, MatrixError
from .mail import EMAIL_NOTICE_KEY, email_notices_enabled
from .expiry import ttl_hours

router = APIRouter()
SETTING_KEY = "matrix_registration_notifications"
REGISTRATION_PAUSE = "registration_pause"
DEFAULT_PAUSE_MESSAGE = "Приём новых заявок временно приостановлен. Попробуйте позже."


def pause_settings(db):
    row = db.get(PanelSetting, REGISTRATION_PAUSE)
    return json.loads(row.value) if row else {"paused": False, "message": ""}


def registration_pause_message():
    with SessionLocal() as db:
        values = pause_settings(db)
    if values["paused"]:
        return values["message"] or DEFAULT_PAUSE_MESSAGE
    return None



def load_settings(db):
    row = db.get(PanelSetting, SETTING_KEY)
    return json.loads(row.value) if row else {"enabled": False, "recipients": []}


def normalize_recipients(value):
    if len(value) > 6000:
        raise ValueError("Слишком длинный список получателей")
    result = []
    for item in re.split(r"[\s,;]+", value.strip()):
        if not item:
            continue
        uid = item if item.startswith("@") else f"@{item}:{settings.matrix_server_name}"
        local, separator, server = uid[1:].partition(":")
        if (not separator or server != settings.matrix_server_name or not local or len(uid) > 255
                or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._=-/" for c in local)):
            raise ValueError("Укажите логины или Matrix ID пользователей этого сервера")
        if uid not in result:
            result.append(uid)
        if len(result) > 20:
            raise ValueError("Можно указать не более 20 получателей")
    return result


def settings_page(request, values, error=None, status_code=200, sender=None, global_check=None, smtp_test=None):
    from .main import templates
    if sender is None:
        try:
            sender = MatrixClient().whoami()
        except Exception:
            sender = "Не удалось определить: проверьте Matrix-токен"
    with SessionLocal() as db:
        registration_hours = ttl_hours(db)
        pause = pause_settings(db)
    return templates.TemplateResponse("settings.html", {
        "request": request, "enabled": values["enabled"],
        "recipients": "\n".join(values["recipients"]), "sender": sender,
        "error": error, "saved": request.query_params.get("saved") == "1",
        "registration_hours": registration_hours, "pause": pause, "global_check": global_check,
        "global_room": settings.global_room_id, "smtp_test": smtp_test, "email_enabled": email_notices_enabled(), "admin_email": settings.admin_email,
    }, status_code=status_code)


@router.get("/settings")
def get_settings(request: Request):
    from .main import admin_required
    if not admin_required(request):
        return RedirectResponse("/login", 303)
    with SessionLocal() as db:
        values = load_settings(db)
    return settings_page(request, values)



@router.post("/settings/registration-pause")
def save_registration_pause(request: Request, paused: bool = Form(False),
                            message: str = Form("", max_length=1000)):
    from .main import actor, client_ip

    with SessionLocal() as db:
        db.merge(PanelSetting(key=REGISTRATION_PAUSE,
                              value=json.dumps({"paused": paused, "message": message.strip()})))
        audit(db, actor(request), "REGISTRATION_PAUSE_UPDATE", "registration", client_ip(request),
              "paused" if paused else "open")
        db.commit()
    return RedirectResponse("/settings?saved=1", 303)


def invite_permission(state, sender):
    events = {event["type"]: event for event in state if event.get("state_key") == ""}
    create = events["m.room.create"]
    content = create["content"]
    version = int(content.get("room_version", "1"))
    creators = {create["sender"]}
    if version >= 12:
        creators.update(content.get("additional_creators", []))
        if sender in creators:
            return True
    event = events.get("m.room.power_levels")
    if event is None:
        return True
    levels = event["content"]
    user_level = levels.get("users", {}).get(sender, levels.get("users_default", 0))
    return int(user_level) >= int(levels.get("invite", 0))


@router.post("/settings/global-check")
def check_global(request: Request):
    matrix = MatrixClient()
    sender = "Не удалось определить"
    check = {}
    try:
        sender = matrix.whoami()
        check["sender"] = sender
    except (MatrixError, ValueError, KeyError):
        check["error"] = "Не удалось определить владельца токена Matrix."
    else:
        try:
            check["joined"] = settings.global_room_id in matrix.joined_rooms()
            if check["joined"]:
                check["can_invite"] = invite_permission(matrix.room_state(settings.global_room_id), sender)
        except (MatrixError, ValueError, KeyError, TypeError, AttributeError):
            check["error"] = ("Не удалось прочитать права в комнате Global." if check.get("joined")
                              else "Не удалось проверить участие в Global.")
    with SessionLocal() as db:
        values = load_settings(db)
    return settings_page(request, values, sender=sender, global_check=check)

def matrix_check_error(subject, exc):
    status = f"HTTP {exc.status_code}" if exc.status_code else "нет соединения с Matrix"
    return f"Не удалось проверить {subject}: {status}. Настройки не изменены."


def validate_recipient(matrix, uid):
    try:
        user = matrix.get_user(uid)
    except MatrixError as exc:
        if exc.status_code == 404:
            raise ValueError(f"Пользователь {uid} не найден") from None
        if exc.status_code != 403:
            raise
        # Sending a message does not require Synapse server-admin permissions.
        # A regular account can check the recipient through the Client API.
        try:
            matrix.get_profile(uid)
        except MatrixError as profile_error:
            if profile_error.status_code == 404:
                raise ValueError(f"Пользователь {uid} не найден или его профиль недоступен") from None
            raise
        return
    if user.get("deactivated"):
        raise ValueError(f"Пользователь {uid} деактивирован")


@router.post("/settings")
def save_settings(request: Request, recipients: str = Form(""), enabled: bool = Form(False)):
    from .main import admin_required, actor, client_ip
    if not admin_required(request):
        return RedirectResponse("/login", 303)
    values = {"enabled": enabled, "recipients": []}
    sender = None
    try:
        values["recipients"] = normalize_recipients(recipients)
        if enabled and not values["recipients"]:
            raise ValueError("Укажите хотя бы одного получателя")
    except ValueError as exc:
        return settings_page(request, values, str(exc), 400)
    if enabled:
        matrix = MatrixClient()
        try:
            sender = matrix.whoami()
        except MatrixError as exc:
            return settings_page(request, values, matrix_check_error("отправителя", exc), 502,
                                 sender="Не удалось определить")
        for uid in values["recipients"]:
            if uid == sender:
                return settings_page(request, values, "Отправитель не может получать собственные уведомления", 400, sender)
            try:
                validate_recipient(matrix, uid)
            except ValueError as exc:
                return settings_page(request, values, str(exc), 400, sender)
            except MatrixError as exc:
                return settings_page(request, values, matrix_check_error(f"получателя {uid}", exc), 502, sender)
    with SessionLocal() as db:
        db.merge(PanelSetting(key=SETTING_KEY, value=json.dumps(values)))
        audit(db, actor(request), "MATRIX_NOTIFICATIONS_SETTINGS", "settings", client_ip(request))
        db.commit()
    return RedirectResponse("/settings?saved=1", 303)


def notification_room(matrix, sender, recipient):
    with SessionLocal() as db:
        row = db.get(NotificationRoom, (sender, recipient))
        if row:
            return row.room_id
    room_id = matrix.create_notification_room(recipient)
    with SessionLocal() as db:
        db.add(NotificationRoom(sender=sender, recipient=recipient, room_id=room_id))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return db.get(NotificationRoom, (sender, recipient)).room_id
    return room_id


def record_delivery(rid, recipient, failed=False):
    with SessionLocal() as db:
        audit(db, "system", "MATRIX_NOTICE_ERROR" if failed else "MATRIX_NOTICE_SENT",
              f"request:{rid}", details=f"recipient={recipient}")
        db.commit()


def notify_registration(rid):
    # Background failures must not turn a saved application into an HTTP error.
    try:
        with SessionLocal() as db:
            values = load_settings(db)
            if not values["enabled"]:
                return
            req = db.get(RegistrationRequest, rid)
            if req is None:
                return
            body = (f"Новая заявка #{rid}\nЛогин: {req.username}\n"
                    f"{settings.app_base_url.rstrip('/')}/requests?status=all#request-{rid}")
        matrix = MatrixClient()
        sender = matrix.whoami()
        for recipient in values["recipients"]:
            try:
                room_id = notification_room(matrix, sender, recipient)
                transaction = hashlib.sha256(f"{sender}|{recipient}|{rid}".encode()).hexdigest()
                matrix.send_notification(room_id, transaction, body)
                record_delivery(rid, recipient)
            except Exception:
                record_delivery(rid, recipient, failed=True)
    except Exception:
        # Do not include exception text: Matrix responses may contain secrets.
        try:
            record_delivery(rid, "-", failed=True)
        except Exception:
            pass


SMTP_TEST_ERRORS = {
    "configuration": "Не настроен адрес отправителя. Проверьте SMTP_FROM или SMTP_USER.",
    "connection": "Не удалось подключиться к SMTP. Проверьте адрес и порт.",
    "starttls": "Не удалось установить STARTTLS.",
    "authentication": "Не удалось пройти авторизацию SMTP.",
    "recipient": "SMTP отклонил адрес получателя.",
    "submission": "SMTP не принял письмо.",
    "uncertain": "Подтверждение приёма не получено. Проверьте ящик перед повторной отправкой.",
}


@router.post("/settings/email/test")
def test_smtp(request: Request, address: str = Form(..., max_length=254)):
    from .guards import consume_limit
    from .mail import send_test_notice
    from .main import actor, client_ip

    with SessionLocal() as db:
        values = load_settings(db)
    try:
        recipient = validate_email(address.strip(), check_deliverability=False).normalized
    except EmailNotValidError:
        return settings_page(request, values, status_code=400,
                             smtp_test={"error": "Укажите корректный адрес получателя."})
    consume_limit("smtp-test:" + actor(request), 3, 60)
    stage = send_test_notice(recipient)
    with SessionLocal() as db:
        audit(db, actor(request), "SMTP_TEST", "smtp", client_ip(request), stage or "accepted")
        db.commit()
    return settings_page(request, values, smtp_test={"address": recipient,
                         "error": SMTP_TEST_ERRORS.get(stage)})


@router.post("/settings/email")
def save_email_settings(request: Request, enabled: bool = Form(False)):
    from .main import admin_required, actor, client_ip
    if not admin_required(request):
        return RedirectResponse("/login", 303)
    with SessionLocal() as db:
        db.merge(PanelSetting(key=EMAIL_NOTICE_KEY, value="true" if enabled else "false"))
        audit(db, actor(request), "EMAIL_NOTIFICATIONS_SETTINGS", "settings", client_ip(request),
              details=f"enabled={enabled}")
        db.commit()
    return RedirectResponse("/settings?saved=1", 303)
