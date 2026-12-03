from .maintenance import serialized
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import zipfile

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.engine import make_url

from .config import settings
from .db import engine
from .migrations import SCHEMA_VERSION

router = APIRouter()
MAX_UPLOAD = 64*1024*1024


def db_path():
    url=make_url(settings.database_url)
    if url.drivername != 'sqlite' or not url.database or url.database == ':memory:':
        raise HTTPException(400,'Резервное копирование поддерживает файловую SQLite панели')
    return Path(url.database).resolve()


def fingerprint():
    return hashlib.sha256(settings.password_encryption_key.encode()).hexdigest()


def snapshot(destination):
    with sqlite3.connect(db_path().as_uri()+'?mode=ro', uri=True) as src, sqlite3.connect(destination) as dst:
        src.backup(dst)


def archive():
    with tempfile.TemporaryDirectory() as directory:
        file=Path(directory)/'panel.sqlite3'
        snapshot(file)
        if file.stat().st_size>MAX_UPLOAD: raise HTTPException(413,'База панели больше 64 МиБ. Используйте резервное копирование на хосте.')
        content=file.read_bytes()
    manifest=dict(version=1,schema=SCHEMA_VERSION,key=fingerprint(),sha256=hashlib.sha256(content).hexdigest())
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('manifest.json',json.dumps(manifest))
        z.writestr('panel.sqlite3',content)
        z.writestr('settings.json',json.dumps(dict(app_base_url=settings.app_base_url,matrix_server_name=settings.matrix_server_name)))
    return output.getvalue()


@serialized
def restore(content):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            if set(z.namelist()) != {'manifest.json','panel.sqlite3','settings.json'} or len(z.infolist()) != 3:
                raise ValueError()
            if sum(i.file_size for i in z.infolist()) > MAX_UPLOAD: raise ValueError()
            manifest=json.loads(z.read('manifest.json'))
            raw=z.read('panel.sqlite3')
        if manifest != dict(version=1,schema=SCHEMA_VERSION,key=fingerprint(),sha256=hashlib.sha256(raw).hexdigest()):
            raise ValueError()
        with tempfile.TemporaryDirectory(dir=db_path().parent) as directory:
            source=Path(directory)/'restore.sqlite3'
            source.write_bytes(raw)
            with sqlite3.connect(source) as src:
                src.execute('PRAGMA trusted_schema=OFF')
                if src.execute('PRAGMA integrity_check').fetchone()[0] != 'ok': raise ValueError()
                if src.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0] != SCHEMA_VERSION: raise ValueError()
                # Reject unexpected/missing columns and SQL triggers/views before applying.
                live=engine.raw_connection()
                try:
                    expected={r[0] for r in live.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                    actual={r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                    if actual != expected: raise ValueError()
                    if src.execute("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger','view')").fetchone()[0]: raise ValueError()
                    for table in expected:
                        if src.execute('PRAGMA table_info("'+table+'")').fetchall() != live.execute('PRAGMA table_info("'+table+'")').fetchall(): raise ValueError()
                finally: live.close()
                backup_dir=db_path().parent/'backups'
                backup_dir.mkdir(mode=0o700,exist_ok=True)
                recovery=backup_dir/f'pre-restore-{time.time_ns()}.sqlite3'
                snapshot(recovery)
                recovery.chmod(0o600)
                deadline=time.monotonic()+15
                def progress(*args):
                    if time.monotonic()>deadline: raise TimeoutError()
                engine.dispose()
                with sqlite3.connect(db_path(), timeout=2) as dst:
                    src.backup(dst,pages=128,progress=progress,sleep=.05)
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile, sqlite3.Error, TimeoutError, OSError):
        raise HTTPException(400,'Копия несовместима или база занята. Восстановление не выполнено.') from None


@router.get('/backups')
def page(request: Request):
    from .main import templates
    return templates.TemplateResponse('backups.html',dict(request=request))


@router.post('/backups/download')
def download(request: Request):
    from .db import SessionLocal,audit
    content=archive()
    with SessionLocal() as db:
        audit(db,request.session['username'],'BACKUP_DOWNLOAD','panel')
        db.commit()
    return Response(content,media_type='application/zip',headers={'Content-Disposition':'attachment; filename="element-admin-backup.zip"','Cache-Control':'no-store'})


@router.post('/backups/restore')
async def upload(request: Request, backup: UploadFile = File(...), confirmed: bool=Form(False)):
    if not confirmed: raise HTTPException(400,'Подтвердите восстановление')
    content=await backup.read(MAX_UPLOAD+1)
    if len(content)>MAX_UPLOAD: raise HTTPException(413,'Копия слишком большая (максимум 64 МиБ)')
    import asyncio
    await asyncio.to_thread(restore,content)
    from .db import SessionLocal,audit
    with SessionLocal() as db:
        audit(db,request.session['username'],'BACKUP_RESTORE','panel')
        db.commit()
    import secrets
    from .db import PanelSetting,PasswordLink,Delivery
    from sqlalchemy import update
    with SessionLocal() as db:
        db.merge(PanelSetting(key='auth_generation',value=secrets.token_hex(16)))
        db.execute(update(PasswordLink).where(PasswordLink.state.in_(('PENDING','PROCESSING'))).values(state='REVOKED'))
        db.execute(update(Delivery).where(Delivery.status!='SENT').values(status='CANCELLED',payload_enc=None))
        db.commit()
    request.session.clear()
    from fastapi.responses import RedirectResponse
    return RedirectResponse('/login',303)
