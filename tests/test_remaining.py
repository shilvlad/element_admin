import hashlib
import io
import json
from pathlib import Path
import time
import zipfile

from argon2 import PasswordHasher
import pytest
from sqlalchemy import create_engine,text

from app import access,outbox
from app.db import Base,PanelAdmin,PanelSetting,PasswordLink,Delivery,SessionLocal
from app.migrations import migrate
from test_registration import login


def test_legacy_migration_preserves_data_and_is_idempotent(tmp_path):
    engine=create_engine('sqlite:///'+str(tmp_path/'legacy.db'))
    for name in ('panel_settings','audit_log','registration_requests'):
        Base.metadata.tables[name].create(engine)
    with engine.begin() as conn: conn.execute(text("INSERT INTO panel_settings VALUES ('kept','yes')"))
    migrate(engine,Base.metadata);migrate(engine,Base.metadata)
    with engine.connect() as conn:
        assert conn.scalar(text('SELECT COUNT(*) FROM schema_migrations'))==2
        assert conn.scalar(text("SELECT value FROM panel_settings WHERE key='kept'"))=='yes'
    with engine.begin() as conn: conn.execute(text("INSERT INTO schema_migrations VALUES (999,'later')"))
    with pytest.raises(RuntimeError): migrate(engine,Base.metadata)


@pytest.mark.parametrize('role,path,status',[('viewer','/backups',403),('viewer','/settings',403),('operator','/admins',403),('moderator','/backups/download',403)])
def test_roles_are_enforced_on_server(client,role,path,status):
    with SessionLocal() as db:
        db.add(PanelAdmin(username='staff',password_hash=PasswordHasher().hash('password8'),role=role,active=True,session_version=1));db.commit()
    assert client.post('/login',data=dict(username='staff',password='password8'),follow_redirects=False).status_code==303
    response=client.post(path,follow_redirects=False) if path.endswith('download') else client.get(path,follow_redirects=False)
    assert response.status_code==status
    with SessionLocal() as db: db.get(PanelAdmin,'staff').active=False;db.commit()
    assert client.get('/',follow_redirects=False).status_code==303


def test_backup_restores_data_and_saves_current_database(client,monkeypatch):
    from app.backups import archive,restore,db_path
    login(client,monkeypatch)
    with SessionLocal() as db: db.merge(PanelSetting(key='keep',value='old'));db.commit()
    data=archive()
    with SessionLocal() as db: db.get(PanelSetting,'keep').value='changed';db.commit()
    restore(data)
    with SessionLocal() as db: assert db.get(PanelSetting,'keep').value=='old'
    assert list((db_path().parent/'backups').glob('pre-restore-*'))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        manifest=json.loads(z.read('manifest.json'));raw=z.read('panel.sqlite3')
    manifest['key']='wrong'
    invalid=io.BytesIO()
    with zipfile.ZipFile(invalid,'w') as z:
        z.writestr('manifest.json',json.dumps(manifest));z.writestr('panel.sqlite3',raw);z.writestr('settings.json','{}')
    with pytest.raises(Exception): restore(invalid.getvalue())
    with SessionLocal() as db: assert db.get(PanelSetting,'keep').value=='old'


def test_one_time_password_link_not_reusable(client,monkeypatch):
    from unittest.mock import Mock
    from app.password_links import digest
    matrix=Mock()
    monkeypatch.setattr('app.password_links.MatrixClient',lambda:matrix)
    token='a'*43
    with SessionLocal() as db: db.add(PasswordLink(token_hash=digest(token),user_id='@user:test',expires_at=int(time.time())+600,state='PENDING'));db.commit()
    assert client.get('/password-link/open').status_code==200
    form=dict(token=token,password='password8',password_confirm='password8')
    assert client.post('/password-link/submit',data=form).status_code==200
    assert client.post('/password-link/submit',data=form).status_code==410
    matrix.reset_password.assert_called_once_with('@user:test','password8')
    with SessionLocal() as db: assert db.get(PasswordLink,digest(token)).state=='USED'


