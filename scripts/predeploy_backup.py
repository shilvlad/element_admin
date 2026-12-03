#!/usr/bin/env python3
"""Back up the currently running panel before deploying a schema change."""
import subprocess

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


if __name__=='__main__':
    result=subprocess.run(['docker','inspect','--format','{{.State.Running}}','synapse-user-manager'],text=True,capture_output=True)
    if result.returncode or result.stdout.strip()!='true':
        raise SystemExit('Existing panel is not running. Perform an explicit backup before deployment.')
    subprocess.run(['docker','exec','-i','synapse-user-manager','python','-'],input=CODE,text=True,check=True,timeout=30)
