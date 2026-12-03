#!/usr/bin/env python3
"""Root-owned Unix-socket service; only approved Synapse versions, never shell commands."""
import fcntl
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import sqlite3
import struct
import subprocess
import tarfile
import threading
import time
import urllib.request

CONFIG=Path('/etc/element-admin-host.json')
STATE=Path('/var/lib/element-admin-host')
SOCKET=Path('/run/element-admin-host/control.sock')
REQUEST_LOCK=threading.Lock()
HEALTH_TIMEOUT=120
ENVIRONMENTS=Path('/opt/element-admin-synapse')
OVERRIDE=Path('/etc/systemd/system/matrix-synapse.service.d/90-element-admin.conf')
VERSION=re.compile(r'^\d+\.\d+\.\d+$')


def atomic(path,data):
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data))
    temporary.chmod(0o600)
    os.replace(temporary,path)


def read_state():
    try: return json.loads((STATE/'job.json').read_text())
    except (OSError,ValueError): return dict(status='IDLE')


def execute(args,timeout=600):
    # No shell, no logs containing package URLs or configuration secrets.
    subprocess.run(args,check=True,timeout=timeout,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)


def installed_version(python):
    return subprocess.check_output([python,'-c','import importlib.metadata; print(importlib.metadata.version("matrix-synapse"))'],text=True,timeout=10).strip()


def approved(config,version):
    if not VERSION.fullmatch(version) or version not in config.get('allowed_versions',[]): return False
    current=installed_version(config['python'])
    return VERSION.fullmatch(current) and tuple(map(int,version.split('.')))>tuple(map(int,current.split('.')))


def upgrade(config,version,actor):
    lock=(STATE/'operation.lock').open('a')
    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: lock.close();return False
    previous_mask=os.umask(0o077)
    state=dict(status='RUNNING',phase='PREPARE',version=version,actor=actor,started_at=int(time.time()))
    atomic(STATE/'job.json',state)
    def phase(value): state['phase']=value;atomic(STATE/'job.json',state)
    stopped=False
    try:
        if not approved(config,version): raise ValueError('Version not approved')
        database=Path(config['database']).resolve(strict=True)
        if shutil.disk_usage(database.parent).free < database.stat().st_size*2+1024**3: raise OSError('Insufficient disk')
        newenv=ENVIRONMENTS/version
        # Prepare a separate environment. The currently running installation stays intact.
        newenv.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
        newenv.parent.chmod(0o755)
        if newenv.exists(): shutil.rmtree(newenv)
        os.umask(0o022)
        execute([config['python'],'-m','venv',str(newenv)])
        python=str(newenv/'bin/python')
        execute([python,'-m','pip','install','--only-binary=:all:','matrix-synapse=='+version],timeout=1200)
        if installed_version(python)!=version: raise ValueError('Version mismatch')
        execute([python,'-c','import synapse.app.homeserver'])
        os.umask(0o077)
        phase('BACKUP')
        backup=STATE/'backups'/str(time.time_ns())
        backup.mkdir(mode=0o700,parents=True)
        state['backup']=str(backup)
        override=OVERRIDE
        atomic(backup/'manifest.json',dict(previous_override=override.read_text() if override.exists() else None,previous_python=config['python'],version=installed_version(config['python'])))
        with tarfile.open(backup/'configuration.tar','w') as archive:
            for i,path in enumerate(config['config_paths']+[config['signing_key']]):
                archive.add(path,arcname=f'config-{i}',recursive=True)
        stopped=True
        execute(['systemctl','stop','matrix-synapse.service'],timeout=120)
        with sqlite3.connect(database.as_uri()+'?mode=ro',uri=True) as src,sqlite3.connect(backup/'synapse.sqlite3') as dst:
            src.backup(dst)
        phase('SWITCH')
        args=[python,'-m','synapse.app.homeserver']
        for path in config['config_paths']:
            if not re.fullmatch(r'/[A-Za-z0-9_./-]+',path): raise ValueError('Unsupported config path')
            args+=['--config-path',path]
        override.parent.mkdir(parents=True,exist_ok=True)
        override.write_text('[Service]\nExecStart=\nExecStart='+' '.join(args)+'\n')
        execute(['systemctl','daemon-reload'])
        execute(['systemctl','start','matrix-synapse.service'],timeout=120)
        phase('HEALTH')
        deadline=time.monotonic()+HEALTH_TIMEOUT
        while time.monotonic()<deadline:
            try:
                with urllib.request.urlopen('http://127.0.0.1:8008/_matrix/client/versions',timeout=5) as response:
                    if response.status==200: break
            except OSError: time.sleep(2)
        else: raise TimeoutError('Synapse health check failed')
        config['python']=python
        atomic(CONFIG,config)
        state.update(status='SUCCESS',phase='DONE',finished_at=int(time.time()))
    except Exception as exc:
        # Never auto-downgrade code against a possibly migrated database.
        if stopped:
            try: execute(['systemctl','stop','matrix-synapse.service'],timeout=120)
            except Exception: pass
        state.update(status='RECOVERY_REQUIRED' if stopped else 'FAILED',error=type(exc).__name__,finished_at=int(time.time()))
    finally:
        atomic(STATE/'job.json',state)
        os.umask(previous_mask)
        fcntl.flock(lock,fcntl.LOCK_UN);lock.close()
    return True


class Server(socketserver.ThreadingMixIn,socketserver.UnixStreamServer):
    daemon_threads=True


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self,status,data):
        raw=json.dumps(data).encode()
        self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def authorized(self):
        _,uid,_=struct.unpack('3i',self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        return uid==0
    def do_GET(self):
        if not self.authorized(): return self.reply(403,dict(error='denied'))
        config=json.loads(CONFIG.read_text())
        return self.reply(200,dict(job=read_state(),current=installed_version(config['python']),allowed_versions=config.get('allowed_versions',[])))
    def do_POST(self):
        if not self.authorized() or self.path!='/upgrade': return self.reply(403,dict(error='denied'))
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=1024: raise ValueError()
            data=json.loads(self.rfile.read(size))
            config=json.loads(CONFIG.read_text())
            version=data['version']
            if not isinstance(version,str) or not approved(config,version): return self.reply(400,dict(error='version_not_approved'))
            # Parent reserves a persistent job before starting its thread.
            with REQUEST_LOCK:
                if read_state().get('status') in ('RUNNING','RECOVERY_REQUIRED'): return self.reply(409,dict(error='operation_pending_or_recovery_required'))
                atomic(STATE/'job.json',dict(status='RUNNING',phase='QUEUED',version=version))
                threading.Thread(target=upgrade,args=(config,version,str(data.get('actor','admin'))[:100]),daemon=False).start()
            self.reply(202,dict(status='QUEUED'))
        except (ValueError,TypeError,KeyError): self.reply(400,dict(error='invalid_request'))


if __name__=='__main__':
    if os.geteuid()!=0: raise SystemExit('Root required')
    STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
    SOCKET.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
    state=read_state()
    if state.get('status')=='RUNNING':
        state['status']='RECOVERY_REQUIRED';state['error']='Interrupted'
        atomic(STATE/'job.json',state)
    SOCKET.unlink(missing_ok=True)
    with Server(str(SOCKET),Handler) as server:
        SOCKET.chmod(0o600)
        server.serve_forever()
