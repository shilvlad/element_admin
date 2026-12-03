"""Serialize host-independent restore and delivery operations in the single worker."""
from functools import wraps
from threading import RLock
from fastapi import HTTPException

lock=RLock()


def serialized(call):
    @wraps(call)
    def wrapped(*args,**kwargs):
        if not lock.acquire(timeout=15):
            raise HTTPException(409,'Дождитесь завершения доставки уведомлений или восстановления БД')
        try: return call(*args,**kwargs)
        finally: lock.release()
    return wrapped
