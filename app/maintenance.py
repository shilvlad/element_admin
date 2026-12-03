"""Serialize host-independent restore and delivery operations in the single worker."""
from functools import wraps
from threading import RLock

lock=RLock()


def serialized(call):
    @wraps(call)
    def wrapped(*args,**kwargs):
        with lock: return call(*args,**kwargs)
    return wrapped
