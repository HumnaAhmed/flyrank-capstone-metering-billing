"""Connection for the meterflow_worker role. Only the worker process uses this."""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.jobs.config import worker_settings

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
            if user != WORKER_ROLE:
                raise RuntimeError(f"WORKER_DATABASE_URL must connect as {WORKER_ROLE}.")
            # A frozen worker sits idle inside its transaction, holding the job's
            # row lock. The server ends that session after one lease, so another
            # worker can take over. Time spent running a statement does not count.
            cursor.execute(
                "SELECT set_config('idle_in_transaction_session_timeout', %s, false)",
                (f"{int(worker_settings.worker_lease_seconds * 1000)}ms",),
            )
        dbapi_connection.commit()  # a rollback would undo the setting

    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


@contextmanager
def worker_db() -> Iterator[Session]:
    """One session, closed (and so rolled back if uncommitted) on exit."""
    if not worker_settings.worker_database_url:
        raise RuntimeError("WORKER_DATABASE_URL must be set to run the worker.")
    db = _session_factory(worker_settings.worker_database_url)()
    try:
        yield db
    finally:
        db.close()
