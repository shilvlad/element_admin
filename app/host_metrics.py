"""Read the host's atomic export; never access the live Synapse database."""
import datetime
import json
import math
from pathlib import Path
import time


def percent(used, total):
    return round(100*used/total, 1) if total else 0


def size(value):
    return f'{value / 1024**3:.2f} ГиБ'


def chart(values):
    values = [float(v) if v is not None else None for v in values]
    valid = [v for v in values if v is not None and math.isfinite(v)]
    maximum = max(valid + [1])
    # Missing samples break the line instead of implying a zero value.
    paths, points = [], []
    for i, value in enumerate(values):
        if value is None or not math.isfinite(value):
            if points: paths.append(' '.join(points)); points=[]
        else:
            points.append(f'{i*600/max(1,len(values)-1):.1f},{100-value/maximum*95:.1f}')
    if points: paths.append(' '.join(points))
    return dict(paths=paths, maximum=round(maximum,1))


def load_metrics(filename, now=None):
    now = time.time() if now is None else now
    try:
        with Path(filename).open('rb') as stream:
            raw = stream.read(8*1024*1024+1)
        if len(raw) > 8*1024*1024: raise ValueError()
        data = json.loads(raw)
        if data['version'] != 1 or not 0 <= now-data['collected_at'] <= 180: raise ValueError()
        sample = data['sample']
        history = data['history']
        data['cpu_chart'] = chart([s['cpu'] for s in history])
        data['memory_chart'] = chart([percent(s['memory_used'],s['memory_total']) for s in history])
        data['memory_percent'] = percent(sample['memory_used'],sample['memory_total'])
        data['memory_label'] = size(sample['memory_used'])+' / '+size(sample['memory_total'])
        data['database_label'] = size(data['database_bytes'])
        for disk in sample['disks']:
            disk['chart'] = chart([next((percent(d['used'], d['total']) for d in s['disks'] if d['name'] == disk['name']), None) for s in history])
            disk['percent'] = percent(disk['used'],disk['total'])
            disk['label'] = size(disk['used'])+' / '+size(disk['total'])
        data['trend_chart'] = chart([d['count'] for d in data['messages']['trend']])
        data['updated'] = datetime.datetime.fromtimestamp(data['collected_at'], datetime.timezone.utc).strftime('%d.%m %H:%M UTC')
        return data
    except (OSError, ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError, AttributeError):
        return None
