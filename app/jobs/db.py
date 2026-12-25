"""Connection for the meterflow_worker role. Only the worker process uses this."""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

WORKER_ROLE = "meterflow_worker"


@lru_cache(maxsize=1)
def _session_factory(url: str) -> sessionmaker:
    engine = create_engine(url, pool_pre_ping=True)

    @event.listens_for(engine, "connect")
    def require_worker_role(dbapi_connection, _record):
        # Refuse a URL that would run jobs as the owner, app or billing role.
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            user = cursor.fetchone()[0]
        dbapi_connection.rollback()
        if user != WORKER_ROLE:
            raise RuntimeError(f"WORKER_DATABASE_URL must connect as {WORKER_ROLE}.")

    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


@contextmanager
def worker_db() -> Iterator[Session]:
    """One session, closed (and so rolled back if uncommitted) on exit."""
    if not settings.worker_database_url:
        raise RuntimeError("WORKER_DATABASE_URL must be set to run the worker.")
    db = _session_factory(settings.worker_database_url)()
    try:
        yield db
    finally:
        db.close()
