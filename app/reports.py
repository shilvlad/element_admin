from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from .access import can
from .config import settings
from .admin_views import fmt_time, room_url
from .db import AuditLog, PanelAdmin, SessionLocal, audit
from .matrix import MatrixClient, MatrixError

router = APIRouter()
DECISIONS = ('REPORT_REVIEW', 'REPORT_CLOSED')
ASSIGNMENT = 'REPORT_ASSIGNED'
REPORT_ACTIONS = (*DECISIONS, ASSIGNMENT)


def moderators(db):
    accounts = db.scalars(select(PanelAdmin.username).where(
        PanelAdmin.active.is_(True), PanelAdmin.role.in_(('moderator', 'admin'))))
    return sorted({settings.admin_username, *accounts})


def can_assign(request, current, eligible):
    return not current or current not in eligible or current == request.session['username'] or can(request, 'admin')



def history(db, targets):
    return db.scalars(select(AuditLog).where(
        AuditLog.target.in_(targets), AuditLog.action.in_(REPORT_ACTIONS)
    ).order_by(AuditLog.id.desc())).all()


def upstream(call):
    try:
        return call()
    except MatrixError as exc:
        raise HTTPException(404 if exc.status_code == 404 else 502,
                            'Не удалось получить жалобы из Synapse') from None


@router.get('/reports')
def reports(request: Request, status: Literal['all', 'new', 'reviewed'] = 'all',
            offset: int = Query(0, ge=0),
            owner: Literal['all', 'mine', 'unassigned'] = 'all'):
    from .main import templates

    data = upstream(lambda: MatrixClient().event_reports(offset))
    rows = data.get('event_reports', [])
    with SessionLocal() as db:
        eligible = set(moderators(db))
        decisions, assignments = {}, {}
        for entry in history(db, [f'report:{row["id"]}' for row in rows]):
            if entry.action == ASSIGNMENT:
                assignments.setdefault(entry.target, entry.details)
            else:
                decisions.setdefault(entry.target, entry.action)
    items = []
    for row in rows:
        target = f'report:{row["id"]}'
        decision = decisions.get(target)
        assignee = assignments.get(target)
        if status != 'all' and (decision is None) != (status == 'new'):
            continue
        if owner == 'mine' and assignee != request.session['username']:
            continue
        if owner == 'unassigned' and assignee in eligible:
            continue
        items.append((row, decision, assignee, assignee in eligible))
    return templates.TemplateResponse('reports.html', dict(request=request, items=items,
        status=status, owner=owner, offset=offset, next_token=data.get('next_token'), fmt_time=fmt_time),
        headers={'Cache-Control': 'no-store'})


@router.get('/reports/{report_id}')
def report(request: Request, report_id: int):
    from .main import templates

    data = upstream(lambda: MatrixClient().event_report(report_id))
    with SessionLocal() as db:
        entries = history(db, [f'report:{report_id}'])
        eligible = moderators(db)
    decision = next((entry for entry in entries if entry.action in DECISIONS), None)
    assignment = next((entry for entry in entries if entry.action == ASSIGNMENT), None)
    assignee = assignment.details if assignment else None
    opened = not decision or decision.action != 'REPORT_CLOSED'
    editable = opened and can_assign(request, assignee, eligible)
    room_id, event_id = data.get('room_id'), data.get('event_id')
    event_link = None
    if room_id and event_id:
        event_link = 'https://matrix.to/#/' + quote(room_id, safe='') + '/' + quote(event_id, safe='')
    return templates.TemplateResponse('report.html', dict(request=request, report=data, report_id=report_id,
        entries=entries, decision=decision, assignee=assignee, assignee_active=assignee in eligible,
        assignment_id=assignment.id if assignment else 0, editable=editable, moderators=eligible,
        event_link=event_link, room_url=room_url),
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
        entries = history(db, [target])
        previous = next((entry.action for entry in entries if entry.action in DECISIONS), None)
        current = next((entry.details for entry in entries if entry.action == ASSIGNMENT), None)
        if previous == 'REPORT_CLOSED' or previous == action:
            raise HTTPException(409, 'Такое решение уже принято или жалоба закрыта')
        if not can_assign(request, current, moderators(db)):
            raise HTTPException(409, 'Жалобу разбирает другой модератор')
        audit(db, actor(request), action, target, client_ip(request), comment.strip())
        db.commit()
    return RedirectResponse(f'/reports/{report_id}', 303)


@router.post('/reports/{report_id}/assign')
def assign(request: Request, report_id: int, assignee: str = Form(..., max_length=255),
           assignment_id: int = Form(..., ge=0)):
    from .main import actor, client_ip

    upstream(lambda: MatrixClient().event_report(report_id))
    target = f'report:{report_id}'
    with SessionLocal() as db:
        entries = history(db, [target])
        if any(entry.action == 'REPORT_CLOSED' for entry in entries):
            raise HTTPException(409, 'Жалоба закрыта')
        previous = next((entry for entry in entries if entry.action == ASSIGNMENT), None)
        eligible = moderators(db)
        if assignment_id != (previous.id if previous else 0):
            raise HTTPException(409, 'Ответственный изменился. Обновите страницу')
        current = previous.details if previous else None
        if not can_assign(request, current, eligible):
            raise HTTPException(409, 'Жалобу разбирает другой модератор')
        if assignee not in eligible:
            raise HTTPException(400, 'Выберите действующего модератора')
        if assignee != current:
            audit(db, actor(request), ASSIGNMENT, target, client_ip(request), assignee)
            db.commit()
    return RedirectResponse(f'/reports/{report_id}', 303)
