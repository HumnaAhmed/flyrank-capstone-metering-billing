import hashlib
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.config import PRICING_VERSION
from app.pricing import calculate_api_call_cost_microusd, calculate_cost_microusd
from app.repositories import MeteringRepository


USABLE_STATUSES = {"active", "trialing"}
OPERATION = "generate"
SIMULATED_INPUT_TOKENS = 12
SIMULATED_OUTPUT_TOKENS = 18


class DomainResult(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def month_window(now: datetime) -> tuple[datetime, datetime]:
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    if now.month == 12:
        end = datetime(now.year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(now.year, now.month + 1, 1, tzinfo=timezone.utc)
    return start, end


def error_result(status_code: int, code: str, message: str, details: dict | None = None) -> dict:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details,
        }
    }


class AuthenticationService:
    def __init__(self, repository: MeteringRepository):
        self.repository = repository

    def authenticate(self, authorization: str | None) -> uuid.UUID:
        if not authorization or not authorization.startswith("Bearer "):
            raise DomainResult(401, "unauthorized", "A valid bearer API key is required.")
        raw_key = authorization[7:].strip()
        if not raw_key:
            raise DomainResult(401, "unauthorized", "A valid bearer API key is required.")
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        resolved = self.repository.resolve_api_key(key_hash)
        if resolved is None:
            raise DomainResult(401, "unauthorized", "A valid bearer API key is required.")
        if resolved["tenant_status"] == "suspended":
            raise DomainResult(403, "tenant_suspended", "The tenant account is suspended.")
        if not resolved["key_active"]:
            raise DomainResult(401, "unauthorized", "A valid bearer API key is required.")
        return uuid.UUID(str(resolved["tenant_id"]))


class MeteringService:
    def __init__(self, db: Session):
        self.db = db
        self.repository = MeteringRepository(db)

    def generate(
        self,
        tenant_id: uuid.UUID,
        prompt: str,
        idempotency_key: str,
        correlation_id: str | None = None,
    ) -> tuple[int, dict]:
        request_hash = self._request_hash(prompt)
        now = utc_now()
        request_id = self.repository.reserve_request(
            tenant_id,
            idempotency_key,
            request_hash,
            now,
        )

        if request_id is None:
            existing = self.repository.get_request(tenant_id, idempotency_key)
            if existing is None:
                raise RuntimeError("The idempotency reservation conflicted but could not be read.")
            if existing.request_hash != request_hash:
                raise DomainResult(
                    409,
                    "idempotency_conflict",
                    "The idempotency key was already used with different request content.",
                )
            if existing.response_status is None:
                raise DomainResult(409, "idempotency_pending", "The original request is still processing.")
            return int(existing.response_status), dict(existing.response_body)

        subscription = self.repository.lock_current_subscription(tenant_id)
        period_start, period_end = month_window(now)

        if (
            subscription is None
            or subscription[0].status not in USABLE_STATUSES
            or not subscription[0].price_supported
        ):
            status = 402
            body = error_result(
                status,
                "payment_required",
                "A usable subscription or payment is required.",
            )
        else:
            plan = subscription[1]
            api_used = self.repository.usage_quantity(
                tenant_id, "api_call", period_start, period_end
            )
            token_used = self.repository.usage_quantity(
                tenant_id, "ai_token", period_start, period_end
            )

            if api_used + 1 > plan.monthly_api_call_limit:
                status = 429
                body = error_result(
                    status,
                    "quota_exceeded",
                    "The monthly API-call quota would be exceeded.",
                    {
                        "usage_type": "api_call",
                        "used": api_used,
                        "requested": 1,
                        "limit": plan.monthly_api_call_limit,
                        "period_start": self._format_utc(period_start),
                    },
                )
            elif token_used + 30 > plan.monthly_ai_token_limit:
                status = 429
                body = error_result(
                    status,
                    "quota_exceeded",
                    "The monthly AI-token quota would be exceeded.",
                    {
                        "usage_type": "ai_token",
                        "used": token_used,
                        "requested": 30,
                        "limit": plan.monthly_ai_token_limit,
                        "period_start": self._format_utc(period_start),
                    },
                )
            else:
                status = 200
                self.repository.add_usage_event(
                    tenant_id=tenant_id,
                    request_id=request_id,
                    usage_type="api_call",
                    quantity=1,
                    token_breakdown=(None, None, None, None),
                    now=now,
                    cost_microusd=calculate_api_call_cost_microusd(1),
                    pricing_version=PRICING_VERSION,
                )
                # Priced in this transaction, so the cost commits (or rolls back)
                # together with the events and the saved idempotent response.
                cost_microusd = calculate_cost_microusd(
                    SIMULATED_INPUT_TOKENS, 0, SIMULATED_OUTPUT_TOKENS, 0
                )
                self.repository.add_usage_event(
                    tenant_id=tenant_id,
                    request_id=request_id,
                    usage_type="ai_token",
                    quantity=30,
                    token_breakdown=(SIMULATED_INPUT_TOKENS, 0, SIMULATED_OUTPUT_TOKENS, 0),
                    now=now,
                    cost_microusd=cost_microusd,
                    pricing_version=PRICING_VERSION,
                )
                self.repository.flush()
                body = {
                    "metering_request_id": str(request_id),
                    "result": {"text": "Simulated response."},
                    "usage": {
                        "api_calls": 1,
                        "ai_tokens": {
                            "input": SIMULATED_INPUT_TOKENS,
                            "cached_input": 0,
                            "output": SIMULATED_OUTPUT_TOKENS,
                            "reasoning": 0,
                            "total": 30,
                        },
                        # The whole request: the API call and its tokens.
                        "cost_microusd": calculate_api_call_cost_microusd(1) + cost_microusd,
                    },
                }

        response_body = dict(body)
        if status != 200:
            response_body["request_id"] = correlation_id or str(uuid.uuid4())
        self.repository.complete_request(
            tenant_id=tenant_id,
            request_id=request_id,
            response_status=status,
            response_body=response_body,
            now=now,
        )
        self.repository.clear_tenant_context()
        self.db.commit()
        return status, response_body

    @staticmethod
    def _request_hash(prompt: str) -> str:
        payload = {
            "operation": OPERATION,
            "body": {"prompt": prompt},
            "usage": {"api_call": 1, "ai_token": 30},
        }
        normalized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _format_utc(value: datetime) -> str:
        return value.isoformat().replace("+00:00", "Z")


