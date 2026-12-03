import hashlib
import secrets
import time
from urllib.parse import quote

from email_validator import validate_email,EmailNotValidError
from fastapi import APIRouter,Form,HTTPException,Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select,update

from .config import settings
from .db import PasswordLink,Delivery,SessionLocal,audit
from .matrix import MatrixClient,MatrixError
from .outbox import enqueue

router=APIRouter()


def digest(token): return hashlib.sha256(token.encode()).hexdigest()


@router.post('/users/{user_id:path}/password-link')
def issue(request: Request,user_id:str):
    return issue_link(request, user_id)


def issue_link(request, user_id, activated=False, matrix=None):
    from .main import templates
    matrix = matrix or MatrixClient()
    try:
        profile=matrix.get_user(user_id)
        if not activated and profile.get('deactivated'): raise HTTPException(400,'Учётная запись деактивирована')
    except MatrixError: raise HTTPException(502,'Не удалось получить профиль пользователя') from None
    address=None
    for item in profile.get('threepids',[]):
        if item.get('medium')=='email':
            try: address=validate_email(item['address'],check_deliverability=False).normalized; break
            except (EmailNotValidError,KeyError): pass
    token=secrets.token_urlsafe(32)
    link=settings.app_base_url.rstrip('/')+'/password-link/open#'+token
    now=int(time.time())
    with SessionLocal() as db:
        if db.scalar(select(PasswordLink.token_hash).where(PasswordLink.user_id==user_id,PasswordLink.state=='PROCESSING',PasswordLink.expires_at>now)):
            raise HTTPException(409,'Предыдущее задание пароля ещё выполняется')
        prior=db.scalars(select(PasswordLink.token_hash).where(PasswordLink.user_id==user_id,PasswordLink.state=='PENDING')).all()
        if prior:
            db.execute(update(Delivery).where(Delivery.key.in_(['password-link:'+key for key in prior]),Delivery.status.in_(('PENDING','ERROR','FAILED','UNCERTAIN'))).values(status='CANCELLED',payload_enc=None))
        db.execute(update(PasswordLink).where(PasswordLink.user_id==user_id,PasswordLink.state=='PENDING').values(state='REVOKED'))
        db.add(PasswordLink(token_hash=digest(token),user_id=user_id,expires_at=now+1800,state='PENDING'))
        if address:
            enqueue(db,'password-link:'+digest(token),'password-link',address,dict(user_id=user_id,link=link),ttl=1800)
        audit(db,request.session['username'],'PASSWORD_LINK_CREATED',user_id)
        db.commit()
    return templates.TemplateResponse('result.html',dict(request=request,message=('Учётная запись активирована. ' if activated else '')+'Одноразовая ссылка действует 30 минут. '+('Письмо добавлено в очередь.' if address else 'Email не указан. Передайте ссылку пользователю.'),password_link=link if not address else None),headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})


@router.get('/password-link/open')
def open_link(request:Request):
    from .main import templates
    return templates.TemplateResponse('password_link.html',dict(request=request),headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer','X-Robots-Tag':'noindex, nofollow'})


@router.post('/password-link/submit')
def submit(request:Request,token:str=Form(...),password:str=Form(...),password_confirm:str=Form(...)):
    from .guards import consume_limit
    consume_limit('password-link:'+(request.client.host if request.client else '-'),10,3600)
    if not 8<=len(password)<=128 or password!=password_confirm or not 30<=len(token)<=100:
        raise HTTPException(400,'Проверьте ссылку и совпадение паролей (8–128 символов)')
    now=int(time.time())
    key=digest(token)
    with SessionLocal() as db:
        changed=db.execute(update(PasswordLink).where(PasswordLink.token_hash==key,PasswordLink.state=='PENDING',PasswordLink.expires_at>now).values(state='PROCESSING'))
        db.commit()
        if not changed.rowcount: raise HTTPException(410,'Ссылка истекла или уже использована')
        row=db.get(PasswordLink,key)
        user_id=row.user_id
    try: MatrixClient().reset_password(user_id,password)
    except Exception:
        with SessionLocal() as db:
            db.get(PasswordLink,key).state='UNKNOWN'
            audit(db,'password-link','PASSWORD_LINK_ERROR',user_id)
            db.commit()
        raise HTTPException(502,'Результат смены пароля не подтверждён. Обратитесь к администратору за новой ссылкой.') from None
    with SessionLocal() as db:
        db.get(PasswordLink,key).state='USED'
        audit(db,'password-link','PASSWORD_LINK_USED',user_id)
        db.commit()
    request.session.clear()
    from .main import templates
    return templates.TemplateResponse('result.html',dict(request=request,message='Пароль задан. Войдите в Element с новым паролем.'),headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
