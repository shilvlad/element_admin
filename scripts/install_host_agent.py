#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import subprocess

from install_metrics import config_paths,setting,update_env,run


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--allow-version',action='append',default=[])
    args=parser.parse_args()
    from host_agent import VERSION
    if os.geteuid()!=0 or any(not VERSION.fullmatch(v) for v in args.allow_version): raise SystemExit('Root and stable numeric versions required')
    if setting('User') in ('','root'): raise SystemExit('Synapse must run as a dedicated service user')
    pid=int(setting('MainPID'))
    argv=Path(f'/proc/{pid}/cmdline').read_bytes().decode().strip('\0').split('\0')
    paths=config_paths(argv)
    python=argv[0]
    if not paths or not Path(python).name.startswith('python'): raise SystemExit('Unsupported Synapse installation')
    loader='''import json,sys,pathlib,yaml
config={}
for arg in sys.argv[1:]:
 p=pathlib.Path(arg)
 for file in sorted(p.glob('*.yaml')) if p.is_dir() else [p]: config.update(yaml.safe_load(file.read_text()) or {})
if config.get('database',{}).get('name')!='sqlite3' or config.get('worker_app'): raise SystemExit('SQLite single-process Synapse required')
print(json.dumps(dict(database=config['database']['args']['database'],signing_key=config['signing_key_path'])))
'''
    data=json.loads(subprocess.check_output([python,'-c',loader,*paths],text=True,stderr=subprocess.DEVNULL))
    cwd=Path(os.readlink(f'/proc/{pid}/cwd'))
    for key in ('database','signing_key'):
        value=Path(data[key])
        data[key]=str((value if value.is_absolute() else cwd/value).resolve(strict=True))
    data.update(python=python,config_paths=paths,allowed_versions=args.allow_version)
    config=Path('/etc/element-admin-host.json')
    if config.exists():
        prior=json.loads(config.read_text())
        data['allowed_versions']=list(dict.fromkeys(prior.get('allowed_versions',[])+args.allow_version))
    config.write_text(json.dumps(data,indent=2));config.chmod(0o600)
    root=Path(__file__).resolve().parent.parent
    run('install','-d','/usr/local/lib/element-admin')
    run('install','-m','644',str(root/'scripts/host_agent.py'),'/usr/local/lib/element-admin/host_agent.py')
    run('install','-m','644',str(root/'scripts/element-admin-host.service'),'/etc/systemd/system/element-admin-host.service')
    run('systemctl','daemon-reload');run('systemctl','enable','--now','element-admin-host.service')
    env=root/'.env'
    old=env.read_text()
    backup=root/'.env.before-host-agent'
    if not backup.exists(): backup.write_text(old);backup.chmod(0o600)
    env.write_text(update_env(old,dict(HOST_OPERATIONS_DIR='/run/element-admin-host')))
    subprocess.run(['docker','compose','up','-d','--wait'],cwd=root,check=True)
    print('Host service installed. No update was started. Review docs/operations.md before approving a version.')


if __name__=='__main__': main()
