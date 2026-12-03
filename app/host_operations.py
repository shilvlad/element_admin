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


@router.get('/host-operations')
def page(request:Request):
    from .main import templates
    try: status=host_call('GET','/status');error=None
    except HTTPException as exc: status={};error=exc.detail
    return templates.TemplateResponse('host_operations.html',dict(request=request,status=status,error=error))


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
