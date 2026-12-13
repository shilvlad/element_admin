from .maintenance import serialized
import asyncio
import hashlib
import json
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update, or_

from .db import Delivery, SessionLocal, audit
from .security import encrypt_secret, decrypt_secret

router=APIRouter()


def enqueue(db,key,channel,recipient,payload,ttl=86400):
    if db.scalar(select(Delivery.id).where(Delivery.key==key)): return
    db.add(Delivery(key=key,channel=channel,recipient=recipient,payload_enc=encrypt_secret(json.dumps(payload)),expires_at=int(time.time())+ttl))


def queue_registration(db,req):
    from .mail import EMAIL_NOTICE_KEY
    from .notifications import load_settings
    from .db import PanelSetting
    from .config import settings
    enabled=db.get(PanelSetting,EMAIL_NOTICE_KEY)
    if enabled is None or enabled.value=='true':
        enqueue(db,f'registration-email:{req.id}','moderation',settings.admin_email,dict(rid=req.id,username=req.username,requester=req.requester))
    values=load_settings(db)
    if values['enabled']:
        for recipient in values['recipients']:
            enqueue(db,f'registration-matrix:{req.id}:{recipient}','matrix',recipient,dict(rid=req.id,username=req.username))


def deliver(row,payload):
    if row.channel=='moderation':
        from .mail import email_notices_enabled
        if not email_notices_enabled(): return False
        from .mail import send_moderation_notice
        send_moderation_notice(payload['rid'],payload['username'],payload['requester'])
    elif row.channel=='password':
        # Retire pending legacy deliveries without sending their passwords.
        return False
    elif row.channel=='approval':
        from .mail import send_approval_notice
        send_approval_notice(row.recipient, payload['user_id'], row.key)
    elif row.channel=='health':
        from .mail import send_health_notice
        send_health_notice(row.recipient, payload['message'])
    elif row.channel=='password-link':
        from .mail import send_link_notice
        send_link_notice(row.recipient,payload['user_id'],payload['link'],row.key)
    elif row.channel=='matrix':
        from .notifications import notification_room
        from .matrix import MatrixClient
        from .config import settings
        matrix=MatrixClient()
        sender=matrix.whoami()
        room=notification_room(matrix,sender,row.recipient)
        txn=hashlib.sha256(row.key.encode()).hexdigest()
        matrix.send_notification(room,txn,f"Новая заявка #{payload['rid']}\nЛогин: {payload['username']}\n{settings.app_base_url.rstrip('/')}/requests?status=all#request-{payload['rid']}")
    else: raise ValueError('Unknown delivery channel')


@serialized
def process_due(limit=10,only_key=None):
    now=int(time.time())
    with SessionLocal() as db:
        db.execute(update(Delivery).where(Delivery.expires_at<=now,Delivery.status!='SENT').values(status='EXPIRED',payload_enc=None))
        # SMTP may have accepted DATA before a crash: do not silently duplicate it.
        db.execute(update(Delivery).where(Delivery.status=='SENDING',Delivery.locked_until<now,Delivery.channel!='matrix').values(status='UNCERTAIN',error='Сбой во время отправки. Проверьте доставку перед повтором.'))
        ids=db.scalars(select(Delivery.id).where(Delivery.expires_at>now,Delivery.next_attempt<=now,
             or_(Delivery.status=='PENDING',Delivery.status=='ERROR', (Delivery.status=='SENDING') & (Delivery.locked_until<now) & (Delivery.channel=='matrix'))).where(Delivery.key==only_key if only_key else True).order_by(Delivery.id).limit(limit)).all()
        db.commit()
    for id in ids:
        with SessionLocal() as db:
            changed=db.execute(update(Delivery).where(Delivery.id==id,Delivery.expires_at>now,
                or_(Delivery.status.in_(('PENDING','ERROR')), (Delivery.status=='SENDING') & (Delivery.locked_until<now) & (Delivery.channel=='matrix'))).values(status='SENDING',locked_until=now+120,attempts=Delivery.attempts+1))
            db.commit()
            if not changed.rowcount: continue
            row=db.get(Delivery,id)
            try:
                delivered=deliver(row,json.loads(decrypt_secret(row.payload_enc)))
                row.status,row.payload_enc,row.error=('CANCELLED' if delivered is False else 'SENT'),None,''
            except Exception as exc:
                import smtplib
                uncertain=row.channel!='matrix' and isinstance(exc,(smtplib.SMTPServerDisconnected,TimeoutError))
                row.status='UNCERTAIN' if uncertain else 'ERROR' if row.attempts<8 else 'FAILED'
                row.error='Результат SMTP неизвестен. Проверьте доставку перед повтором.' if uncertain else 'Не удалось подтвердить доставку. Повтор по расписанию.'
                row.next_attempt=int(time.time())+min(3600,30*2**min(row.attempts,7))
            row.locked_until=0
            audit(db,'system','DELIVERY_'+row.status,str(row.id))
            db.commit()


async def worker():
    while True:
        await asyncio.sleep(15)
        try: await asyncio.to_thread(process_due)
        except Exception: pass


@router.get('/deliveries')
def page(request: Request):
    from .main import templates
    with SessionLocal() as db: rows=db.scalars(select(Delivery).order_by(Delivery.id.desc()).limit(200)).all()
    return templates.TemplateResponse('deliveries.html',dict(request=request,rows=rows))


def requeue(db, delivery_id, actor):
    changed = db.execute(update(Delivery).where(
        Delivery.id == delivery_id, Delivery.status.in_(('ERROR', 'FAILED', 'UNCERTAIN')),
        Delivery.expires_at > int(time.time()), Delivery.payload_enc.is_not(None)
    ).values(status='PENDING', next_attempt=0, attempts=0, error=''))
    if not changed.rowcount:
        raise HTTPException(409, 'Доставка недоступна для повтора')
    audit(db, actor, 'DELIVERY_RETRY', str(delivery_id))
    db.commit()


@router.post('/deliveries/{id}/retry')
def retry(request: Request,id:int):
    from .guards import consume_limit
    consume_limit('delivery-retry:'+request.session['username'],10,60)
    with SessionLocal() as db:
        requeue(db, id, request.session['username'])
    return RedirectResponse('/deliveries',303)