class UsageService:
    def __init__(self, db: Session):
        self.db = db
        self.repository = MeteringRepository(db)

    def current_usage(self, tenant_id: uuid.UUID) -> dict:
        period_start, period_end = month_window(utc_now())
        subscription = self.repository.current_subscription(tenant_id)
        if subscription is None:
            raise DomainResult(
                402,
                "payment_required",
                "A current subscription is required to report usage.",
            )
        current, plan = subscription
        if not current.price_supported:
            raise DomainResult(
                402,
                "payment_required",
                "The subscription's price does not grant access to this plan.",
            )
        api_used = self.repository.usage_quantity(
            tenant_id, "api_call", period_start, period_end
        )
        token_used = self.repository.usage_quantity(
            tenant_id, "ai_token", period_start, period_end
        )
        summary = self.repository.ai_token_summary(tenant_id, period_start, period_end)
        self.repository.clear_tenant_context()
        self.db.commit()
        return {
            "period": {
                "start": MeteringService._format_utc(period_start),
                "end": MeteringService._format_utc(period_end),
            },
            "subscription": {"plan": plan.code, "status": current.status},
            "usage": {
                "api_calls": {
                    "used": api_used,
                    "limit": plan.monthly_api_call_limit,
                    "remaining": max(plan.monthly_api_call_limit - api_used, 0),
                },
                "ai_tokens": {
                    "used": token_used,
                    "limit": plan.monthly_ai_token_limit,
                    "remaining": max(plan.monthly_ai_token_limit - token_used, 0),
                    "breakdown": {
                        "input": summary["input"],
                        "cached_input": summary["cached_input"],
                        "output": summary["output"],
                        "reasoning": summary["reasoning"],
                    },
                },
            },
            "cost": {
                "unit": "micro_usd",
                # Unknown (null) while any event this month is unpriced.
                "total": None if summary["unpriced_events"] else summary["known_total"],
                "known_total": summary["known_total"],
                "priced_events": summary["priced_events"],
                "unpriced_events": summary["unpriced_events"],
                "pricing_versions": summary["pricing_versions"],
            },
        }


class SubscriptionService:
    """Tenant-side subscription reads for billing, as meterflow_app."""

    def __init__(self, db: Session):
        self.db = db
        self.repository = MeteringRepository(db)

    def require_upgradeable(self, tenant_id: uuid.UUID) -> None:
        subscription = self.repository.current_subscription(tenant_id)
        if subscription is None or subscription[0].status not in USABLE_STATUSES:
            raise DomainResult(402, "payment_required", "A usable subscription or payment is required.")
        if subscription[1].code != "free":
            raise DomainResult(409, "already_subscribed", "The tenant already has a paid plan.")
        self.repository.clear_tenant_context()
        self.db.commit()


class PlanService:
    def __init__(self, db: Session):
        self.repository = MeteringRepository(db)

    def active_plans(self) -> dict:
        return {
            "plans": [
                {
                    "code": plan.code,
                    "name": plan.name,
                    "monthly_limits": {
                        "api_calls": plan.monthly_api_call_limit,
                        "ai_tokens": plan.monthly_ai_token_limit,
                    },
                }
                for plan in self.repository.active_plans()
            ]
        }
