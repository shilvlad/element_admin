import json
from pathlib import Path
from uuid import uuid4

from .config import settings
from .db import PanelSetting
from .host_metrics import load_metrics
from .outbox import enqueue


def check_alerts(db, synapse_available):
    if not settings.health_alerts_enabled:
        return
    observe(db, 'synapse', 'Synapse Admin API', synapse_available)
    # A missing initial export is normal until the collector is installed.
    key = 'health:metrics'
    if Path(settings.host_metrics_file).is_file() or db.get(PanelSetting, key):
        observe(db, 'metrics', 'Сборщик метрик', load_metrics(settings.host_metrics_file) is not None)


def observe(db, service, label, available):
    key = 'health:' + service
    row = db.get(PanelSetting, key)
    state = json.loads(row.value) if row else {'failures': 0, 'down': False}
    state['failures'] = 0 if available else min(3, state['failures'] + 1)
    if available and state['down']:
        state['down'] = False
        message = f'{label}: работа восстановлена.'
    elif state['failures'] == 3 and not state['down']:
        state['down'] = True
        message = f'{label}: три последовательные проверки завершились ошибкой.'
    else:
        message = None
    if message:
        enqueue(db, f'health:{service}:{uuid4().hex}', 'health', settings.admin_email,
                {'message': message + '\n' + settings.app_base_url.rstrip('/') + '/diagnostics'})
    db.merge(PanelSetting(key=key, value=json.dumps(state)))
