import asyncio
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi import Path as RoutePath
from PIL import Image
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.service import BUCKETS, Busy, PreviewService, Settings, load_assets

REQUESTS = Counter("preview_http_requests", "Preview responses", ["status"])
LATENCY = Histogram("preview_http_seconds", "Preview response latency", ["status"], buckets=BUCKETS)
for status_code in ("200", "404", "422", "500", "503"):
    REQUESTS.labels(status_code)
    LATENCY.labels(status_code)


def create_app(settings=None, redis_factory=Redis.from_url):
    config = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(api):
        assets = load_assets(config.assets)
        redis = redis_factory(
            config.redis_url, socket_connect_timeout=1, socket_timeout=1,
            max_connections=128, retry=Retry(NoBackoff(), 0),
        )
        service = PreviewService(redis, config, assets)
        api.state.service = service
        try:
            yield
        finally:
            await asyncio.gather(*service.active, return_exceptions=True)
            await redis.aclose()

    api = FastAPI(title="Image Preview Service", lifespan=lifespan)

    @api.get("/healthz", include_in_schema=False)
    async def health():
        return {"status": "ok"}

    @api.get("/readyz", include_in_schema=False)
    async def ready(request: Request):
        try:
            await request.app.state.service.redis.ping()
        except RedisError as error:
            raise HTTPException(503, "Cache unavailable") from error
        return {"status": "ready", "strategy": config.strategy}

    @api.get("/metrics", include_in_schema=False)
    async def metrics():
        return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})

    @api.get("/previews/{asset_id}", responses={200: {"content": {"image/webp": {}}}},
             response_class=Response)
    async def preview(request: Request, asset_id: Annotated[str, RoutePath(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")],
                      width: Literal["320", "640", "960"] = "640"):
        service = request.app.state.service
        started = time.monotonic()
        status = 200
        try:
            if asset_id not in service.assets:
                raise HTTPException(404, "Asset not found")
            data, source = await service.get(asset_id, int(width))
            return Response(data, media_type="image/webp", headers={
                "Cache-Control": "public, max-age=60", "X-Preview-Source": source,
            })
        except HTTPException as error:
            status = error.status_code
            raise
        except (Busy, RedisError) as error:
            status = 503
            raise HTTPException(503, "Preview temporarily unavailable",
                                headers={"Retry-After": "1"}) from error
        except (OSError, ValueError, Image.DecompressionBombWarning, Image.DecompressionBombError) as error:
            status = 422
            raise HTTPException(422, "Unable to decode source image") from error
        except Exception:
            status = 500
            raise
        finally:
            REQUESTS.labels(str(status)).inc()
            LATENCY.labels(str(status)).observe(time.monotonic() - started)

    return api
