"""
Shared SQLAlchemy engine cache.

Creating an engine per request means a brand new TCP + TLS + auth handshake to
the (remote) database every time, which is the main source of latency. Here we
keep one pooled engine per connection URI and reuse it.
"""
import threading
from collections import OrderedDict

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

MAX_ENGINES = 20  # cap so arbitrary user-supplied URIs can't grow memory forever

_engines: "OrderedDict[str, Engine]" = OrderedDict()
_lock = threading.Lock()


def get_db_uri(path_or_uri: str) -> str:
    if "://" not in path_or_uri:
        return f"sqlite:///{path_or_uri}"
    return path_or_uri


def _build_engine(uri: str) -> Engine:
    kwargs = {"pool_pre_ping": True}
    if uri.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in uri or uri.rstrip("/").endswith("sqlite://"):
            from sqlalchemy.pool import StaticPool
            kwargs["poolclass"] = StaticPool  # one shared in-memory DB across threads
    else:
        kwargs.update(
            pool_size=5,
            max_overflow=5,
            pool_recycle=240,   # drop connections before the server/pooler does
            pool_timeout=20,
        )
        if uri.startswith("postgres"):
            kwargs["connect_args"] = {
                "connect_timeout": 10,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
            }
        elif uri.startswith("mysql"):
            kwargs["connect_args"] = {"connect_timeout": 10}
    return create_engine(uri, **kwargs)


def get_engine(path_or_uri: str) -> Engine:
    uri = get_db_uri(path_or_uri)
    with _lock:
        eng = _engines.get(uri)
        if eng is not None:
            _engines.move_to_end(uri)
            return eng
        eng = _build_engine(uri)
        _engines[uri] = eng
        while len(_engines) > MAX_ENGINES:
            _, old = _engines.popitem(last=False)
            old.dispose()
        return eng
