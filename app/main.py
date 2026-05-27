import asyncio
import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address
from starlette.responses import JSONResponse, RedirectResponse, Response

from app.api.api import api_router
from app.services import flaresolverr_sessions
from app.settings import settings
from app.utils.ntf import notify_request

try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        generate_latest,
    )

    _PROMETHEUS_AVAILABLE = True
except ImportError:  # pragma: no cover — only when the dep is missing
    _PROMETHEUS_AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain"

    def generate_latest() -> bytes:  # type: ignore[no-redef]
        return b"# prometheus_client not installed\n"

logger = logging.getLogger(__name__)

limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[settings.RATE_LIMITING_FREQUENCY],
    enabled=settings.RATE_LIMITING_ENABLE,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Multi-IP proxy pool — runs in a worker thread so the FastAPI
    # event loop stays responsive while FlareSolverr creates N Chrome
    # contexts (each takes 3-10s, parallelised inside create_session_pool).
    try:
        created = await asyncio.to_thread(flaresolverr_sessions.create_session_pool)
        logger.info("hltv-api lifespan: %d FS sessions ready", created)
    except Exception:  # pragma: no cover — startup must not crash
        logger.exception("hltv-api lifespan: create_session_pool failed (continuing)")
    yield
    try:
        await asyncio.to_thread(flaresolverr_sessions.destroy_session_pool)
    except Exception:  # pragma: no cover
        logger.exception("hltv-api lifespan: destroy_session_pool failed")


app = FastAPI(
    title="HLTV API",
    description="API build to extract data from HLTV.org",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.middleware("http")(notify_request)
app.add_middleware(SlowAPIMiddleware)
app.include_router(api_router)


@app.get("/", include_in_schema=False)
def docs_redirect():
    return RedirectResponse(url="/docs")


@app.get("/healthz", include_in_schema=False)
def healthz():
    """Liveness + FS session pool snapshot.

    `pool.size = 0` is valid (legacy proxy-less mode). Callers
    interpret `size > 0` as multi-IP mode active.
    """
    stats = flaresolverr_sessions.pool_stats()
    return JSONResponse({"status": "ok", "pool": stats})


@app.get("/metrics", include_in_schema=False)
def metrics():
    """Prometheus scrape endpoint.

    Surfaces `hltv_sidecar_proxy_used{proxy_ip,status}` (incremented by
    `flaresolverr_sessions.acquire_session/mark_*`) so Grafana can
    draw per-IP utilisation pies and an alert can fire on >30% skew.
    Returns a 503 plaintext when prometheus_client isn't installed —
    monitoring degrades to silence, not a 500.
    """
    if not _PROMETHEUS_AVAILABLE:
        return Response(
            b"# prometheus_client not installed\n",
            media_type="text/plain",
            status_code=503,
        )
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


def main():
    uvicorn.run(
        "app.main:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=True,
        log_level="debug",
    )


if __name__ == "__main__":
    main()
