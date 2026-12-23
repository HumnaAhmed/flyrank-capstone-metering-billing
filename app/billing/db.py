"""Connection for the meterflow_billing role. Only app.billing.service imports this."""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.services import DomainResult

BILLING_ROLE = "meterflow_billing"


@lru_cache(maxsize=1)
def _session_factory(url: str) -> sessionmaker:
    engine = create_engine(url, pool_pre_ping=True)

    @event.listens_for(engine, "connect")
    def require_billing_role(dbapi_connection, _record):
        # Refuse a misconfigured URL that would run billing as the owner or app role.
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            user = cursor.fetchone()[0]
        dbapi_connection.rollback()
        if user != BILLING_ROLE:
            raise RuntimeError(f"BILLING_DATABASE_URL must connect as {BILLING_ROLE}.")

    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


@contextmanager
def billing_db() -> Iterator[Session]:
    """One session, closed (and so rolled back if uncommitted) on exit."""
    if not settings.billing_database_url:
        raise DomainResult(503, "billing_unavailable", "Billing is not configured.")
    db = _session_factory(settings.billing_database_url)()
    try:
        yield db
    finally:
        db.close()
