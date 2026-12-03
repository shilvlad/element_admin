from scripts.install_metrics import config_paths,update_env


def test_config_arguments():
    assert config_paths(['python','-m','synapse.app.homeserver','-c','/etc/main.yaml','--config-path=/etc/conf.d']) == ['/etc/main.yaml','/etc/conf.d']


def test_env_preserves_secrets_and_updates_once():
    original='# settings\nSECRET_KEY=keep\nHOST_METRICS_DIR=old\nexport HOST_METRICS_DIR=duplicate\n'
    values={'HOST_METRICS_DIR':'/var/lib/public'}
    new=update_env(original,values)
    assert 'SECRET_KEY=keep' in new
    assert new.count('HOST_METRICS_DIR=')==1
    assert update_env(new,values)==new


def test_proxy_bootstrap_preserves_existing_trust(tmp_path,monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys,json
    # Standalone scripts intentionally resolve sibling modules when executed on the host.
    monkeypatch.syspath_prepend(str(Path('scripts').resolve()))
    import predeploy_backup as installer
    (tmp_path/'.env').write_text('SECRET_KEY=private\n')
    monkeypatch.setattr(installer.subprocess,'check_output',lambda *a,**k:json.dumps({'network':{'Gateway':'172.20.0.1'}}))
    installer.configure_proxy(tmp_path)
    assert 'TRUSTED_PROXIES=127.0.0.1,::1,172.20.0.1' in (tmp_path/'.env').read_text()
    (tmp_path/'.env').write_text('TRUSTED_PROXIES=127.0.0.1\n')
    installer.configure_proxy(tmp_path)
    assert (tmp_path/'.env').read_text()=='TRUSTED_PROXIES=127.0.0.1\n'
    assert (tmp_path/'.env.before-proxy').stat().st_mode & 0o777==0o600


def test_predeploy_snapshot_reads_live_wal(tmp_path,monkeypatch):
    import sqlite3
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path('scripts').resolve()))
    import predeploy_backup as installer
    from app.config import settings
    source=tmp_path/'panel.db'
    monkeypatch.setattr(settings,'database_url','sqlite:///'+str(source))
    with sqlite3.connect(source) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE kept(value TEXT)')
        db.execute("INSERT INTO kept VALUES ('committed')");db.commit()
        exec(installer.CODE,{})
        backups=list((tmp_path/'backups').glob('predeploy-*.sqlite3'))
        assert len(backups)==1
        with sqlite3.connect(backups[0]) as copy: assert copy.execute('SELECT value FROM kept').fetchone()[0]=='committed'
        assert backups[0].stat().st_mode & 0o777==0o600
