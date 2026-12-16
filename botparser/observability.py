from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime, timezone
import logging
from pathlib import Path
import time
from typing import Awaitable, TypeVar
from urllib.parse import urlsplit
import uuid


logger = logging.getLogger("botparser")
MEDIA_TRACE_ID: ContextVar[str | None] = ContextVar("media_trace_id", default=None)
T = TypeVar("T")


class _CoreHttpLogFilter(logging.Filter):
    def filter(self, record):
        # HTTPX logs full request URLs at INFO; suppress only Core's requests.
        return MEDIA_TRACE_ID.get() is None


_http_logger = logging.getLogger("httpx")
# Plugin reload creates a new ContextVar; replace this namespace's old filter.
for _filter in list(_http_logger.filters):
    if type(_filter).__module__ == __name__ and type(_filter).__name__ == "_CoreHttpLogFilter":
        _http_logger.removeFilter(_filter)
_http_logger.addFilter(_CoreHttpLogFilter())

def new_trace_id() -> str:
    return uuid.uuid4().hex[:12]


def host_from_url(url: str) -> str:
    try:
        return urlsplit(url).hostname or "unknown"
    except ValueError:
        return "unknown"


async def observe_cdn_download(
    *, url: str, role: str, file_path: str | Path, operation: Awaitable[T]
) -> T:
    """Time a real parser-lite transfer without retaining or logging its URL."""
    trace_id = MEDIA_TRACE_ID.get()
    if trace_id is None:
        return await operation

    started = time.perf_counter()
    started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    download_id = uuid.uuid4().hex[:8]
    host = host_from_url(url)
    try:
        result = await operation
    except BaseException as exc:
        logger.debug(
            "media_perf trace=%s stage=cdn_download id=%s role=%s host=%s "
            "started_at=%s outcome=error elapsed_ms=%.1f error_type=%s",
            trace_id,
            download_id,
            role,
            host,
            started_at,
            (time.perf_counter() - started) * 1000,
            type(exc).__name__,
        )
        raise

    elapsed = time.perf_counter() - started
    try:
        size_bytes = Path(str(file_path)).stat().st_size
    except (OSError, TypeError, ValueError):
        size_bytes = None
    speed_mib_s = (
        size_bytes / (1024 * 1024) / elapsed
        if size_bytes is not None and elapsed > 0
        else None
    )
    logger.debug(
        "media_perf trace=%s stage=cdn_download id=%s role=%s host=%s "
        "started_at=%s outcome=ok elapsed_ms=%.1f bytes=%s avg_mib_s=%s",
        trace_id,
        download_id,
        role,
        host,
        started_at,
        elapsed * 1000,
        size_bytes if size_bytes is not None else "unknown",
        f"{speed_mib_s:.3f}" if speed_mib_s is not None else "unknown",
    )
    return result
