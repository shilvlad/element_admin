import json
from pathlib import Path
import sqlite3

from app.host_metrics import load_metrics
from scripts.collect_metrics import collect, DAY


def source(tmp_path):
    path = tmp_path/'synapse.db'
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE events(stream_ordering INTEGER PRIMARY KEY,sender TEXT,origin_server_ts INTEGER,type TEXT,outlier BOOLEAN DEFAULT 0,rejection_reason TEXT);
        CREATE TABLE users(name TEXT PRIMARY KEY); INSERT INTO users VALUES ('@local:test');''')
    return path


def test_read_only_wal_incremental_and_periods(tmp_path, monkeypatch):
    original_read = Path.read_text
    samples = iter(['cpu 100 0 0 100 0 0 0 0', 'cpu 150 0 0 150 0 0 0 0'])
    def read_text(path, *args, **kwargs):
        if str(path) == '/proc/stat':
            return next(samples)
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read_text)
    path = source(tmp_path)
    now = 1800000000
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executemany('INSERT INTO events(stream_ordering,sender,origin_server_ts,type) VALUES (?,?,?,?)', [
            (1,'@local:test',(now-10)*1000,'m.room.encrypted'),
            (2,'@remote:test',(now-10)*1000,'m.room.message'),
            (3,'@local:test',(now-2*DAY)*1000,'m.room.message'),
            (4,'@local:test',(now-10)*1000,'m.room.member')])
        db.commit()
        before = db.execute('SELECT * FROM events').fetchall()
        result = collect(path,tmp_path/'state',tmp_path/'public',['/'],now)
        assert db.execute('SELECT * FROM events').fetchall() == before
        assert result['messages']['users']['1'] == [dict(user='@local:test',count=1)]
        assert result['messages']['users']['7'][0]['count'] == 2
        assert not result['messages']['catching_up']
        result = collect(path,tmp_path/'state',tmp_path/'public',['/'],now+60)
        assert result['messages']['users']['7'][0]['count'] == 2
        assert load_metrics(tmp_path/'public/dashboard.json',now+60)['sample']['cpu'] is not None
        assert load_metrics(tmp_path/'public/dashboard.json',now+241) is None


def test_backfill_bounded_and_missing_source(tmp_path):
    path = source(tmp_path)
    with sqlite3.connect(path) as db:
        db.executemany('INSERT INTO events(stream_ordering,sender,origin_server_ts,type) VALUES (?, ?, ?, ?)', [(i,'@local:test',1800000000000,'m.room.message') for i in range(6000)])
    first = collect(path,tmp_path/'state',tmp_path/'public',['/'],1800000000)
    assert first['messages']['catching_up']
    assert first['messages']['users']['1'][0]['count'] == 5000
    second = collect(path,tmp_path/'state',tmp_path/'public',['/'],1800000060)
    assert not second['messages']['catching_up']
    assert second['messages']['users']['1'][0]['count'] == 6000
    path.unlink()
    error = collect(path,tmp_path/'state',tmp_path/'public',['/'],1800000120)
    assert error['messages']['error']
    assert not path.exists()
    assert load_metrics(tmp_path/'public/dashboard.json',1800000120)


def test_bad_export(tmp_path):
    path = tmp_path/'metrics.json'
    for value in ('{', '{}', 'null', '{"version":2}', '{"version":1,"collected_at":"oops"}'):
        path.write_text(value)
        assert load_metrics(path) is None


def test_diagnostics_requires_auth(client):
    assert client.get('/diagnostics',follow_redirects=False).status_code == 303


def test_render_dashboard_and_escape_names(client,monkeypatch,tmp_path):
    from test_registration import login
    from unittest.mock import Mock
    from app.config import settings
    import time
    path=source(tmp_path)
    now=int(time.time())
    collect(path,tmp_path/'state',tmp_path/'public',['/'],now)
    export=tmp_path/'public/dashboard.json'
    data=json.loads(export.read_text())
    data['messages']['users']['1']=[dict(user='<script>alert(1)</script>',count=1)]
    export.write_text(json.dumps(data))
    monkeypatch.setattr(settings,'host_metrics_file',str(export))
    monkeypatch.setattr('app.main.MatrixClient',lambda: Mock())
    login(client,monkeypatch)
    response=client.get('/diagnostics')
    assert response.status_code == 200
    assert 'База Synapse' in response.text
    assert '&lt;script&gt;' in response.text
    assert '<script>alert' not in response.text
    export.unlink()
    assert 'данные устарели' in client.get('/diagnostics').text


def test_retention_and_source_replacement(tmp_path):
    path=source(tmp_path)
    now=1800000000
    with sqlite3.connect(path) as db:
        db.execute('INSERT INTO events(stream_ordering,sender,origin_server_ts,type) VALUES (1,?,?,?)',('@local:test',now*1000,'m.room.message'))
    collect(path,tmp_path/'state',tmp_path/'public',['/'],now)
    result=collect(path,tmp_path/'state',tmp_path/'public',['/'],now+31*DAY)
    assert result['messages']['users']['30'] == []
    replacement=tmp_path/'other.db'
    with sqlite3.connect(replacement) as db:
        db.executescript('CREATE TABLE events(stream_ordering INTEGER PRIMARY KEY,sender TEXT,origin_server_ts INTEGER,type TEXT,outlier BOOLEAN DEFAULT 0,rejection_reason TEXT); CREATE TABLE users(name TEXT);')
    replacement.replace(path)
    result=collect(path,tmp_path/'state',tmp_path/'public',['/'],now+31*DAY+60)
    assert not result['messages']['error']
    assert result['messages']['users']['30'] == []
