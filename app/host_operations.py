import re

import httpx
from fastapi import APIRouter,Form,HTTPException,Request
from fastapi.responses import RedirectResponse

from .config import settings
from .db import SessionLocal,audit

router=APIRouter()


def host_call(method,path,payload=None):
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=settings.host_operations_socket),timeout=15,trust_env=False) as client:
            response=client.request(method,'http://localhost'+path,json=payload)
            if response.status_code not in (200,202): raise HTTPException(409,'Операция недоступна: проверьте разрешённую версию и состояние службы')
            return response.json()
    except (httpx.HTTPError,ValueError): raise HTTPException(503,'Служба обновления на хосте не подключена') from None


def stable_version(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        return tuple(map(int, value.split(".")))
    return None


def upgrade_options(status):
    allowed = status.get("allowed_versions") or []
    if not allowed:
        return [], "На хосте пока не разрешена ни одна версия. Добавьте проверенную версию в allowed_versions файла /etc/element-admin-host.json."
    current = stable_version(status.get("current"))
    if current is None:
        return [], "Служба не смогла определить установленную стабильную версию Synapse."
    versions = sorted({version for version in allowed
                       if stable_version(version) is not None and stable_version(version) > current},
                      key=stable_version, reverse=True)
    if not versions:
        return [], "Среди разрешённых на хосте версий нет версии новее установленной."
    if status.get("job", {}).get("status") in ("RUNNING", "RECOVERY_REQUIRED"):
        return [], "Выбор версии будет доступен после завершения операции или восстановления."
    return versions, None


@router.get('/host-operations')
def page(request: Request):
    from .main import templates

    try:
        status = host_call('GET', '/status')
    except HTTPException as exc:
        return templates.TemplateResponse('host_operations.html', dict(request=request, error=exc.detail))
    versions, unavailable = upgrade_options(status)
    return templates.TemplateResponse('host_operations.html', dict(
        request=request, status=status, versions=versions, unavailable=unavailable))


@router.post('/host-operations/upgrade')
def upgrade(request:Request,version:str=Form(...),confirmed:bool=Form(False)):
    if not confirmed: raise HTTPException(400,'Подтвердите остановку Synapse на время обновления')
    from .guards import consume_limit
    consume_limit('host-upgrade',1,300)
    host_call('POST','/upgrade',dict(version=version,actor=request.session['username']))
    with SessionLocal() as db:
        audit(db,request.session['username'],'SYNAPSE_UPGRADE_REQUEST',version)
        db.commit()
    return RedirectResponse('/host-operations',303)
