import asyncio
import hashlib
import io
import logging
import os
import random
import re
import secrets
import time
import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps
from prometheus_client import Counter, Gauge, Histogram
from redis.exceptions import RedisError

log = logging.getLogger("uvicorn.error")
BUCKETS = (.005, .01, .025, .05, .1, .2, .4, .75, 1, 2, 4, 8, 15)
CACHE = Counter("preview_cache_lookups", "Initial cache lookup outcomes", ["outcome"])
for outcome in ("hit", "miss"):
    CACHE.labels(outcome)

RENDERS = Counter("preview_renders", "Render starts")
RENDITION = Histogram("preview_render_seconds", "Image processing latency", buckets=BUCKETS)
QUEUE = Histogram("preview_queue_seconds", "Wait for a render slot", buckets=BUCKETS)
LEASE_WAIT = Histogram("preview_coalesced_wait_seconds", "Wait for shared publication", buckets=BUCKETS)
INFLIGHT = Gauge("preview_renders_in_flight", "Active image renders")
ADMISSION = Counter("preview_rejections", "Rejected work", ["reason"])

PUBLISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
redis.call('DEL', KEYS[1])
return 1
"""
RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class Busy(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    redis_url: str = "redis://redis:6379/0"
    assets: Path = Path("/assets")
    strategy: str = "coalesced"
    namespace: str = "default"
    slots: int = 2
    ttl: int = 300
    queue_timeout: float = 6.0
    wait_timeout: float = 8.0
    lease_ms: int = 30_000
    demo_delay: float = 0

    @classmethod
    def from_env(cls):
        config = cls(
            redis_url=os.getenv("REDIS_URL", cls.redis_url),
            assets=Path(os.getenv("ASSETS_DIR", str(cls.assets))),
            strategy=os.getenv("PREVIEW_STRATEGY", cls.strategy),
            namespace=os.getenv("CACHE_NAMESPACE", cls.namespace),
            slots=int(os.getenv("RENDER_SLOTS", str(cls.slots))),
            ttl=int(os.getenv("CACHE_TTL_SECONDS", str(cls.ttl))),
            demo_delay=float(os.getenv("DEMO_RENDER_DELAY_SECONDS", "0")),
        )
        if config.strategy not in {"baseline", "coalesced"}:
            raise ValueError("PREVIEW_STRATEGY must be baseline or coalesced")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", config.namespace):
            raise ValueError("Invalid cache namespace")
        if config.slots < 1 or config.ttl < 1 or not 0 <= config.demo_delay <= 2:
            raise ValueError("Invalid render or cache settings")
        return config


@dataclass(frozen=True)
class Asset:
    path: Path
    revision: str


def load_assets(directory):
    assets = {}
    for path in sorted(directory.glob("*.jpg")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 20_000_000:
            continue
        with path.open("rb") as source:
            revision = hashlib.file_digest(source, "sha256").hexdigest()
        assets[path.stem] = Asset(path, revision)
    if not assets:
        raise RuntimeError(f"No JPEG assets in {directory}")
    return assets


def make_webp(path, width, delay):
    if delay:
        time.sleep(delay)
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(path, formats=["JPEG"]) as source:
            if source.width * source.height > 24_000_000:
                raise ValueError("Image exceeds the pixel limit")
            image = ImageOps.exif_transpose(source)
            image.thumbnail((width, width * 2), Image.Resampling.LANCZOS)
            clean = image.convert("RGB")
            clean.info.clear()
            output = io.BytesIO()
            clean.save(output, "WEBP", quality=82, method=4)
            return output.getvalue()


class PreviewService:
    def __init__(self, redis, settings, assets):
        self.redis = redis
        self.settings = settings
        self.assets = assets
        self.slots = asyncio.Semaphore(settings.slots)
        self.active = set()

    def key(self, asset_id, width):
        asset = self.assets[asset_id]
        return f"preview:{self.settings.namespace}:webp-v1:{{{asset.revision}:{width}}}"

    async def get(self, asset_id, width):
        key = self.key(asset_id, width)
        value = await self.redis.get(key)
        CACHE.labels("hit" if value is not None else "miss").inc()
        if value is not None:
            return value, "hit"

        if self.settings.strategy == "baseline":
            data = await self.render(asset_id, width)
            await self.redis.set(key, data, ex=self.settings.ttl)
            return data, "rendered"

        return await self.coalesced(key, asset_id, width)

    async def coalesced(self, key, asset_id, width):
        lease = f"{key}:lease"
        token = secrets.token_hex(16)
        start = time.monotonic()
        waited = False
        try:
            while True:
                if await self.redis.set(lease, token, nx=True, px=self.settings.lease_ms):
                    published = False
                    try:
                        # The previous owner may have published between GET and SET NX.
                        value = await self.redis.get(key)
                        if value is not None:
                            return value, "shared"
                        data = await self.render(asset_id, width)
                        published = await self.redis.eval(
                            PUBLISH, 2, lease, key, token, data, self.settings.ttl
                        )
                        if published:
                            return data, "rendered"
                        ADMISSION.labels("lease_expired").inc()
                        raise Busy("Render lease expired")
                    finally:
                        if not published:
                            try:
                                await self.redis.eval(RELEASE, 1, lease, token)
                            except RedisError:
                                log.warning("lease_release_failed asset=%s width=%d", asset_id, width)

                waited = True
                value = await self.redis.get(key)
                if value is not None:
                    return value, "shared"
                remaining = self.settings.wait_timeout - (time.monotonic() - start)
                if remaining <= 0:
                    ADMISSION.labels("shared_timeout").inc()
                    raise Busy("Timed out waiting for shared preview")
                await asyncio.sleep(min(remaining, random.uniform(.025, .075)))
        finally:
            if waited:
                LEASE_WAIT.observe(time.monotonic() - start)

    async def render(self, asset_id, width):
        started = time.monotonic()
        try:
            await asyncio.wait_for(self.slots.acquire(), self.settings.queue_timeout)
        except TimeoutError as error:
            ADMISSION.labels("queue_timeout").inc()
            raise Busy("Render queue is busy") from error
        finally:
            QUEUE.observe(time.monotonic() - started)
        # Keep the capacity slot until Pillow really stops, even if a caller cancels.
        task = asyncio.create_task(self._render_in_slot(asset_id, width))
        self.active.add(task)
        task.add_done_callback(self.active.discard)
        task.add_done_callback(self._retrieve_exception)
        return await asyncio.shield(task)

    @staticmethod
    def _retrieve_exception(task):
        if not task.cancelled():
            task.exception()

    async def _render_in_slot(self, asset_id, width):
        try:
            RENDERS.inc()
            log.info("render_started asset=%s width=%d strategy=%s", asset_id, width, self.settings.strategy)
            with INFLIGHT.track_inprogress(), RENDITION.time():
                return await asyncio.to_thread(
                    make_webp, self.assets[asset_id].path, width, self.settings.demo_delay
                )
        finally:
            self.slots.release()
