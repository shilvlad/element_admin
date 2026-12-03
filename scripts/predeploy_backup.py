#!/usr/bin/env python3
"""Back up the currently running panel before deploying a schema change."""
import subprocess
import ipaddress
import json
from pathlib import Path
import re

from install_metrics import update_env

CODE='''import os,sqlite3,time
from pathlib import Path
from sqlalchemy.engine import make_url
from app.config import settings
url=make_url(settings.database_url)
if url.drivername!='sqlite' or not url.database or url.database==':memory:': raise SystemExit('Predeploy backup requires file-backed SQLite')
source=Path(url.database).resolve(strict=True)
folder=source.parent/'backups'
folder.mkdir(mode=0o700,exist_ok=True)
target=folder/('predeploy-'+str(time.time_ns())+'.sqlite3')
deadline=time.monotonic()+20
def progress(*args):
 if time.monotonic()>deadline: raise TimeoutError('Backup deadline')
with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as src,sqlite3.connect(target) as dst:
 src.backup(dst,pages=128,progress=progress,sleep=.05)
os.chmod(target,0o600)
print('Panel predeploy backup: '+target.name)
'''


def configure_proxy(root):
    env=root/'.env'
    original=env.read_text()
    if re.search(r'^\s*(?:export\s+)?TRUSTED_PROXIES\s*=',original,re.M): return
    networks=json.loads(subprocess.check_output(['docker','inspect','--format','{{json .NetworkSettings.Networks}}','synapse-user-manager'],text=True))
    trusted=['127.0.0.1','::1']+[str(ipaddress.ip_address(v['Gateway'])) for v in networks.values() if v.get('Gateway')]
    try:
        backup=root/'.env.before-proxy'
        if not backup.exists(): backup.write_text(original);backup.chmod(0o600)
        env.write_text(update_env(original,dict(TRUSTED_PROXIES=','.join(dict.fromkeys(trusted)))))
        print('Trusted proxy addresses configured from the panel Docker gateway.')
    except PermissionError:
        print('Cannot write panel environment: configure TRUSTED_PROXIES from Docker gateway as root.')


if __name__=='__main__':
    result=subprocess.run(['docker','inspect','--format','{{.State.Running}}','synapse-user-manager'],text=True,capture_output=True)
    if result.returncode or result.stdout.strip()!='true':
        raise SystemExit('Existing panel is not running. Perform an explicit backup before deployment.')
    subprocess.run(['docker','exec','-i','synapse-user-manager','python','-'],input=CODE,text=True,check=True,timeout=30)

    configure_proxy(Path(__file__).resolve().parent.parent)
