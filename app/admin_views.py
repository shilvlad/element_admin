from typing import Literal
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Request, Form, Query, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import select, desc

from .db import SessionLocal, AuditLog, audit
from .matrix import MatrixClient, MatrixError

router = APIRouter()


def context():
    # Imported lazily to keep the application and router initialization independent.
    from .main import templates, admin_required
    return templates, admin_required


def fmt_time(value):
    if not value:
        return 'Нет данных'
    return datetime.fromtimestamp(value / 1000, timezone.utc).strftime('%d.%m.%Y %H:%M UTC')


def user_url(value):
    return '/users/' + quote(value, safe='') + '/details'


def room_url(value):
    return '/rooms/' + quote(value, safe='')


def pusher_summary(row):
    data = row.get('data')
    url = data.get('url') if isinstance(data, dict) else None
    gateway = None
    if isinstance(url, str):
        try:
            parsed = urlsplit(url)
            if parsed.scheme in ('http', 'https'):
                gateway = parsed.hostname
        except ValueError:
            pass
    return {
        'app': row.get('app_display_name') or row.get('app_id'),
        'device': row.get('device_display_name'),
        'kind': row.get('kind'),
        'gateway': gateway,
    }


@router.post('/users/{user_id:path}/revoke-device')
def revoke_device(request: Request, user_id: str,
                  device_id: str = Form(..., min_length=1, max_length=255),
                  confirmed: bool = Form(False)):
    from .main import actor, can, client_ip, confirm_action

    if not can(request, 'users'):
        raise HTTPException(403, 'Недостаточно прав для управления устройствами')
    matrix = MatrixClient()
    try:
        devices = matrix.user_devices(user_id).get('devices', [])
        device = next((item for item in devices if item.get('device_id') == device_id), None)
        if device is None:
            raise HTTPException(404, 'Устройство не найдено')
        if not confirmed:
            label = device.get('display_name') or device_id
            return confirm_action(request, user_id, 'Завершить сеанс на устройстве',
                f'{label} ({device_id}). Последнее подключение: {fmt_time(device.get("last_seen_ts"))}.',
                {'device_id': device_id}, user_url(user_id))
        matrix.delete_device(user_id, device_id)
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502,
                            'Не удалось завершить сеанс устройства') from None
    with SessionLocal() as db:
        audit(db, actor(request), 'DEVICE_REVOKED', user_id, client_ip(request), details=device_id)
        db.commit()
    return RedirectResponse(user_url(user_id), 303)


def room_title(room, room_id, members=()):
    for value in (room.get('name'), room.get('canonical_alias')):
        if isinstance(value, str) and value.strip():
            return value.strip()
    if members and len(members) <= 3:
        return ', '.join(members)
    return f'Комната без названия · {room_id[1:9]}'


def can_publish_room(room):
    members = room.get('joined_members')
    return room.get('join_rules') == 'public' and type(members) is int and members >= 3


@router.get('/users/{user_id:path}/details')
def user_detail(request: Request, user_id: str):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    m = MatrixClient()
    try:
        user = m.get_user(user_id)
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502, 'Не удалось получить пользователя')
    warnings = []
    def optional(call, fallback, name):
        try:
            return call()
        except MatrixError:
            warnings.append(f'Не удалось получить {name}')
            return fallback
    devices = optional(lambda: m.user_devices(user_id), {}, 'устройства').get('devices', [])
    push_data = optional(lambda: m.user_pushers(user_id), None, 'push-подключения')
    raw_pushers = push_data.get('pushers') if isinstance(push_data, dict) else None
    pushers = [pusher_summary(row) for row in raw_pushers if isinstance(row, dict)] if isinstance(raw_pushers, list) else None
    rooms = optional(lambda: m.user_rooms(user_id), {}, 'комнаты').get('joined_rooms', [])
    sessions = optional(lambda: m.user_sessions(user_id), {}, 'подключения').get('devices', {})
    last_seen = [d.get('last_seen_ts') or 0 for d in devices]
    for device in sessions.values():
        last_seen.extend(c.get('last_seen') or 0 for session in device.get('sessions', [])
                         for c in session.get('connections', []))
    last_seen.append(user.get('last_seen_ts') or 0)
    with SessionLocal() as db:
        logs = db.scalars(select(AuditLog).where(AuditLog.target == user_id).order_by(desc(AuditLog.ts)).limit(100)).all()
    return templates.TemplateResponse('user_detail.html', dict(request=request, user=user, user_id=user_id,
        devices=devices, pushers=pushers, rooms=rooms, sessions=sessions, logs=logs, warnings=warnings,
        last_seen=fmt_time(max(last_seen)), fmt_time=fmt_time, room_url=room_url))


