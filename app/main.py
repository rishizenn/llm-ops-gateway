import hashlib
import json
import secrets
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .config import DEMO_KEY, Settings, load_settings
from .providers import ProviderError, complete, estimate
from .runtime import Runtime
from .schemas import Attempt, Completion, CompletionError, CompletionRequest, KeyRequest
from .storage import APIKey, Base, RequestLog, database, key_details, ping, report, utc_now, write_log


ASSETS = Path(__file__).with_name("static")
bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
ERROR_STATUS = {
    "provider_timeout": 504,
    "provider_rate_limited": 503,
    "provider_unavailable": 503,
    "provider_rejected_request": 422,
    "provider_configuration_error": 502,
    "provider_invalid_response": 502,
    "content_blocked": 422,
}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def credential(credentials: Credentials) -> str:
    token = credentials.credentials if credentials else ""
    if not token or len(token) > 512 or not token.isascii():
        raise HTTPException(401, "invalid_api_key", headers={"WWW-Authenticate": "Bearer"})
    return token


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    engine = database(settings.database_url)

    @asynccontextmanager
    async def lifespan(api: FastAPI):
        runtime = Runtime(settings.redis_url)
        try:
            await run_in_threadpool(Base.metadata.create_all, engine)
            if runtime.redis is not None:
                await runtime.redis.ping()
            async with httpx.AsyncClient(timeout=settings.timeout, trust_env=False) as client:
                api.state.runtime = runtime
                api.state.client = client
                yield
        finally:
            await runtime.close()
            await run_in_threadpool(engine.dispose)

    api = FastAPI(title="LLM Ops Gateway", version="1.0.0", lifespan=lifespan)
    api.mount("/assets", StaticFiles(directory=ASSETS), name="assets")

    @api.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/v1/") or request.url.path == "/dashboard/config":
            response.headers["Cache-Control"] = "no-store"
        return response

    @api.exception_handler(RequestValidationError)
    async def validation_error(_, exc):
        details = [{"field": ".".join(map(str, item["loc"])), "message": item["msg"]} for item in exc.errors()]
        return JSONResponse({"error": "invalid_request", "issues": details}, status_code=422)

    @api.exception_handler(SQLAlchemyError)
    @api.exception_handler(RedisError)
    async def storage_error(_, __):
        return JSONResponse({"error": "storage_unavailable"}, status_code=503)

    def require_admin(token: Annotated[str, Depends(credential)]):
        if not settings.admin_token or not secrets.compare_digest(token, settings.admin_token):
            raise HTTPException(403, "admin_required")

    def gateway_identity(token: Annotated[str, Depends(credential)]) -> str | None:
        if settings.demo and secrets.compare_digest(token, DEMO_KEY):
            return None
        with Session(engine) as session:
            key = session.scalar(select(APIKey).where(APIKey.digest == digest(token), APIKey.revoked_at.is_(None)))
            if key is None:
                raise HTTPException(401, "invalid_api_key", headers={"WWW-Authenticate": "Bearer"})
            return key.id

    GatewayIdentity = Annotated[str | None, Depends(gateway_identity)]
    # Nested dependency annotations are evaluated at definition time for FastAPI.

    @api.get("/", include_in_schema=False)
    def dashboard():
        return FileResponse(ASSETS / "index.html", headers={
            "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        })

    @api.get("/dashboard/config", include_in_schema=False)
    def dashboard_config():
        return {"mode": settings.mode, "demo_key": DEMO_KEY if settings.demo else None, "key_management": bool(settings.admin_token)}

    @api.get("/health")
    async def health(request: Request):
        await run_in_threadpool(ping, engine)
        if request.app.state.runtime.redis is not None:
            await request.app.state.runtime.redis.ping()
        return {"status": "ok", "mode": settings.mode}

    @api.get("/v1/models")
    def models(_: GatewayIdentity):
        return {"mode": settings.mode, "models": [
            {"id": model.alias, "provider": model.provider, "upstream_model": model.name,
             "input_usd_per_million": model.input_price, "output_usd_per_million": model.output_price}
            for model in settings.models.values()
        ]}

    @api.post("/v1/keys", status_code=201, dependencies=[Depends(require_admin)])
    def create_key(body: KeyRequest):
        secret = f"llmg_{secrets.token_urlsafe(32)}"
        key = APIKey(id=str(uuid4()), name=body.name, prefix=secret[:12], digest=digest(secret))
        with Session(engine, expire_on_commit=False) as session:
            session.add(key)
            session.commit()
            return {"api_key": secret, **key_details(key)}

    @api.get("/v1/keys", dependencies=[Depends(require_admin)])
    def list_keys():
        with Session(engine) as session:
            keys = session.scalars(select(APIKey).order_by(APIKey.created_at.desc())).all()
            return {"keys": [key_details(key) for key in keys]}

    @api.delete("/v1/keys/{key_id}", status_code=204, dependencies=[Depends(require_admin)])
    def revoke_key(key_id: str):
        with Session(engine) as session:
            key = session.get(APIKey, key_id)
            if key is None:
                raise HTTPException(404, "key_not_found")
            if key.revoked_at is None:
                key.revoked_at = utc_now()
                session.commit()
        return Response(status_code=204)

    @api.get("/v1/usage")
    def usage(
        owner: GatewayIdentity,
        hours: Annotated[int, Query(ge=1, le=720)] = 24,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ):
        return report(engine, [RequestLog.key_id == owner, RequestLog.mode == settings.mode],
                      utc_now() - timedelta(hours=hours), limit)

    @api.post(
        "/v1/chat/completions",
        response_model=Completion,
        responses={
            429: {"model": CompletionError, "description": "Gateway rate limit reached"},
            502: {"model": CompletionError, "description": "Provider configuration or response error"},
            504: {"model": CompletionError, "description": "Provider timed out"},
        },
    )
    async def chat(body: CompletionRequest, request: Request, owner: GatewayIdentity):
        selected = settings.models.get(body.model)
        if selected is None:
            raise HTTPException(404, "model_not_found")
        if body.simulate and settings.mode != "mock":
            raise HTTPException(422, "simulation_requires_mock_mode")
        started = time.perf_counter()
        request_id = str(uuid4())
        runtime = request.app.state.runtime
        identity = owner or "public-demo"
        allowed, remaining, reset = await runtime.consume(identity, settings.rate_limit)
        headers = {
            "X-Request-ID": request_id,
            "X-RateLimit-Limit": str(settings.rate_limit),
            "X-RateLimit-Remaining": str(max(remaining, 0)),
            "X-RateLimit-Reset": str(reset),
        }
        attempts: list[Attempt] = []

        async def respond(status: str, status_code: int, data: dict, served=None, cached=False):
            usage_data = data.get("usage")
            cost = data.get("estimated_cost_usd")
            latency = round((time.perf_counter() - started) * 1000)
            attributes = {
                "id": request_id, "key_id": owner, "mode": settings.mode,
                "requested_model": body.model, "served_model": served, "status": status,
                "latency_ms": latency, "cost_usd": Decimal(cost) if cost is not None else None,
                "fallback": served is not None and served != body.model, "cached": cached,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
            }
            if usage_data:
                attributes.update(usage_data)
            await run_in_threadpool(write_log, engine, attributes)
            return JSONResponse({
                **data, "id": request_id, "mode": settings.mode, "requested_model": body.model,
                "model": served, "latency_ms": latency, "fallback": attributes["fallback"],
                "cached": cached, "attempts": [attempt.model_dump() for attempt in attempts],
            }, status_code=status_code, headers=headers)

        if not allowed:
            headers["Retry-After"] = str(reset)
            return await respond("gateway_rate_limited", 429, {"error": "gateway_rate_limited"})

        cache_key = None
        if body.cache and settings.cache_ttl and owner is not None:
            cache_key = digest(json.dumps(
                [identity, settings.mode, selected.name, body.model_dump(mode="json")], sort_keys=True
            ))
            hit = await runtime.get(cache_key)
            if hit is not None:
                return await respond("success", 200, {
                    **hit, "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    "estimated_cost_usd": "0",
                }, selected.alias, cached=True)

        routes = [selected]
        if body.allow_fallback:
            routes.extend(model for model in settings.models.values() if model.provider != selected.provider)

        for model in routes:
            attempt_start = time.perf_counter()
            try:
                result = await complete(request.app.state.client, settings, model, body, model == selected)
            except ProviderError as error:
                attempts.append(Attempt(model=model.alias, status=error.code,
                                        latency_ms=round((time.perf_counter() - attempt_start) * 1000)))
                if error.retryable and model != routes[-1]:
                    continue
                return await respond(error.code, ERROR_STATUS[error.code], {"error": error.code})
            attempts.append(Attempt(model=model.alias, status="success",
                                    latency_ms=round((time.perf_counter() - attempt_start) * 1000)))
            output = {
                "provider": model.provider, "upstream_model": model.name,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": result.text},
                             "finish_reason": result.finish_reason}],
            }
            cost = estimate(model, result.usage)
            response = await respond("success", 200, {
                **output, "usage": result.usage.model_dump() if result.usage else None,
                "estimated_cost_usd": str(cost) if cost is not None else None,
            }, model.alias)
            if cache_key and model == selected:
                try:
                    await runtime.put(cache_key, output, settings.cache_ttl)
                except RedisError:
                    pass  # The completion and usage record have already succeeded.
            return response

    return api


app = create_app()
