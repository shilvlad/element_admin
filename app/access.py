"""Server-side permissions shared by every router."""
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from .config import settings
from .db import PanelAdmin, PanelSetting, SessionLocal, audit
from sqlalchemy.exc import IntegrityError

router=APIRouter()
def generation():
    with SessionLocal() as db:
        row=db.get(PanelSetting,'auth_generation')
        if row: return row.value
        value=secrets.token_hex(16)
        db.add(PanelSetting(key='auth_generation',value=value))
        try: db.commit(); return value
        except IntegrityError:
            db.rollback()
            return db.get(PanelSetting,'auth_generation').value

ROLES={'viewer':'Просмотр','moderator':'Заявки','operator':'Пользователи','admin':'Администратор'}
hasher=PasswordHasher()


def role(request):
    if request.session.get('admin') is not True: return None
    if request.session.get('epoch')!=generation(): return None
    username=request.session.get('username')
    if username==settings.admin_username: return 'admin'
    with SessionLocal() as db:
        row=db.get(PanelAdmin,username)
        if row and row.active and row.session_version==request.session.get('session_version'):
            return row.role
    return None


def can(request,permission):
    current=role(request)
    if current is None: return False
    return current=='admin' or permission=='read' and current in ROLES or current=={'requests':'moderator','users':'operator'}.get(permission)


def allowed(request):
    path=request.url.path
    public=path in ('/login','/health','/request') or path.startswith(('/static/','/password-link/'))
    if public: return
    current=role(request)
    if current is None: return RedirectResponse('/login',303)
    if path=='/logout': return
    required='read'
    if path == '/reports' or path.startswith('/reports/'): required='requests'
    elif path.startswith(('/settings','/admins','/backups','/deliveries','/host-operations')): required='admin'
    elif request.method not in ('GET','HEAD'):
        if path.startswith('/requests/'): required='requests'
        elif path.startswith(('/users/','/rooms/')): required='users'
        elif path=='/updates/refresh': required='read'
        else: required='admin'
    if not can(request,required): raise HTTPException(403,'Недостаточно прав для этого действия')


def authenticate(username,password):
    with SessionLocal() as db:
        row=db.get(PanelAdmin,username)
        encoded=settings.admin_password_hash if username==settings.admin_username else row.password_hash if row and row.active else None
        if not encoded: return None
        try: hasher.verify(encoded,password)
        except (VerificationError,InvalidHashError): return None
        return dict(admin=True,username=username,epoch=generation(),session_version=row.session_version if row and username!=settings.admin_username else 0)


@router.get('/admins')
def admins(request: Request):
    from .main import templates
    with SessionLocal() as db: rows=db.scalars(select(PanelAdmin).order_by(PanelAdmin.username)).all()
    return templates.TemplateResponse('admins.html',dict(request=request,rows=rows,roles=ROLES,bootstrap=settings.admin_username))


@router.post('/admins')
def save_admin(request: Request,username: str=Form(...), role_name: str=Form(...),password: str=Form(''),active: bool=Form(False)):
    username=username.strip()
    if username==settings.admin_username or not username or len(username)>100 or role_name not in ROLES:
        raise HTTPException(400,'Недопустимый логин или роль')
    if username==request.session['username'] and (not active or role_name!='admin'):
        raise HTTPException(400,'Нельзя отозвать собственные административные права')
    if password and not 8<=len(password)<=128: raise HTTPException(400,'Пароль: от 8 до 128 символов')
    with SessionLocal() as db:
        row=db.get(PanelAdmin,username)
        if row is None:
            if not password: raise HTTPException(400,'Укажите пароль нового администратора')
            row=PanelAdmin(username=username,password_hash=hasher.hash(password),role=role_name,active=active,session_version=1)
            db.add(row)
        else:
            row.role,row.active=role_name,active
            row.session_version+=1
            if password: row.password_hash=hasher.hash(password)
        audit(db,request.session['username'],'ADMIN_ACCOUNT_UPDATE',username,details=f'role={role_name}, active={active}')
        db.commit()
    return RedirectResponse('/admins',303)
