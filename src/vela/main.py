"""FastAPI application entrypoint."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse

from . import db, errors, observability, rate_limit
from .api import admin, auth, candidate, company, files, jobs, mcp
from .config import settings
from .web import routes as web

VERSION = "0.2.0"


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings.validate()
    observability.configure_logging()
    try:
        await db.init_pool()
    except Exception as exc:  # noqa: BLE001 - the API should boot and report unhealth, not crash
        print(f"[startup] database unavailable: {exc}")
    observability.log().info("startup", env=settings.env, version=VERSION)
    yield
    await db.close_pool()


app = FastAPI(
    title="Vela",
    version=VERSION,
    description=(
        "Explainable two-sided job matching. Candidate digests with cited reasons, "
        "company shortlists with consent-gated contact release."
    ),
    lifespan=lifespan,
)

errors.install(app)

if settings.allowed_host_list != ["*"]:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_host_list)
if settings.cors_origin_list:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["authorization", "content-type", "x-request-id"],
    )

# Rate limiting runs inside observability so a 429 is still counted and traced.
app.middleware("http")(rate_limit.middleware)
app.middleware("http")(observability.middleware)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    declared = request.headers.get("content-length")
    if declared:
        try:
            too_large = int(declared) > settings.max_request_bytes
        except ValueError:
            too_large = True
        if too_large:
            return JSONResponse(
                {
                    "type": "https://vela.example/problems/request-too-large",
                    "title": "Request too large",
                    "status": 413,
                },
                status_code=413,
            )
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'; form-action 'self'",
    )
    if settings.public_base_url.startswith("https://"):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response

for router in (
    auth.router,
    candidate.router,
    jobs.router,
    company.router,
    admin.router,
    mcp.router,
    files.router,
    web.router,
):
    app.include_router(router)


@app.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    return await observability.metrics_endpoint(request)


@app.get("/health")
async def health() -> dict:
    try:
        await db.fetchval("select 1")
        database = "ok"
    except Exception as exc:  # noqa: BLE001
        database = f"error: {type(exc).__name__}"
    return {
        "service": settings.service_name,
        "status": "ok" if database == "ok" else "degraded",
        "database": database,
        "storage": settings.storage_backend,
        "email": settings.email_backend,
        "billing": settings.billing_provider,
        "llm_provider": settings.llm_provider,
        "embedding_provider": settings.embedding_provider,
        "version": VERSION,
    }



