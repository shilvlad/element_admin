from contextlib import suppress
import smtplib
import ssl
from email.message import EmailMessage
from html import escape
from .config import settings
from .db import SessionLocal, PanelSetting

EMAIL_NOTICE_KEY = "email_moderation_notifications"


def email_notices_enabled():
    with SessionLocal() as db:
        row = db.get(PanelSetting, EMAIL_NOTICE_KEY)
        return row.value == "true" if row else True


def sender_address():
    sender = settings.smtp_from or settings.smtp_user
    if not sender:
        raise ValueError("Укажите SMTP_FROM или SMTP_USER")
    return sender


def send_moderation_notice(request_id, username, requester):
    if not email_notices_enabled():
        return
    msg = EmailMessage()
    import hashlib
    msg["Message-ID"]='<'+hashlib.sha256(f'{settings.app_base_url}:{request_id}'.encode()).hexdigest()+'@element-admin.local>'
    msg["Subject"] = f"Новая заявка Matrix #{request_id}"
    msg["From"] = sender_address()
    msg["To"] = settings.admin_email
    link = f"{settings.app_base_url.rstrip('/')}/requests"
    msg.set_content(f"Новая заявка #{request_id}\nПользователь: {username}\nЗаявитель: {requester}\n\nМодерация: {link}")
    html = f"<p>Новая заявка <b>#{request_id}</b></p><p>Пользователь: <b>{escape(username)}</b><br>Заявитель: {escape(requester)}</p><p><a href='{escape(link)}'>Открыть модерацию</a></p>"
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as s:
        if settings.smtp_starttls: s.starttls(context=ssl.create_default_context())
        if settings.smtp_user: s.login(settings.smtp_user, settings.smtp_password)
        s.send_message(msg)


def send_password_notice(address, user_id, password):
    msg = EmailMessage()
    msg['Subject'] = 'Новый пароль Matrix'
    msg['From'] = sender_address()
    msg['To'] = address
    msg.set_content(f'Учётная запись: {user_id}\nНовый пароль: {password}\n'
                    f'Сервер: {settings.matrix_homeserver}\nСмените пароль после входа.')
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)


def send_link_notice(address,user_id,link,key):
    import hashlib
    msg=EmailMessage()
    msg['Subject']='Задать пароль Matrix'
    msg['From']=sender_address()
    msg['To']=address
    msg['Message-ID']='<'+hashlib.sha256(key.encode()).hexdigest()+'@element-admin.local>'
    msg.set_content(f'Учётная запись: {user_id}\nОдноразовая ссылка действует 30 минут:\n{link}\nЕсли вы не ожидали это письмо, не открывайте ссылку.')
    with smtplib.SMTP(settings.smtp_host,settings.smtp_port,timeout=15) as smtp:
        if settings.smtp_starttls: smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user: smtp.login(settings.smtp_user,settings.smtp_password)
        smtp.send_message(msg)


def send_health_notice(address, message):
    msg = EmailMessage()
    msg['Subject'] = 'Состояние element-admin'
    msg['From'] = sender_address()
    msg['To'] = address
    msg.set_content(message)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)


def send_approval_notice(address, user_id, key):
    import hashlib

    msg = EmailMessage()
    msg['Subject'] = 'Заявка Matrix одобрена'
    msg['From'] = sender_address()
    msg['To'] = address
    msg['Message-ID'] = '<' + hashlib.sha256(f'{settings.app_base_url}:{key}'.encode()).hexdigest() + '@element-admin.local>'
    msg.set_content(f'Учётная запись: {user_id}\nСервер: {settings.matrix_homeserver}\n'
                    'Для входа используйте пароль, который указали при регистрации.')
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)


def send_test_notice(address):
    """Return a safe diagnostic stage, or None once SMTP accepts the message."""
    msg = EmailMessage()
    msg["Subject"] = "Проверка почты element-admin"
    msg["To"] = address
    msg.set_content("Тестовое письмо отправлено из настроек element-admin.")
    try:
        msg["From"] = sender_address()
    except ValueError:
        return "configuration"

    smtp = None
    stage = "connection"
    try:
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
        if settings.smtp_starttls:
            stage = "starttls"
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            stage = "authentication"
            smtp.login(settings.smtp_user, settings.smtp_password)
        stage = "submission"
        if smtp.send_message(msg):
            return "recipient"
    except smtplib.SMTPRecipientsRefused:
        return "recipient"
    except (smtplib.SMTPServerDisconnected, TimeoutError):
        return "uncertain" if stage == "submission" else stage
    except (OSError, ValueError):
        return stage
    finally:
        if smtp is not None:
            with suppress(OSError):
                smtp.close()
    return None