def test_queue_deduplicates_and_retries_without_exposing_payload(monkeypatch):
    from unittest.mock import Mock
    sender=Mock(side_effect=RuntimeError('token-secret'))
    monkeypatch.setattr(outbox,'deliver',sender)
    with SessionLocal() as db:
        outbox.enqueue(db,'unique','matrix','@a:test',{'secret':'password'});db.commit()
        outbox.enqueue(db,'unique','matrix','@a:test',{'secret':'password'});db.commit()
    outbox.process_due()
    with SessionLocal() as db:
        row=db.query(Delivery).one();assert row.status=='ERROR' and row.attempts==1
        assert 'token-secret' not in row.error and 'password' not in row.payload_enc
        row.next_attempt=0;db.commit()
    sender.side_effect=None
    outbox.process_due();outbox.process_due()
    assert sender.call_count==2
    with SessionLocal() as db:
        row=db.query(Delivery).one();assert row.status=='SENT' and row.payload_enc is None


def test_proxy_rejects_spoofed_headers():
    import asyncio
    from app.proxy import TrustedProxyMiddleware
    seen=[]
    async def app(scope,receive,send): seen.append(scope)
    middleware=TrustedProxyMiddleware(app,'127.0.0.1')
    def call(peer,headers): asyncio.run(middleware(dict(type='http',client=(peer,1),headers=headers,scheme='http'),None,None))
    call('9.9.9.9',[(b'x-forwarded-for',b'1.1.1.1')]);assert seen[-1]['client'][0]=='9.9.9.9'
    call('127.0.0.1',[(b'x-forwarded-for',b'fake, 1.1.1.1')]);assert seen[-1]['client'][0]=='127.0.0.1'
    call('127.0.0.1',[(b'x-forwarded-for',b'fake, 1.1.1.1')]);assert seen[-1]['client'][0]=='127.0.0.1'
    call('127.0.0.1',[(b'x-forwarded-for',b'1.1.1.1'),(b'x-forwarded-proto',b'https')]);assert seen[-1]['client'][0]=='1.1.1.1' and seen[-1]['scheme']=='https'


def test_empty_status_get_does_not_make_external_requests(client,monkeypatch):
    from unittest.mock import Mock
    login(client,monkeypatch)
    matrix=Mock(side_effect=AssertionError('GET must not call Matrix'))
    monkeypatch.setattr('app.main.MatrixClient',matrix)
    assert client.get('/').status_code==200
    matrix.assert_not_called()


def test_moderator_cannot_grant_matrix_admin(client):
    with SessionLocal() as db:
        db.add(PanelAdmin(username='mod',password_hash=PasswordHasher().hash('password8'),role='moderator',active=True,session_version=1));db.commit()
    client.post('/login',data=dict(username='mod',password='password8'))
    assert client.post('/requests/999/approve',data=dict(is_admin='true')).status_code==403


def test_smtp_uncertainty_needs_manual_retry(monkeypatch):
    import smtplib
    from unittest.mock import Mock
    monkeypatch.setattr(outbox,'deliver',Mock(side_effect=smtplib.SMTPServerDisconnected('secret')))
    with SessionLocal() as db: outbox.enqueue(db,'smtp','password-link','a@test',dict(link='secret'));db.commit()
    outbox.process_due();outbox.process_due()
    with SessionLocal() as db:
        row=db.query(Delivery).one();assert row.status=='UNCERTAIN' and row.attempts==1
        assert 'secret' not in row.error


def test_host_agent_preparation_failure_never_stops_synapse(tmp_path,monkeypatch):
    from scripts import host_agent as h
    from unittest.mock import Mock
    state=tmp_path/'state';state.mkdir()
    database=tmp_path/'synapse.db';database.write_bytes(b'placeholder')
    monkeypatch.setattr(h,'STATE',state)
    monkeypatch.setattr(h,'ENVIRONMENTS',tmp_path/'envs')
    monkeypatch.setattr(h,'installed_version',lambda _: '1.0.0')
    monkeypatch.setattr(h.shutil,'disk_usage',lambda _:type('Disk',(),dict(free=10**12))())
    calls=[]
    def execute(args,**kwargs):
        calls.append(args)
        if 'pip' in args: raise RuntimeError('No wheel')
    monkeypatch.setattr(h,'execute',execute)
    assert h.upgrade(dict(python='/python',database=str(database),allowed_versions=['1.1.0']), '1.1.0','admin')
    assert not any(a[:2]==['systemctl','stop'] for a in calls)
    assert h.read_state()['status']=='FAILED'
    assert not h.approved(dict(python='/python',allowed_versions=['1.1.0']), '1.1.0;rm -rf /')


