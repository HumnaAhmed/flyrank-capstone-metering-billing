import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import MeteringRequest, Plan, Subscription, UsageEvent


class MeteringRepository:
    def __init__(self, db: Session):
        self.db = db

    def flush(self) -> None:
        self.db.flush()

    def resolve_api_key(self, key_hash: str) -> Any:
        return self.db.execute(
            text("""
                SELECT tenant_id, tenant_status, key_active
                FROM resolve_meterflow_api_key(CAST(:key_hash AS CHAR(64)))
            """),
            {"key_hash": key_hash},
        ).mappings().first()

    def reserve_request(
        self,
        tenant_id: uuid.UUID,
        idempotency_key: str,
        request_hash: str,
        now: datetime,
    ) -> uuid.UUID | None:
        statement = (
            insert(MeteringRequest)
            .values(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                status="processing",
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[MeteringRequest.tenant_id, MeteringRequest.idempotency_key]
            )
            .returning(MeteringRequest.id)
        )
        return self.db.execute(statement).scalar_one_or_none()

    def get_request(
        self,
        tenant_id: uuid.UUID,
        idempotency_key: str,
    ) -> MeteringRequest | None:
        statement = select(MeteringRequest).where(
            MeteringRequest.tenant_id == tenant_id,
            MeteringRequest.idempotency_key == idempotency_key,
        )
        return self.db.execute(statement).scalar_one_or_none()

    def lock_current_subscription(self, tenant_id: uuid.UUID) -> tuple[Subscription, Plan] | None:
        statement = (
            select(Subscription, Plan)
            .join(Plan, Plan.id == Subscription.plan_id)
            .where(Subscription.tenant_id == tenant_id, Subscription.ended_at.is_(None))
            .with_for_update(of=Subscription)
        )
        row = self.db.execute(statement).first()
        if row is None:
            # A billing webhook may have ended the locked row and inserted its
            # replacement while this statement waited. PostgreSQL then skips the
            # old row and cannot see the new one; a fresh statement can.
            row = self.db.execute(statement).first()
        return None if row is None else (row[0], row[1])

    def current_subscription(self, tenant_id: uuid.UUID) -> tuple[Subscription, Plan] | None:
        statement = (
            select(Subscription, Plan)
            .join(Plan, Plan.id == Subscription.plan_id)
            .where(Subscription.tenant_id == tenant_id, Subscription.ended_at.is_(None))
        )
        row = self.db.execute(statement).first()
        return None if row is None else (row[0], row[1])

    def usage_quantity(
        self,
        tenant_id: uuid.UUID,
        usage_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> int:
        statement = select(func.coalesce(func.sum(UsageEvent.quantity), 0)).where(
            UsageEvent.tenant_id == tenant_id,
            UsageEvent.usage_type == usage_type,
            UsageEvent.occurred_at >= period_start,
            UsageEvent.occurred_at < period_end,
        )
        return int(self.db.execute(statement).scalar_one())

    def ai_token_summary(
        self,
        tenant_id: uuid.UUID,
        period_start: datetime,
        period_end: datetime,
    ) -> dict:
        """Month totals: AI-token classes, and cost over all usage events.

        known_total and pricing_versions cover api_call and ai_token events.
        priced_events and unpriced_events count AI-token events only. A NULL
        cost adds nothing to known_total and is never treated as zero cost.
        """
        zero = func.coalesce
        statement = select(
            zero(func.sum(UsageEvent.input_tokens), 0),
            zero(func.sum(UsageEvent.cached_input_tokens), 0),
            zero(func.sum(UsageEvent.output_tokens), 0),
            zero(func.sum(UsageEvent.reasoning_tokens), 0),
            zero(func.sum(UsageEvent.cost_microusd), 0),
            func.count().filter(
                UsageEvent.usage_type == "ai_token", UsageEvent.cost_microusd.is_not(None)
            ),
            func.count().filter(
                UsageEvent.usage_type == "ai_token", UsageEvent.cost_microusd.is_(None)
            ),
            func.array_agg(func.distinct(UsageEvent.pricing_version)).filter(
                UsageEvent.pricing_version.is_not(None)
            ),
        ).where(
            UsageEvent.tenant_id == tenant_id,
            UsageEvent.occurred_at >= period_start,
            UsageEvent.occurred_at < period_end,
        )
        row = self.db.execute(statement).one()
        return {
            "input": int(row[0]),
            "cached_input": int(row[1]),
            "output": int(row[2]),
            "reasoning": int(row[3]),
            "known_total": int(row[4]),
            "priced_events": int(row[5]),
            "unpriced_events": int(row[6]),
            "pricing_versions": sorted(row[7] or []),
        }

    def add_usage_event(
        self,
        *,
        tenant_id: uuid.UUID,
        request_id: uuid.UUID,
        usage_type: str,
        quantity: int,
        token_breakdown: tuple[int | None, int | None, int | None, int | None],
        now: datetime,
        cost_microusd: int | None = None,
        pricing_version: str | None = None,
    ) -> None:
        self.db.add(
            UsageEvent(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                metering_request_id=request_id,
                usage_type=usage_type,
                quantity=quantity,
                input_tokens=token_breakdown[0],
                cached_input_tokens=token_breakdown[1],
                output_tokens=token_breakdown[2],
                reasoning_tokens=token_breakdown[3],
                # Priced by the caller, or NULL (unknown), never 0.
                cost_microusd=cost_microusd,
                pricing_version=pricing_version,
                occurred_at=now,
                created_at=now,
            )
        )

    def complete_request(
        self,
        *,
        tenant_id: uuid.UUID,
        request_id: uuid.UUID,
        response_status: int,
        response_body: dict,
        now: datetime,
    ) -> None:
        statement = (
            update(MeteringRequest)
            .where(
                MeteringRequest.id == request_id,
                MeteringRequest.tenant_id == tenant_id,
            )
            .values(
                status="completed",
                response_status=response_status,
                response_body=response_body,
                completed_at=now,
            )
        )
        self.db.execute(statement)

    def clear_tenant_context(self) -> None:
        self.db.execute(text("SELECT clear_meterflow_tenant_context()"))

    def active_plans(self) -> list[Plan]:
        statement = select(Plan).where(Plan.active.is_(True)).order_by(Plan.code)
        return list(self.db.execute(statement).scalars())
