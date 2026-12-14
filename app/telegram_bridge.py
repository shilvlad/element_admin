import json
import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .config import settings
from .db import PanelSetting, SessionLocal, audit
from .matrix import MatrixClient, MatrixError

router = APIRouter()
SETTING = "telegram_bridge_pilot"
PATH = "/settings/telegram"
BOT_USERNAME = re.compile(r"[a-z0-9._=-]{1,64}")
ROOM_ID = re.compile(r"![^\s!]+")
GROUP_ID = re.compile(r"channel:[1-9][0-9]{0,18}")


def load_pilot():
    with SessionLocal() as db:
        row = db.get(PanelSetting, SETTING)
        return json.loads(row.value) if row else None


def bridge_status(matrix, pilot):
    try:
        events = matrix.room_state(pilot["room_id"])
    except MatrixError:
        return "Не удалось прочитать состояние комнаты. Проверьте участие аккаунта панели."
    for event in events:
        if event.get("type") in ("m.bridge", "uk.half-shot.bridge") and event.get("sender") == pilot["bot_id"]:
            channel = (event.get("content") or {}).get("channel") or {}
            if channel.get("id") == pilot["group_id"]:
                return "Привязка видна в Matrix. Проверьте доставку сообщений в обе стороны."
    return "Привязка к указанной группе пока не видна в Matrix."


@router.get(PATH)
def page(request: Request, check: bool = False):
    from .main import templates

    pilot = load_pilot()
    status = bridge_status(MatrixClient(), pilot) if check and pilot else None
    return templates.TemplateResponse("telegram_bridge.html", dict(
        request=request, pilot=pilot, status=status, global_room=settings.global_room_id),
        headers={"Cache-Control": "no-store"})


@router.post(PATH)
def save(request: Request, room_id: str = Form(..., max_length=255),
         group_id: str = Form(..., max_length=32),
         bot_username: str = Form("telegrambot", max_length=64)):
    from .main import actor, client_ip

    room_id, group_id, bot_username = (value.strip() for value in (room_id, group_id, bot_username))
    if not ROOM_ID.fullmatch(room_id) or room_id == settings.global_room_id:
        raise HTTPException(400, "Укажите ID отдельной тестовой комнаты Matrix.")
    if not GROUP_ID.fullmatch(group_id) or not BOT_USERNAME.fullmatch(bot_username):
        raise HTTPException(400, "Укажите ID Telegram-супергруппы в формате channel:123 и локальный логин бота.")
    try:
        room = MatrixClient().get_room(room_id)
    except MatrixError:
        raise HTTPException(502, "Не удалось проверить комнату в Synapse.") from None
    if room.get("room_type") == "m.space" or room.get("encryption"):
        raise HTTPException(400, "Для пилота нужна обычная тестовая комната без шифрования.")
    bot_id = f"@{bot_username}:{settings.matrix_server_name}"
    with SessionLocal() as db:
        db.merge(PanelSetting(key=SETTING, value=json.dumps(dict(
            room_id=room_id, group_id=group_id, bot_id=bot_id, bot_username=bot_username))))
        audit(db, actor(request), "TELEGRAM_PILOT_CONFIG", room_id, client_ip(request))
        db.commit()
    return RedirectResponse(PATH, 303)
