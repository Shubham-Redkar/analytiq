"""AnalytIQ Backend - FastAPI application entry point."""

import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.v1.analysis import close_cached_llm_provider
from app.api.v1.router import router as v1_router
from app.core.config import configure_logging, get_settings

logger = logging.getLogger(__name__)
_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler.

    Startup: configure logging and validate settings.
    Shutdown: release any held resources.
    """
    settings = get_settings()
    configure_logging(settings)
    logger.info(
        "Starting %s | environment=%s | debug=%s",
        settings.app_name,
        settings.environment,
        settings.debug,
    )
    yield
    await close_cached_llm_provider()
    logger.info("Shutting down %s", settings.app_name)


def create_app() -> FastAPI:
    """Application factory - constructs and configures the FastAPI instance."""
    settings = get_settings()

    expose_docs = settings.environment != "production" or settings.enable_api_docs

    app = FastAPI(
        title=settings.app_name,
        description=(
            "AnalytIQ - Evidence-grounded, multi-agent AI data analytics platform. "
            "API v1 provides liveness, readiness, and analytical endpoints."
        ),
        version="0.1.0",
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if (expose_docs and settings.debug) else None,
        openapi_url="/openapi.json" if expose_docs else None,
        lifespan=lifespan,
    )

    # ------------------------------------------------------------------
    # Trusted Hosts, Request ID, Security Headers & Global Error Handler
    # ------------------------------------------------------------------
    if settings.trusted_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)

    @app.middleware("http")
    async def security_and_observability_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        raw_req_id = request.headers.get("X-Request-ID", "").strip()
        request_id = raw_req_id if _SAFE_REQ_ID_RE.match(raw_req_id) else str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()

        response = await call_next(request)
        duration_ms = (time.perf_counter() - start) * 1000.0

        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if settings.environment == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        logger.info(
            "http_request method=%s path=%s status=%s duration_ms=%.1f request_id=%s",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
            request_id,
        )
        return response

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        logger.exception(
            "Unhandled server exception path=%s request_id=%s",
            request.url.path,
            request_id,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "detail": "An unexpected internal error occurred.",
                "request_id": request_id,
            },
        )

    # ------------------------------------------------------------------
    # CORS
    # ------------------------------------------------------------------
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------
    # Root & Documentation Endpoints
    # ------------------------------------------------------------------
    @app.get(
        "/",
        summary="API Root",
        description="Returns API service metadata and operational entrypoints.",
        response_description="API service metadata and discovery paths.",
        tags=["root"],
    )
    async def root() -> dict[str, str]:
        """Root endpoint - independent of external dependencies like PostgreSQL."""
        return {
            "name": settings.app_name,
            "description": (
                "AnalytIQ - Evidence-grounded, multi-agent AI data analytics platform API."
            ),
            "version": "0.1.0",
            "docs_url": "/docs",
            "health_url": "/api/v1/health",
            "ready_url": "/api/v1/ready",
            "status": "running",
        }

    @app.get("/api/docs", include_in_schema=False)
    async def api_docs_redirect() -> RedirectResponse:
        """Convenience redirect from legacy /api/docs to canonical /docs."""
        return RedirectResponse(url="/docs")

    # ------------------------------------------------------------------
    # Routers
    # ------------------------------------------------------------------
    app.include_router(v1_router)

    return app


app = create_app()
