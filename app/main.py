import logging
import uuid

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db import get_db
from app.repositories import MeteringRepository
from app.schemas import GenerateRequest
from app.services import (
    AuthenticationService,
    DomainResult,
    MeteringService,
    PlanService,
    UsageService,
    error_result,
)

logger = logging.getLogger("meterflow.api")

app = FastAPI(title="MeterFlow", version="0.2.0")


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


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    request_id = _get_request_id(request)
    body = error_result(422, "validation_error", "The request body or headers are invalid.", {"errors": exc.errors()})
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