def test_password_link_expiry_and_failure_consumes_token(client,monkeypatch):
    from unittest.mock import Mock
    from app.password_links import digest
    matrix=Mock();matrix.reset_password.side_effect=TimeoutError('secret')
    monkeypatch.setattr('app.password_links.MatrixClient',lambda:matrix)
    with SessionLocal() as db:
        db.add(PasswordLink(token_hash=digest('a'*43),user_id='@a:test',expires_at=int(time.time())-1,state='PENDING'))
        db.add(PasswordLink(token_hash=digest('b'*43),user_id='@b:test',expires_at=int(time.time())+600,state='PENDING'));db.commit()
    form=dict(password='password8',password_confirm='password8')
    assert client.post('/password-link/submit',data=dict(form,token='a'*43)).status_code==410
    response=client.post('/password-link/submit',data=dict(form,token='b'*43))
    assert response.status_code==502 and 'secret' not in response.text
    assert client.post('/password-link/submit',data=dict(form,token='b'*43)).status_code==410
    matrix.reset_password.assert_called_once()


def test_failed_host_health_keeps_backup_and_requires_manual_recovery(tmp_path,monkeypatch):
    import sqlite3
    from scripts import host_agent as h
    state=tmp_path/'state';state.mkdir()
    database=tmp_path/'synapse.db'
    with sqlite3.connect(database) as db: db.execute('CREATE TABLE kept(value TEXT)');db.execute("INSERT INTO kept VALUES ('data')")
    config_file=tmp_path/'homeserver.yaml';config_file.write_text('server_name: test.invalid')
    key=tmp_path/'signing.key';key.write_text('test-only')
    override=tmp_path/'override.conf';override.write_text('[Service]\nOld=yes\n')
    monkeypatch.setattr(h,'STATE',state);monkeypatch.setattr(h,'ENVIRONMENTS',tmp_path/'envs');monkeypatch.setattr(h,'OVERRIDE',override)
    monkeypatch.setattr(h,'CONFIG',tmp_path/'agent.json')
    monkeypatch.setattr(h,'installed_version',lambda p:'1.1.0' if '1.1.0' in p else '1.0.0')
    monkeypatch.setattr(h.shutil,'disk_usage',lambda _:type('Disk',(),dict(free=10**12))())
    calls=[]
    monkeypatch.setattr(h,'execute',lambda args,**kwargs:calls.append(args))
    monkeypatch.setattr(h,'HEALTH_TIMEOUT',0)
    config=dict(python='/old-python',database=str(database),allowed_versions=['1.1.0'],config_paths=[str(config_file)],signing_key=str(key))
    assert h.upgrade(config,'1.1.0','admin')
    result=h.read_state();assert result['status']=='RECOVERY_REQUIRED'
    backup=Path(result['backup'])
    with sqlite3.connect(backup/'synapse.sqlite3') as db: assert db.execute('SELECT value FROM kept').fetchone()[0]=='data'
    assert json.loads((backup/'manifest.json').read_text())['previous_override']=='[Service]\nOld=yes\n'
    assert calls[-1]==['systemctl','stop','matrix-synapse.service']
    assert config['python']=='/old-python'


def test_health_alerts_only_notify_on_transitions():
    from app.health_alerts import observe

    with SessionLocal() as db:
        for index, available in enumerate([False, True, False, False, False, False, True, True]):
            observe(db, 'test', 'Test service', available)
            db.commit()
            assert db.query(Delivery).count() == (0 if index < 4 else 1 if index < 6 else 2)

def test_manual_status_refresh_invalidates_release_cache_and_is_limited(client,monkeypatch):
    from unittest.mock import Mock
    from app import updates,status_checks
    login(client,monkeypatch)
    assert client.post('/updates/refresh',follow_redirects=False).status_code==303
    assert client.post('/updates/refresh',follow_redirects=False).status_code==429
    matrix=Mock();matrix.list_users.return_value={'users':[]}
    monkeypatch.setattr('app.main.MatrixClient',lambda:matrix)
    updates._cache['expires']=99999999999
    assert status_checks.refresh_snapshot(force=True)
    assert updates._cache['expires']==0
    assert status_checks.load_snapshot()['available']
