#!/usr/bin/env python3
"""Bounded, read-only Synapse collector. No message bodies or access tokens."""
import collections
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

DAY = 86400


def collect(db_path, state_dir, export_dir, mounts, now=None):
    now = int(time.time() if now is None else now)
    state_dir, export_dir = Path(state_dir), Path(export_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(state_dir / 'state.sqlite3') as cache:
        cache.executescript('''CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS samples(ts INTEGER PRIMARY KEY,data TEXT);
        CREATE TABLE IF NOT EXISTS messages(stream INTEGER PRIMARY KEY,sender TEXT,ts INTEGER);
        CREATE INDEX IF NOT EXISTS message_time ON messages(ts);''')
        previous = dict(cache.execute('SELECT key,value FROM meta'))
        cpu = [int(x) for x in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
        total, idle = sum(cpu), cpu[3] + cpu[4]
        delta = total - int(previous.get('cpu_total', total))
        usage = round(100 * max(0, min(delta, delta - idle + int(previous.get('cpu_idle', idle)))) / delta, 1) if delta > 0 else None
        mem = {line.split(':')[0]: int(line.split()[1]) * 1024 for line in Path('/proc/meminfo').read_text().splitlines() if len(line.split()) >= 2}
        disks = []
        for mount in mounts:
            disk = shutil.disk_usage(mount)
            disks.append(dict(name=mount, total=disk.total, used=disk.used))
        sample = dict(ts=now, cpu=usage, memory_total=mem['MemTotal'], memory_used=mem['MemTotal']-mem['MemAvailable'], disks=disks)
        cache.execute('INSERT OR REPLACE INTO samples VALUES (?,?)', (now, json.dumps(sample)))
        cache.execute('DELETE FROM samples WHERE ts < ?', (now-DAY,))
        meta = dict(cpu_total=str(total), cpu_idle=str(idle))
        source = None
        error, catching_up = None, True
        try:
            path = Path(db_path).resolve(strict=True)
            identity = f'{path}:{path.stat().st_dev}:{path.stat().st_ino}'
            source = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)
            source.execute('PRAGMA query_only=ON')
            deadline = time.monotonic() + 2
            source.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            maximum = source.execute('SELECT MAX(stream_ordering) FROM events').fetchone()[0]
            cursor = int(previous.get('cursor', '-9223372036854775808'))
            if previous.get('identity') != identity or (maximum is not None and maximum < cursor):
                cache.execute('DELETE FROM messages')
                cursor = -9223372036854775808
            rows = source.execute('''SELECT stream_ordering,sender,origin_server_ts,type,outlier,rejection_reason FROM events
                WHERE stream_ordering > ? ORDER BY stream_ordering LIMIT 5000''', (cursor,)).fetchall()
            local_users = {r[0] for r in source.execute('SELECT name FROM users')}
            for stream, sender, timestamp, kind, outlier, rejection in rows:
                if not outlier and rejection is None and timestamp is not None and now-30*DAY <= timestamp/1000 <= now and sender in local_users and kind in ('m.room.message','m.room.encrypted'):
                    cache.execute('INSERT OR IGNORE INTO messages VALUES (?,?,?)', (stream, sender, timestamp//1000))
            if rows:
                cursor = rows[-1][0]
            catching_up = maximum is not None and cursor < maximum
            meta.update(identity=identity, cursor=str(cursor), source_ok=str(now))
        except (OSError, sqlite3.Error):
            error = 'Не удалось прочитать SQLite Synapse. Проверьте путь и права сборщика.'
        finally:
            if source is not None:
                source.close()
        cache.execute('DELETE FROM messages WHERE ts < ?', (now-30*DAY,))
        for key, value in meta.items():
            cache.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, value))
        users = {}
        for days in (1, 7, 30):
            users[str(days)] = [dict(user=u, count=n) for u,n in cache.execute('SELECT sender,COUNT(*) FROM messages WHERE ts >= ? GROUP BY sender ORDER BY COUNT(*) DESC,sender', (now-days*DAY,))]
        trend = collections.Counter(dict(cache.execute('SELECT CAST(ts/86400 AS INTEGER),COUNT(*) FROM messages GROUP BY CAST(ts/86400 AS INTEGER)')))
        data = dict(version=1, collected_at=now, sample=sample,
                    history=[json.loads(r[0]) for r in cache.execute('SELECT data FROM samples ORDER BY ts')],
                    database_bytes=sum(Path(str(db_path)+suffix).stat().st_size for suffix in ('','-wal') if Path(str(db_path)+suffix).exists()),
                    messages=dict(error=error, catching_up=catching_up, last_success=int(meta.get('source_ok', previous.get('source_ok', '0'))), users=users,
                                  trend=[dict(day=day*DAY,count=trend[day]) for day in range(now//DAY-29,now//DAY+1)]))
    # Readers see either the old complete export or the new one.
    fd, temporary = tempfile.mkstemp(dir=export_dir, prefix='.dashboard-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.chmod(temporary, 0o644)
        os.replace(temporary, export_dir/'dashboard.json')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return data


if __name__ == '__main__':
    collect(os.environ['SYNAPSE_SQLITE_PATH'], os.environ['METRICS_STATE_DIR'],
            os.environ['METRICS_EXPORT_DIR'], os.environ.get('METRICS_MOUNTS', '/').split(','))
