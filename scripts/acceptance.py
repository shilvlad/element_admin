#!/usr/bin/env python3
"""Run against an explicitly isolated existing test server, never production."""
import html
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import quote,urlsplit

import httpx


def require(response,status):
    if response.status_code!=status: raise RuntimeError(f'Unexpected HTTP {response.status_code}; expected {status}')
    return response


def local_url(name):
    url=os.environ[name].rstrip('/')
    parsed=urlsplit(url)
    if parsed.scheme not in ('http','https') or parsed.hostname not in ('127.0.0.1','localhost','::1') or parsed.username:
        raise ValueError('Use loopback SSH tunnels for isolated acceptance endpoints')
    return url


def csrf(client,url):
    page=require(client.get(url),200)
    match=re.search(r'name="csrf_token" value="([^"]+)"',page.text)
    if not match: raise RuntimeError('CSRF token missing')
    return html.unescape(match[1])


def mail_text(mail,user,phrase):
    for _ in range(20):
        response=mail.get('/view/latest.txt',params={'query':f'to:{user}'})
        if response.status_code==200 and phrase in response.text: return response.text
        time.sleep(2)
    raise RuntimeError('Expected test email not received')


def main():
    if os.environ.get('TEST_ACK')!='ISOLATED TEST SERVER': raise SystemExit('Explicit TEST_ACK required')
    server=os.environ['TEST_SERVER_NAME']
    if not server.endswith(('.invalid','.test')): raise SystemExit('Use .test or .invalid server_name')
    username='acceptance_'+str(int(time.time()))+'_'+secrets.token_hex(3)
    uid=f'@{username}:{server}'
    password=secrets.token_urlsafe(24)
    new_password=secrets.token_urlsafe(24)
    email=username+'@example.com'
    report=dict(commit=os.environ.get('TEST_COMMIT','unknown'),user=uid,checks=[])
    def passed(name): report['checks'].append(dict(name=name,status='PASS'))
    panel=httpx.Client(base_url=local_url('TEST_PANEL_URL'),timeout=30,follow_redirects=False)
    matrix=httpx.Client(base_url=local_url('TEST_MATRIX_URL'),timeout=20,headers={'Authorization':'Bearer '+os.environ['TEST_MATRIX_ADMIN_TOKEN']})
    mail=httpx.Client(base_url=local_url('TEST_MAILPIT_URL'),timeout=10)
    rid=None
    validated=False
    try:
        who=require(matrix.get('/_matrix/client/v3/account/whoami'),200).json()['user_id']
        if not who.endswith(':'+server): raise ValueError('Test token/server_name mismatch')
        validated=True
        require(matrix.get('/_synapse/admin/v2/users/'+quote(uid,safe='')),404)
        public_csrf=csrf(panel,'/request')
        created=require(panel.post('/request',data=dict(username=username,requester=email,displayname='Acceptance',password=password,password_confirm=password,csrf_token=public_csrf)),200)
        rid=int(re.search(r'Заявка #(\d+)',created.text)[1])
        require(matrix.get('/_synapse/admin/v2/users/'+quote(uid,safe='')),404)
        passed('registration_does_not_create_account_before_approval')
        token=csrf(panel,'/login')
        require(panel.post('/login',data=dict(username=os.environ['TEST_PANEL_ADMIN'],password=os.environ['TEST_PANEL_PASSWORD'],csrf_token=token)),303)
        token=csrf(panel,'/requests')
        require(panel.post(f'/requests/{rid}/approve',data=dict(confirmed='true',csrf_token=token)),303)
        profile=require(matrix.get('/_synapse/admin/v2/users/'+quote(uid,safe='')),200).json()
        assert any(p.get('medium')=='email' and p.get('address')==email for p in profile.get('threepids',[]))
        def login(value):
            return matrix.post('/_matrix/client/v3/login',json=dict(type='m.login.password',identifier=dict(type='m.id.user',user=username),password=value))
        user_token=require(login(password),200).json()['access_token']
        global_room=os.environ['TEST_GLOBAL_ROOM_ID']
        user_headers={'Authorization':'Bearer '+user_token}
        sync=require(matrix.get('/_matrix/client/v3/sync',params={'timeout':0},headers=user_headers),200).json()
        assert global_room in sync.get('rooms',{}).get('invite',{})
        require(matrix.post('/_matrix/client/v3/rooms/'+quote(global_room,safe='')+'/join',json={},headers=user_headers),200)
        passed('approve_login_email_and_global_invitation')
        token=csrf(panel,'/requests')
        require(panel.post('/users/'+quote(uid,safe='')+'/password-link',data=dict(csrf_token=token)),200)
        message=mail_text(mail,email,'/password-link/open#')
        link_token=re.search(r'/password-link/open#([A-Za-z0-9_-]+)',message)[1]
        token=csrf(panel,'/password-link/open')
        form=dict(token=link_token,password=new_password,password_confirm=new_password,csrf_token=token)
        require(panel.post('/password-link/submit',data=form),200)
        # Submission clears the browser session, so get a fresh CSRF token.
        form['csrf_token']=csrf(panel,'/password-link/open')
        require(panel.post('/password-link/submit',data=form),410)
        require(login(password),403);require(login(new_password),200)
        passed('single_use_password_link_and_old_password_rejected')
    except Exception as exc:
        report['checks'].append(dict(name='acceptance',status='FAIL',error=type(exc).__name__))
    finally:
        # Never delete arbitrary users, only the synthetic account created above.
        if validated and uid.startswith('@acceptance_') and uid.endswith(':'+server):
            try:
                response=matrix.post('/_synapse/admin/v1/deactivate/'+quote(uid,safe=''),json={'erase':False})
                report['cleanup']='deactivated' if response.status_code==200 else 'needs_review'
            except Exception: report['cleanup']='needs_review'
        if validated and rid and any(c['status']=='FAIL' for c in report['checks']):
            try:
                token=csrf(panel,'/login')
                require(panel.post('/login',data=dict(username=os.environ['TEST_PANEL_ADMIN'],password=os.environ['TEST_PANEL_PASSWORD'],csrf_token=token)),303)
                token=csrf(panel,'/requests')
                require(panel.post(f'/requests/{rid}/reject',data=dict(reason='Acceptance cleanup',csrf_token=token)),303)
                report['request_cleanup']='rejected_if_pending'
            except Exception: report['request_cleanup']='needs_review'
        panel.close();matrix.close();mail.close()
        output=Path(os.environ.get('TEST_REPORT','acceptance-results.json'))
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2));output.chmod(0o600)
        print(json.dumps(dict(checks=report['checks'],cleanup=report.get('cleanup')),ensure_ascii=False))
    if any(c['status']=='FAIL' for c in report['checks']) or report.get('cleanup')=='needs_review': raise SystemExit(1)


if __name__=='__main__': main()
