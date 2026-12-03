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
