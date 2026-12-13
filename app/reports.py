from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from .admin_views import fmt_time, room_url
from .db import AuditLog, SessionLocal, audit
from .matrix import MatrixClient, MatrixError

router = APIRouter()
DECISIONS = ('REPORT_REVIEW', 'REPORT_CLOSED')


def history(db, targets):
    return db.scalars(select(AuditLog).where(
        AuditLog.target.in_(targets), AuditLog.action.in_(DECISIONS)
    ).order_by(AuditLog.id.desc())).all()


def upstream(call):
    try:
        return call()
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502,
                            'Не удалось получить жалобы из Synapse') from None


@router.get('/reports')
def reports(request: Request, status: Literal['all', 'new', 'reviewed'] = 'all',
            offset: int = Query(0, ge=0)):
    from .main import templates

    data = upstream(lambda: MatrixClient().event_reports(offset))
    rows = data.get('event_reports', [])
    with SessionLocal() as db:
        latest = {}
        for decision in history(db, [f'report:{row["id"]}' for row in rows]):
            latest.setdefault(decision.target, decision.action)
    items = [(row, latest.get(f'report:{row["id"]}')) for row in rows]
    if status != 'all':
        items = [(row, action) for row, action in items if (action is None) == (status == 'new')]
    return templates.TemplateResponse('reports.html', dict(request=request, items=items,
        status=status, offset=offset, next_token=data.get('next_token'), fmt_time=fmt_time))


@router.get('/reports/{report_id}')
def report(request: Request, report_id: int):
    from .main import templates

    data = upstream(lambda: MatrixClient().event_report(report_id))
    with SessionLocal() as db:
        decisions = history(db, [f'report:{report_id}'])
    room_id, event_id = data.get('room_id'), data.get('event_id')
    event_link = None
    if room_id and event_id:
        event_link = 'https://matrix.to/#/' + quote(room_id, safe='') + '/' + quote(event_id, safe='')
    return templates.TemplateResponse('report.html', dict(request=request, report=data, report_id=report_id,
        decisions=decisions, event_link=event_link, room_url=room_url, fmt_time=fmt_time),
        headers={'Cache-Control': 'no-store'})


@router.post('/reports/{report_id}')
def decide(request: Request, report_id: int, decision: Literal['review', 'close'] = Form(...),
           comment: str = Form(..., max_length=1000)):
    from .main import actor, client_ip

    if not comment.strip():
        raise HTTPException(400, 'Укажите комментарий к решению')
    upstream(lambda: MatrixClient().event_report(report_id))
    target = f'report:{report_id}'
    action = 'REPORT_REVIEW' if decision == 'review' else 'REPORT_CLOSED'
    with SessionLocal() as db:
        previous = db.scalar(select(AuditLog.action).where(
            AuditLog.target == target, AuditLog.action.in_(DECISIONS)
        ).order_by(AuditLog.id.desc()).limit(1))
        if previous == 'REPORT_CLOSED' or previous == action:
            raise HTTPException(409, 'Такое решение уже принято или жалоба закрыта')
        audit(db, actor(request), action, target, client_ip(request), comment.strip())
        db.commit()
    return RedirectResponse(f'/reports/{report_id}', 303)
