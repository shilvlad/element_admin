#!/usr/bin/env python3
"""Install the host collector using the running Synapse service configuration."""
import json
import os
from pathlib import Path
import pwd
import re
import subprocess


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def setting(name):
    return run('systemctl', 'show', 'matrix-synapse.service', '--property='+name, '--value')


def config_paths(argv):
    paths=[]
    for i, arg in enumerate(argv):
        if arg in ('-c', '--config-path') and i+1 < len(argv): paths.append(argv[i+1])
        elif arg.startswith('--config-path='): paths.append(arg.split('=',1)[1])
    return paths


def update_env(text, values):
    lines=text.splitlines()
    for key,value in values.items():
        lines=[line for line in lines if not re.match(r'^\s*(?:export\s+)?'+key+r'\s*=',line)]
        lines.append(key+'='+value)
    return '\n'.join(lines)+'\n'


def main():
    if os.geteuid()!=0: raise SystemExit('Run installer as root (sudo -n).')
    root=Path(__file__).resolve().parent.parent
    user=setting('User')
    if not user or user=='root': raise SystemExit('Synapse service must have a dedicated User.')
    account=pwd.getpwnam(user)
    pid=int(setting('MainPID'))
    argv=Path(f'/proc/{pid}/cmdline').read_bytes().decode().strip('\0').split('\0')
    paths=config_paths(argv)
    if not paths: raise SystemExit('Cannot determine Synapse --config-path; installation stopped.')
    # Use Synapse's interpreter and PyYAML. Output only the non-secret SQLite path.
    candidates=[argv[0], '/opt/venvs/matrix-synapse/bin/python', '/opt/synapse/bin/python', '/usr/bin/python3']
    interpreters=[p for p in candidates if Path(p).name.startswith('python') and Path(p).exists()]
    loader='''import json,sys,pathlib,yaml
config={}
for arg in sys.argv[1:]:
 p=pathlib.Path(arg)
 files=sorted(p.glob('*.yaml')) if p.is_dir() else [p]
 for file in files:
  data=yaml.safe_load(file.read_text()) or {}
  config.update(data)
db=config.get('database',{})
if db.get('name')!='sqlite3': raise SystemExit('Collector requires SQLite')
print(json.dumps(db.get('args',{}).get('database')))
'''
    database=None
    for python in interpreters:
        result=subprocess.run([python,'-c',loader,*paths],text=True,capture_output=True)
        if result.returncode==0:
            database=json.loads(result.stdout)
            break
    if not database or database==':memory:': raise SystemExit('Cannot read Synapse SQLite configuration; nothing installed.')
    database=Path(database)
    if not database.is_absolute(): database=Path(os.readlink(f'/proc/{pid}/cwd'))/database
    database=database.resolve(strict=True)
    if any(c in str(database) for c in '\n\r"\\'): raise SystemExit('Unsupported SQLite filename')
    state=Path('/var/lib/element-admin-metrics')
    public=state/'public'
    for directory in (state,public):
        directory.mkdir(mode=0o755,parents=True,exist_ok=True)
        os.chown(directory,account.pw_uid,account.pw_gid)
    run('install','-d','/usr/local/lib/element-admin')
    run('install','-m','644',str(root/'scripts/collect_metrics.py'),'/usr/local/lib/element-admin/collect_metrics.py')
    unit=(root/'scripts/element-admin-metrics.service').read_text().replace('User=matrix-synapse','User='+user)
    Path('/etc/systemd/system/element-admin-metrics.service').write_text(unit)
    run('install','-m','644',str(root/'scripts/element-admin-metrics.timer'),'/etc/systemd/system/element-admin-metrics.timer')
    env=Path('/etc/element-admin-metrics.env')
    # Preserve configured mountpoints; update paths to the actual running Synapse.
    content=env.read_text() if env.exists() else 'METRICS_MOUNTS=/\n'
    env.write_text(update_env(content,dict(SYNAPSE_SQLITE_PATH='"'+str(database)+'"',METRICS_STATE_DIR=str(state),METRICS_EXPORT_DIR=str(public))))
    env.chmod(0o600)
    run('systemctl','daemon-reload')
    run('systemctl','stop','element-admin-metrics.timer')
    run('systemctl','start','element-admin-metrics.service')
    data=json.loads((public/'dashboard.json').read_text())
    if data['messages']['error']: raise SystemExit('Collector cannot read SQLite; inspect service permissions. Timer not enabled.')
    panel_env=root/'.env'
    original=panel_env.read_text()
    updated=update_env(original,dict(HOST_METRICS_DIR=str(public),HOST_METRICS_FILE='/app/host-metrics/dashboard.json'))
    if original!=updated:
        backup=root/'.env.before-metrics'
        if not backup.exists():
            backup.write_text(original)
            backup.chmod(0o600)
        # Preserve .env owner and mode by writing the existing file.
        panel_env.write_text(updated)
    run('systemctl','enable','--now','element-admin-metrics.timer')
    print('Host collector installed; SQLite read succeeded; timer enabled.')


if __name__=='__main__':
    main()
