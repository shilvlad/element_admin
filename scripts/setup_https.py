#!/usr/bin/env python3
"""One-time root setup of TLS for the panel's own nginx site only."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.parse

from install_metrics import update_env


def run(*args): return subprocess.check_output(args,text=True).strip()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--domain',required=True)
    parser.add_argument('--email',required=True)
    args=parser.parse_args()
    domain=args.domain.lower()
    if os.geteuid()!=0 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?',domain) or '..' in domain or '.' not in domain:
        raise SystemExit('Run as root with a DNS domain and email')
    try: ipaddress.ip_address(domain)
    except ValueError: pass
    else: raise SystemExit('Use a DNS domain, not an IP')
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',args.email): raise SystemExit('Invalid email')
    root=Path(__file__).resolve().parent.parent
    site=Path('/etc/nginx/sites-available/element-admin')
    enabled=Path('/etc/nginx/sites-enabled/element-admin')
    old=enabled.read_text() if enabled.exists() else None
    if old is not None:
        backup=Path('/etc/nginx/element-admin.before-https')
        if not backup.exists(): backup.write_text(old)
    webroot=Path('/var/lib/letsencrypt')
    webroot.mkdir(parents=True,exist_ok=True)
    site.write_text(f'''server {{
 listen 80;
 server_name {domain};
 location ^~ /.well-known/acme-challenge/ {{ root {webroot}; }}
 location / {{ proxy_pass http://127.0.0.1:8080; proxy_set_header Host $host; proxy_set_header X-Forwarded-For $remote_addr; }}
}}
''')
    if not enabled.is_symlink() or enabled.resolve()!=site.resolve():
        if enabled.exists(): enabled.unlink()
        enabled.symlink_to(site)
    try:
        run('nginx','-t');run('systemctl','reload','nginx')
        run('certbot','certonly','--webroot','-w',str(webroot),'-d',domain,'--email',args.email,'--agree-tos','--non-interactive','--keep-until-expiring')
        site.write_text(f'''server {{
 listen 80;
 server_name {domain};
 location ^~ /.well-known/acme-challenge/ {{ root {webroot}; }}
 location / {{ return 308 https://{domain}$request_uri; }}
}}
server {{
 listen 443 ssl;
 server_name {domain};
 ssl_certificate /etc/letsencrypt/live/{domain}/fullchain.pem;
 ssl_certificate_key /etc/letsencrypt/live/{domain}/privkey.pem;
 ssl_protocols TLSv1.2 TLSv1.3;
 client_max_body_size 65m;
 location / {{
  proxy_pass http://127.0.0.1:8080;
  proxy_set_header Host $host;
  proxy_set_header X-Real-IP $remote_addr;
  proxy_set_header X-Forwarded-For $remote_addr;
  proxy_set_header X-Forwarded-Proto https;
 }}
}}
''')
        run('nginx','-t');run('systemctl','reload','nginx')
    except Exception:
        if old is not None: site.write_text(old)
        else: enabled.unlink(missing_ok=True)
        run('nginx','-t');run('systemctl','reload','nginx')
        raise SystemExit('TLS setup failed; nginx site restored. Inspect certbot locally.') from None
    env=root/'.env'
    original=env.read_text()
    backup=root/'.env.before-https'
    if not backup.exists(): backup.write_text(original);backup.chmod(0o600)
    networks=json.loads(run('docker','inspect','--format','{{json .NetworkSettings.Networks}}','synapse-user-manager'))
    proxies=['127.0.0.1','::1']+[str(ipaddress.ip_address(v['Gateway'])) for v in networks.values() if v.get('Gateway')]
    env.write_text(update_env(original,dict(APP_BASE_URL='https://'+domain,TRUSTED_PROXIES=','.join(proxies))))
    subprocess.run(['docker','compose','up','-d','--wait'],cwd=root,check=True)
    # Renewal reload is installed only after successful issuance/configuration.
    hook=Path('/etc/letsencrypt/renewal-hooks/deploy/element-admin-nginx')
    hook.parent.mkdir(parents=True,exist_ok=True)
    hook.write_text('#!/bin/sh\nnginx -t && systemctl reload nginx\n')
    hook.chmod(0o755)
    print('HTTPS configured. Verify /request, login secure cookie, and notification URLs. Run certbot renew --dry-run.')


if __name__=='__main__': main()
