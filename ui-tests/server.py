"""Deterministic UI fixture server, never imports production credentials."""
import asyncio
import time
from unittest.mock import Mock

from app import main,status_checks,outbox
from app.config import settings
from app.db import PanelSetting,SessionLocal
from app.host_metrics import chart
from scripts.collect_metrics import collect

async def idle(): await asyncio.Event().wait()
status_checks.worker=idle
outbox.worker=idle
matrix=Mock()
matrix.list_users.return_value={'users':[{'name':'@example:example.invalid','displayname':'Example','admin':False,'deactivated':False}]}
matrix.list_rooms.return_value={'rooms':[{'room_id':'!room:example.invalid','name':'Global','joined_members':1}],'total_rooms':1}
matrix.whoami.return_value='@admin:example.invalid'
main.MatrixClient=lambda:matrix
import app.admin_views,app.notifications
app.admin_views.MatrixClient=lambda:matrix
app.notifications.MatrixClient=lambda:matrix


def metrics(*args):
    graph=chart([10,20,30,15])
    return dict(updated='test',sample=dict(cpu=15,disks=[dict(name='/',percent=20,label='2 / 10 ГиБ',chart=graph)]),cpu_chart=graph,memory_chart=graph,memory_percent=30,memory_label='1 / 4 ГиБ',database_label='0.1 ГиБ',trend_chart=graph,messages=dict(error=None,catching_up=False,users={'1':[],'7':[],'30':[]}))
main.load_metrics=metrics
app=main.app