@router.get('/rooms')
def rooms_page(request: Request, q: str = '', offset: str = '0'):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    try:
        data = MatrixClient().list_rooms(offset=offset, search=q.strip())
    except MatrixError as exc:
        message = {
            403: 'Synapse отказал в доступе к комнатам. Проверьте права административного токена.',
            400: 'Synapse отклонил параметры поиска. Очистите поиск и повторите запрос.',
        }.get(exc.status_code, 'Не удалось получить список комнат. Проверьте доступность Synapse.')
        return templates.TemplateResponse('rooms.html', dict(request=request, data={}, q=q,
            room_url=room_url, room_title=room_title, error=message), status_code=502)
    return templates.TemplateResponse('rooms.html', dict(request=request, data=data, q=q, room_url=room_url, room_title=room_title))


@router.get('/rooms/{room_id:path}/media')
def room_media_page(request: Request, room_id: str, page: int = Query(1, ge=1)):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    m = MatrixClient()
    try:
        media = m.room_media(room_id)
    except MatrixError:
        raise HTTPException(502, 'Не удалось получить медиа комнаты')
    uris = list(dict.fromkeys(media.get('local', []) + media.get('remote', [])))
    pages = max(1, (len(uris) + 49) // 50)
    page = min(page, pages)
    rows = []
    for uri in uris[(page-1)*50:page*50]:
        parsed = urlsplit(uri)
        info = None
        if parsed.scheme == 'mxc' and parsed.netloc and parsed.path.strip('/'):
            try:
                info = m.media_info(parsed.netloc, parsed.path.lstrip('/')).get('media_info', {})
            except MatrixError:
                pass
        rows.append({'uri': uri, 'size': info.get('media_length') if info is not None else None})
    known = sum(r['size'] is not None for r in rows)
    return templates.TemplateResponse('room_media.html', dict(request=request, room_id=room_id, rows=rows,
        total=len(uris), page=page, pages=pages, known=known,
        size=sum(r['size'] or 0 for r in rows), room_url=room_url))


@router.post('/rooms/{room_id:path}/invite')
def room_invite(request: Request, room_id: str, user_id: str = Form(...)):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    user_id = user_id.strip()
    if not user_id.startswith('@') or ':' not in user_id or len(user_id) > 255:
        raise HTTPException(400, 'Укажите полный Matrix ID пользователя')
    try:
        MatrixClient().invite_to_room(room_id, user_id, request.session['username'])
    except MatrixError:
        return templates.TemplateResponse('result.html', {'request': request,
            'message': 'Приглашение не отправлено. Проверьте участие сервисного аккаунта в комнате и права приглашения.'}, status_code=502)
    with SessionLocal() as db:
        audit(db, request.session['username'], 'INVITE_USER', user_id,
              request.client.host if request.client else '-', f'room={room_id}')
        db.commit()
    return RedirectResponse(room_url(room_id), 303)


@router.get('/rooms/{room_id:path}')
def room_detail(request: Request, room_id: str):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    m = MatrixClient()
    try:
        room = m.get_room(room_id)
        members = m.room_members(room_id).get('members', [])
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502, 'Не удалось получить комнату')
    return templates.TemplateResponse('room_detail.html', dict(request=request, room=room, members=members,
        room_id=room_id, user_url=user_url, room_url=room_url,
        title=room_title(room, room_id, members), publish_allowed=can_publish_room(room)))


