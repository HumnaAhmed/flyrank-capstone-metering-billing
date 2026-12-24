import logging
import uuid

from fastapi import Depends, FastAPI, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.billing.mock_provider import MockBillingProvider
from app.billing.provider import BillingProvider
from app.billing.service import CheckoutService, WebhookService
from app.billing.stripe_provider import StripeBillingProvider
from app.billing.webhooks import InvalidSignature, MalformedEvent, verify_and_parse
from app.config import settings
from app.db import get_db
from app.repositories import MeteringRepository
from app.schemas import CheckoutRequest, GenerateRequest
from app.services import (
    AuthenticationService,
    DomainResult,
    MeteringService,
    PlanService,
    SubscriptionService,
    UsageService,
    error_result,
)

logger = logging.getLogger("meterflow.api")

MAX_WEBHOOK_BYTES = 256 * 1024

app = FastAPI(title="MeterFlow", version="0.3.0")


def _get_request_id(request: Request) -> str:
    request_id = getattr(request.state, "request_id", None)
    if not request_id:
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
    return request_id


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    request_id = _get_request_id(request)
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(DomainResult)
async def domain_result_handler(request: Request, exc: DomainResult) -> JSONResponse:
    request_id = _get_request_id(request)
    body = error_result(exc.status_code, exc.code, exc.message, exc.details)
    body["request_id"] = request_id
    return JSONResponse(status_code=exc.status_code, content=body, headers={"X-Request-ID": request_id})


def _safe_validation_errors(exc: RequestValidationError) -> list[dict]:
    """Where and why validation failed, without anything JSON cannot carry.

    Raw Pydantic errors hold the client's input: bytes (non-JSON content type),
    NaN/Infinity or lone surrogates, which crash response serialisation. Input
    and context are therefore never returned. Field names in `loc` are also
    client-controlled, so unencodable characters in them are escaped.
    """

    def part(value):
        if isinstance(value, int):
            return value
        return str(value).encode("utf-8", "backslashreplace").decode("utf-8")

    return [
        {"type": error["type"], "loc": [part(item) for item in error["loc"]], "msg": error["msg"]}
        for error in exc.errors()
    ]


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    request_id = _get_request_id(request)
    details = {"errors": _safe_validation_errors(exc)}
    body = error_result(422, "validation_error", "The request body or headers are invalid.", details)
    body["request_id"] = request_id
    return JSONResponse(status_code=422, content=body, headers={"X-Request-ID": request_id})


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    request_id = _get_request_id(request)
    body = error_result(exc.status_code, "http_error", str(exc.detail))
    body["request_id"] = request_id
    return JSONResponse(status_code=exc.status_code, content=body, headers={"X-Request-ID": request_id})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = _get_request_id(request)
    logger.exception("Unhandled server error (request_id=%s)", request_id, exc_info=exc)
    body = error_result(500, "internal_error", "An unexpected server error occurred.")
    body["request_id"] = request_id
    return JSONResponse(status_code=500, content=body, headers={"X-Request-ID": request_id})


def authenticate(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> tuple[Session, uuid.UUID]:
    tenant_id = AuthenticationService(MeteringRepository(db)).authenticate(authorization)
    return db, tenant_id


@app.post("/generate")
async def post_generate(
    request: Request,
    payload: GenerateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    auth: tuple[Session, uuid.UUID] = Depends(authenticate),
):
    db, tenant_id = auth
    if idempotency_key is None or not 1 <= len(idempotency_key) <= 255:
        raise DomainResult(400, "invalid_idempotency_key", "Idempotency-Key must contain 1 to 255 characters.")
    correlation_id = _get_request_id(request)
    status, body = MeteringService(db).generate(
        tenant_id, payload.prompt, idempotency_key, correlation_id=correlation_id
    )
    if status != 200 and "error" in body:
        body = {**body, "request_id": correlation_id}
    return JSONResponse(status_code=status, content=body, headers={"X-Request-ID": correlation_id})


@app.get("/usage")
async def get_usage(auth: tuple[Session, uuid.UUID] = Depends(authenticate)):
    db, tenant_id = auth
    return UsageService(db).current_usage(tenant_id)


@app.get("/plans")
async def get_plans(db: Session = Depends(get_db)):
    return PlanService(db).active_plans()


def get_billing_provider() -> BillingProvider | None:
    """The configured provider, or None when billing is not set up."""
    if settings.stripe_provider == "mock":
        return MockBillingProvider()
    key = settings.stripe_secret_key
    if settings.stripe_provider == "stripe" and key:
        try:
            return StripeBillingProvider(key.get_secret_value())
        except ValueError:
            logger.error("STRIPE_SECRET_KEY is not a test-mode key; billing is disabled.")
    return None


def _billing_unavailable() -> DomainResult:
    return DomainResult(503, "billing_unavailable", "Billing is not configured.")


@app.post("/billing/checkout")
def post_checkout(
    payload: CheckoutRequest,
    auth: tuple[Session, uuid.UUID] = Depends(authenticate),
    provider: BillingProvider | None = Depends(get_billing_provider),
):
    db, tenant_id = auth
    if payload.plan_code != "pro":
        raise DomainResult(400, "unsupported_plan", "Only the pro plan can be purchased.")
    # Eligibility is read as meterflow_app, under the tenant's RLS context.
    SubscriptionService(db).require_upgradeable(tenant_id)
    price_id = settings.stripe_pro_price_id
    success_url, cancel_url = settings.stripe_success_url, settings.stripe_cancel_url
    if provider is None or not (price_id and success_url and cancel_url):
        raise _billing_unavailable()
    session = CheckoutService(provider).create(tenant_id, price_id, success_url, cancel_url)
    return {
        "checkout_session_id": session.id,
        "checkout_url": session.url,
        "expires_at": session.expires_at.isoformat().replace("+00:00", "Z"),
    }


async def _read_webhook_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_WEBHOOK_BYTES:
            raise DomainResult(413, "payload_too_large", "The webhook body is too large.")
    return bytes(body)


def _process_webhook(body: bytes, signature: str | None, provider: BillingProvider | None) -> bool:
    secret, price_id = settings.stripe_webhook_secret, settings.stripe_pro_price_id
    if not (secret and secret.get_secret_value().strip() and price_id):
        raise _billing_unavailable()
    # Verify before opening any database connection.
    try:
        event = verify_and_parse(body, signature, secret.get_secret_value())
    except InvalidSignature:
        raise DomainResult(400, "invalid_signature", "The webhook signature is invalid.")
    except MalformedEvent:
        raise DomainResult(400, "malformed_event", "The webhook event is not acceptable.")
    return WebhookService(provider, price_id).handle(event)


@app.post("/webhooks/stripe")
async def post_stripe_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
    provider: BillingProvider | None = Depends(get_billing_provider),
):
    body = await _read_webhook_body(request)
    duplicate = await run_in_threadpool(_process_webhook, body, stripe_signature, provider)
    return JSONResponse(
        status_code=200 if duplicate else 202,
        content={"received": True, "duplicate": duplicate},
    )
