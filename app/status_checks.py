import asyncio
import json
import time

from fastapi import APIRouter,Request
from fastapi.responses import RedirectResponse
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from .db import PanelSetting,SessionLocal

router=APIRouter()
KEY='dashboard_snapshot'


def load_snapshot():
    with SessionLocal() as db:
        row=db.get(PanelSetting,KEY)
        try: return json.loads(row.value) if row else {}
        except (ValueError,TypeError): return {}


def refresh_snapshot(force=False):
    from .main import MatrixClient, synapse_update_status
    now=int(time.time())
    # Persist a lease; all workers/processes share it. No external I/O in GET /.
    with SessionLocal() as db:
        row=db.get(PanelSetting,'dashboard_check_lease')
        if row is None:
            db.add(PanelSetting(key='dashboard_check_lease',value='0'))
            try: db.commit()
            except IntegrityError: db.rollback()
        changed=db.execute(update(PanelSetting).where(PanelSetting.key=='dashboard_check_lease',PanelSetting.value < str(now)).values(value=str(now+120)))
        db.commit()
        if not changed.rowcount: return False
    if force:
        from .updates import _lock,_cache
        with _lock: _cache['expires']=0
    previous=load_snapshot()
    result=dict(checked_at=now,available=False,total=None,active=None,deactivated=None,seen=None)
    try:
        users=MatrixClient().list_users(include_deactivated=True).get('users',[])
        result.update(available=True,total=len(users),deactivated=sum(bool(u.get('deactivated')) for u in users))
        result['active']=result['total']-result['deactivated']
        if any('last_seen_ts' in u for u in users): result['seen']=sum((u.get('last_seen_ts') or 0)>=(now-86400)*1000 for u in users)
        result['users_checked_at']=now
    except Exception:
        result.update({k:previous.get(k) for k in ('total','active','deactivated','seen','users_checked_at')})
    try: result['synapse_update']=synapse_update_status()
    except Exception: result['synapse_update']=dict(previous.get('synapse_update',{}),release_error=True,version_error=True,update_available=None)
    with SessionLocal() as db:
        db.merge(PanelSetting(key=KEY,value=json.dumps(result)))
        from .health_alerts import check_alerts
        check_alerts(db, result["available"])
        db.merge(PanelSetting(key='dashboard_check_lease',value=str(int(time.time())+60)))
        db.commit()
    return True


async def worker():
    await asyncio.sleep(2)
    due=0
    while True:
        try:
            with SessionLocal() as db:
                request=db.get(PanelSetting,'dashboard_refresh_requested')
                requested=bool(request and request.value=='true')
            if time.time()>=due or requested:
                completed=await asyncio.to_thread(refresh_snapshot,requested)
                due=time.time()+(300 if completed else 5)
                if completed and requested:
                    with SessionLocal() as db:
                        db.merge(PanelSetting(key='dashboard_refresh_requested',value='false'))
                        db.commit()
        except Exception:
            due=time.time()+5
        await asyncio.sleep(5)


@router.post('/updates/refresh')
def refresh(request:Request):
    from .guards import consume_limit
    consume_limit('status-refresh',1,60)
    # Expire the persisted result; the background worker picks it up below.
    with SessionLocal() as db:
        db.merge(PanelSetting(key='dashboard_refresh_requested',value='true'))
        db.commit()
    return RedirectResponse('/?refresh=queued',303)
