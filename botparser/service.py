import asyncio
from collections import OrderedDict
import math
import time

from .cache import SharedMediaCache
from .config import MediaConfig, SUPPORTED_MEDIA_PLATFORMS
from .limits import JobGate
from .model import MediaBundle
from .observability import MEDIA_TRACE_ID, logger, new_trace_id
from .parser_lite import ParserLiteBackend
from .routing import SupportedLink


class MediaLease:
    """Keep files alive until the Adapter has finished using them."""

    def __init__(self, bundle, trace_id, cache, ttl):
        self.bundle: MediaBundle = bundle
        self.trace_id = trace_id
        self._cache = cache
        self._ttl = ttl
        self._paths = cache.hold(bundle.paths)
        self._released = False

    def hold(self):
        if self._released:
            raise RuntimeError("lease is released")
        return MediaLease(self.bundle, self.trace_id, self._cache, self._ttl)

    def release(self, ttl_seconds=None):
        ttl = self._ttl if ttl_seconds is None else ttl_seconds
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("retention must be positive and finite")
        if not self._released:
            self._cache.release(self._paths, ttl)
            self._released = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class MediaService:
    def __init__(self, config: MediaConfig, backend=None):
        self.config = config
        self.cache = SharedMediaCache(config.cache_dir, max_bytes=config.cache_max_bytes, residual_ttl=config.residual_ttl_seconds)
        self.backend = backend if backend is not None else ParserLiteBackend(config)
        self.gate = JobGate(concurrency=config.concurrency, queue_size=config.queue_size, user_rate=config.user_jobs_per_minute, global_rate=config.global_jobs_per_minute)
        self._results = OrderedDict()
        self._jobs = set()
        self._cleanup_task = None
        self._closed = False

    def match_url(self, url: str) -> SupportedLink | None:
        return self.backend.match_url(url, SUPPORTED_MEDIA_PLATFORMS)

    async def _periodic_cleanup(self):
        while True:
            await asyncio.sleep(min(60, self.config.cache_ttl_seconds))
            await self.cleanup()

    async def cleanup(self):
        await self.cache.cleanup()
        now = time.monotonic()
        for key, (deadline, bundle) in list(self._results.items()):
            if deadline <= now or not all(p.is_file() for p in bundle.paths):
                self._results.pop(key, None)

    async def parse(self, link: SupportedLink | str, *, user_key: str, trace_id: str | None = None) -> MediaLease:
        if self._closed:
            raise RuntimeError("service is closed")
        matched = self.match_url(link if isinstance(link, str) else link.url)
        if matched is None or (isinstance(link, SupportedLink) and link != matched):
            raise ValueError("unsupported or mismatched link")
        link = matched
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._periodic_cleanup())
        task = asyncio.current_task()
        self._jobs.add(task)
        trace_id = trace_id or new_trace_id()
        token = MEDIA_TRACE_ID.set(trace_id)
        started = time.perf_counter()
        logger.info("media_perf trace=%s stage=job platform=%s outcome=start", trace_id, link.platform)
        outcome = "error"
        try:
            async with asyncio.timeout(self.config.total_timeout_seconds):
                async with self.gate.slot(user_key):
                    # Keep hit validation and file protection atomic with cleanup.
                    with self.cache._lock:
                        entry = self._results.get(link.cache_key)
                        cached = entry and entry[0] > time.monotonic() and all(p.is_file() for p in entry[1].paths)
                        # Allow inputs plus merged output/LivePhoto intermediates, not just the final file.
                        required_bytes = 0 if cached else 4 * self.config.platforms[link.platform].max_size_mb * 1024 * 1024
                        self.cache.begin_write(required_bytes)
                    try:
                        if cached:
                            bundle = entry[1]
                            logger.debug("media_perf trace=%s stage=cache outcome=hit", trace_id)
                        else:
                            self._results.pop(link.cache_key, None)
                            def reserve_space(total_bytes):
                                nonlocal required_bytes
                                self.cache.reserve_space(total_bytes, replacing=required_bytes)
                                required_bytes = total_bytes
                            bundle = await self.backend.parse(link, reserve_space=reserve_space)
                            self._results[link.cache_key] = (time.monotonic() + self.config.cache_ttl_seconds, bundle)
                            if len(self._results) > 50:
                                self._results.popitem(last=False)
                        lease = MediaLease(bundle, trace_id, self.cache, self.config.cache_ttl_seconds)
                        self.cache.retain(bundle.paths, self.config.cache_ttl_seconds)
                        outcome = "ok"
                        return lease
                    finally:
                        self.cache.end_write(required_bytes)
        except BaseException as exc:
            outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else type(exc).__name__
            logger.warning("media_perf trace=%s stage=job error_type=%s", trace_id, outcome)
            raise
        finally:
            logger.info("media_perf trace=%s stage=job outcome=%s elapsed_ms=%.1f", trace_id, outcome, (time.perf_counter() - started) * 1000)
            MEDIA_TRACE_ID.reset(token)
            self._jobs.discard(task)

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        tasks = list(self._jobs)
        if self._cleanup_task is not None:
            tasks.append(self._cleanup_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.backend.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()
