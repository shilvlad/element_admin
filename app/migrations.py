"""Ordered schema upgrades, serialized with the same DB transaction."""
from sqlalchemy import text

SCHEMA_VERSION = 2


def migrate(engine, metadata):
    with engine.begin() as conn:
        if engine.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        conn.execute(text('CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at VARCHAR(40) NOT NULL)'))
        current = conn.scalar(text('SELECT MAX(version) FROM schema_migrations')) or 0
        if current > SCHEMA_VERSION:
            raise RuntimeError('Database schema is newer than this application')
        # v1 adopts existing installations; create_all preserves their rows.
        if current < 1:
            metadata.create_all(conn)
            conn.execute(text("INSERT INTO schema_migrations VALUES (1, CURRENT_TIMESTAMP)"))
        if current < 2:
            metadata.create_all(conn)
            conn.execute(text('CREATE INDEX IF NOT EXISTS audit_target_ts ON audit_log (target, ts)'))
            conn.execute(text("INSERT INTO schema_migrations VALUES (2, CURRENT_TIMESTAMP)"))