def media_size(value):
    if value is None:
        return 'Неизвестно'
    for unit in ('Б', 'КиБ', 'МиБ', 'ГиБ', 'ТиБ'):
        if value < 1024 or unit == 'ТиБ':
            return f'{value:g} {unit}' if unit == 'Б' else f'{value:.2f} {unit}'
        value /= 1024


@router.get('/media')
def media_summary(request: Request, days: int = 0):
    from datetime import timedelta

    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    if days not in (0, 7, 30, 90):
        raise HTTPException(400, 'Выберите период: 7, 30, 90 дней или всё время')
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000) if days else None
    try:
        data = MatrixClient().media_statistics(since)
    except MatrixError:
        raise HTTPException(502, 'Не удалось получить статистику локальных медиа') from None
    return templates.TemplateResponse('media_summary.html', dict(request=request, rows=data.get('users', []),
        days=days, media_size=media_size, user_media_url=user_media_url))


def user_media_url(user_id):
    return '/users/' + quote(user_id, safe='') + '/media'


@router.get('/users/{user_id:path}/media')
def user_media_page(request: Request, user_id: str, cursor: str | None = Query(None, max_length=1024)):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    try:
        data = MatrixClient().user_media(user_id, cursor)
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502, 'Не удалось получить файлы пользователя') from None
    return templates.TemplateResponse('user_media.html', dict(request=request, user_id=user_id,
        rows=data.get('media', []), next_token=data.get('next_token'), media_size=media_size))


@router.get('/spaces/{room_id:path}')
def space_page(request: Request, room_id: str, cursor: str | None = Query(None, max_length=4096)):
    templates, allowed = context()
    if not allowed(request):
        return RedirectResponse('/login', 303)
    matrix = MatrixClient()
    try:
        root = matrix.get_room(room_id)
        if root.get('room_type') != 'm.space':
            raise HTTPException(404, 'Это не пространство Matrix')
        data = matrix.space_children(room_id, cursor)
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502, 'Не удалось получить иерархию пространства') from None
    children = [room for room in data.get('rooms', []) if room.get('room_id') and room['room_id'] != room_id]
    return templates.TemplateResponse('space.html', dict(request=request, room_id=room_id, root=root,
        children=children, next_token=data.get('next_batch'), room_url=room_url, room_title=room_title))


@router.post('/rooms/{room_id:path}/visibility')
def room_visibility(request: Request, room_id: str,
                    visibility: Literal['public', 'private'] = Form(...),
                    confirmed: bool = Form(False)):
    from .main import actor, can, client_ip, confirm_action

    if not can(request, 'users'):
        raise HTTPException(403, 'Недостаточно прав для управления комнатой')
    matrix = MatrixClient()
    destination = room_url(room_id)
    try:
        room = matrix.get_room(room_id)
        current = room.get('public')
        if not isinstance(current, bool):
            raise HTTPException(502, 'Synapse не сообщил статус публикации комнаты')
        if current == (visibility == 'public'):
            return RedirectResponse(destination, 303)
        if visibility == 'public' and not can_publish_room(room):
            raise HTTPException(403, 'Публикация доступна только комнатам с публичным вступлением и минимум тремя участниками')
        if not confirmed:
            publishing = visibility == 'public'
            return confirm_action(request, room_id,
                'Опубликовать комнату в каталоге' if publishing else 'Скрыть комнату из каталога',
                'Изменится только видимость в каталоге. Правила вступления и доступ к истории останутся прежними.',
                {'visibility': visibility}, destination)
        matrix.set_room_directory_visibility(room_id, visibility)
    except MatrixError as exc:
        if exc.status_code == 403:
            raise HTTPException(403, 'Synapse запретил изменение каталога. Проверьте права токена и правила публикации.') from None
        raise HTTPException(404 if exc.status_code == 404 else 502,
                            'Не удалось изменить видимость комнаты') from None
    with SessionLocal() as db:
        audit(db, actor(request), 'ROOM_DIRECTORY_VISIBILITY', room_id, client_ip(request),
              f"{'public' if current else 'private'} → {visibility}")
        db.commit()
    return RedirectResponse(destination, 303)
