from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

from .config import MEDIA_PLATFORM_ORDER
from .config import MediaConfig
from ._vendor.parser_lite.config import pconfig
from .model import MediaBundle, MediaNode
from .observability import MEDIA_TRACE_ID, logger, observe_cdn_download
from .routing import SupportedLink

class MediaTooLarge(Exception):
    pass


class MediaTooLong(Exception):
    pass


class ParserLiteBackend:
    """Thin adapter around the pinned standalone parser-lite package with documented backports."""

    def __init__(self, config: MediaConfig):
        from ._vendor.parser_lite import Parser
        from ._vendor.parser_lite.parsers.bilibili import BilibiliParser
        from ._vendor.parser_lite.parsers.douyin import DouyinParser
        from ._vendor.parser_lite.parsers.rednote import RedNoteParser
        from ._vendor.parser_lite.parsers.x import XParser
        from ._vendor.parser_lite.download import DOWNLOADER
        acquire_runtime()
        self.config = config
        self._parsers = {
            name: Parser([cls]) for name, cls in zip(
                MEDIA_PLATFORM_ORDER, (DouyinParser, BilibiliParser, RedNoteParser, XParser)
            )
        }
        self._closed = False
        self._install_download_observer(DOWNLOADER)

    @staticmethod
    def _install_download_observer(downloader) -> None:
        """Observe parser-lite's actual transfer method; keep its lazy task API intact."""
        if getattr(downloader, "_hermes_download_observer_installed", False):
            return
        method_name = f"_{type(downloader).__name__.lstrip('_')}__download_with_retry"
        original_download = getattr(downloader, method_name, None)
        if original_download is None:
            logger.warning(
                "media_perf stage=cdn_download observer=unavailable "
                "parser_lite_method=%s",
                method_name,
            )
            return

        async def observed_download(*args, **kwargs):
            url = kwargs.get("url", args[0] if args else "")
            file_path = kwargs.get("file_path", args[1] if len(args) > 1 else "")
            desc = str(kwargs.get("desc", args[4] if len(args) > 4 else "")).lower()
            role = "audio" if "_audio" in desc or desc.endswith((".mp3", ".m4a")) else "image" if desc.endswith((".jpg", ".jpeg", ".png", ".webp")) else "video"
            return await observe_cdn_download(
                url=str(url),
                role=role,
                file_path=file_path,
                operation=original_download(*args, **kwargs),
            )

        setattr(downloader, method_name, observed_download)
        downloader._hermes_download_observer_installed = True

    def match_url(self, url: str, enabled_platforms: frozenset[str]) -> SupportedLink | None:
        from urllib.parse import urlsplit
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
                return None
            parsed.port
        except (ValueError, TypeError):
            return None
        domains = {
            "douyin": ("douyin.com", "iesdouyin.com"),
            "bilibili": ("bilibili.com", "b23.tv", "bili2233.cn"),
            "rednote": ("xiaohongshu.com", "xhslink.com", "xhslink.cn"),
            "x": ("x.com", "twitter.com"),
        }
        for name, parser in self._parsers.items():
            if name not in enabled_platforms or not any(host == d or host.endswith("." + d) for d in domains[name]):
                continue
            try:
                matched = parser.match(url)
            except Exception:
                continue
            return SupportedLink(url, matched.cache_key, name)
        return None

    async def _path(self, awaitable: Any, timeout: int) -> Path:
        try:
            downloaded = await asyncio.wait_for(awaitable, timeout=timeout)
        except Exception as exc:
            exc.media_stage = "download"
            raise
        path = Path(str(downloaded)).resolve()
        try:
            path.relative_to(self.config.cache_dir.resolve())
        except ValueError as exc:
            raise RuntimeError("parser-lite media escaped the shared cache") from exc
        try:
            size = path.stat().st_size
        except OSError as exc:
            exc.media_stage = "file"
            raise
        if size > pconfig.max_size * 1024 * 1024:
            raise MediaTooLarge
        return path

    async def _content_nodes(self, result: Any, *, reserve_space=None) -> tuple[list[MediaNode], list[MediaNode]]:
        from ._vendor.parser_lite.data import (
            AudioContent,
            GraphicContent,
            ImageContent,
            LinkContent,
            LivePhotoContent,
            MediaContent,
            StickerContent,
            VideoContent,
        )
        from ._vendor.parser_lite.utils.ffmpeg import FFmpeg

        immediate: list[MediaNode] = []
        forward: list[MediaNode] = []
        text_buffer: list[str] = []
        video_only = any(
            isinstance(item, VideoContent) and item.need_send for item in result.content
        )

        def flush_text() -> None:
            if text_buffer:
                text = "".join(text_buffer)
                text_buffer.clear()
                if text:
                    forward.append(MediaNode("text", text=f"{result.author.name}：{text}"))

        for item in result.content:
            if video_only and not isinstance(item, VideoContent):
                continue
            if isinstance(item, str):
                if text := item.strip():
                    text_buffer.append(text)
                continue
            if isinstance(item, StickerContent):
                text_buffer.append(item.desc or "[表情]")
                continue
            if isinstance(item, LinkContent):
                text_buffer.append(item.url)
                continue
            if not isinstance(item, MediaContent) or not item.need_send:
                continue
            if reserve_space is not None:
                # Only this item is in flight; completed files count as actual cache bytes.
                units = 4 if isinstance(item, (VideoContent, LivePhotoContent)) else 1
                reserve_space(units * pconfig.max_size * 1024 * 1024)
            if isinstance(item, (VideoContent, AudioContent)):
                if item.duration > pconfig.duration_maximum:
                    raise MediaTooLong
                path = await self._path(item.get_path(), self.config.download_timeout_seconds)
                immediate.append(
                    MediaNode(
                        "video" if isinstance(item, VideoContent) else "audio",
                        path=path,
                        immediate=True,
                    )
                )
                continue
            flush_text()
            if isinstance(item, LivePhotoContent):
                base = await self._path(item.get_base(), self.config.download_timeout_seconds)
                video = await self._path(item.get_path(), self.config.download_timeout_seconds)
                bgm = (
                    await self._path(item.bgm, self.config.download_timeout_seconds)
                    if item.bgm
                    else None
                )
                live = await asyncio.wait_for(
                    FFmpeg.merge_to_live_mp4(
                        image_path=base,
                        video_path=video,
                        bgm_path=bgm,
                        loop=item.loop,
                    ),
                    timeout=self.config.ffmpeg_timeout_seconds,
                )
                live_path = Path(str(live)).resolve()
                try:
                    live_path.relative_to(self.config.cache_dir.resolve())
                except ValueError as exc:
                    raise RuntimeError("parser-lite media escaped the shared cache") from exc
                if live_path.stat().st_size > pconfig.max_size * 1024 * 1024:
                    raise MediaTooLarge
                forward.append(MediaNode("video", path=live_path))
            elif isinstance(item, (ImageContent, GraphicContent)):
                path = await self._path(item.get_path(), self.config.download_timeout_seconds)
                forward.append(MediaNode("image", path=path))
                if isinstance(item, GraphicContent) and item.alt:
                    forward.append(MediaNode("text", text=item.alt))
        flush_text()
        return immediate, forward

    async def parse(self, link: SupportedLink, *, reserve_space=None) -> MediaBundle:
        from ._vendor.parser_lite.config import Config, config_scope
        from ._vendor.parser_lite.exception import DurationLimitException, SizeLimitException
        if self._closed:
            raise RuntimeError("backend is closed")
        limits = self.config.platforms[link.platform]
        base_dir = self.config.cache_dir / link.platform
        if link.platform == "bilibili":
            # Bilibili names files by BV/page, so quality must also scope its cache.
            base_dir /= f"q{limits.bili_quality or 80}"
        scoped = Config(
            base_dir=base_dir,
            plite_max_size=limits.max_size_mb,
            plite_duration_maximum=limits.max_duration_seconds,
            plite_max_retries=limits.retries,
            plite_bili_video_quality=limits.bili_quality or 80,
            plite_lazy_download=False,
            plite_max_comments=0,
            ffmpeg_timeout=self.config.ffmpeg_timeout_seconds,
            no_progress_timeout=self.config.no_progress_timeout_seconds,
        )
        started = time.perf_counter()
        trace_id = MEDIA_TRACE_ID.get()
        with config_scope(scoped):
            try:
                bundle = await self._parse(link, reserve_space=reserve_space)
            except SizeLimitException as exc:
                self._log_total_parse(trace_id, started, "size_limit")
                raise MediaTooLarge from exc
            except DurationLimitException as exc:
                self._log_total_parse(trace_id, started, "duration_limit")
                raise MediaTooLong from exc
            except BaseException:
                self._log_total_parse(trace_id, started, "error")
                raise
        self._log_total_parse(trace_id, started, "ok", bundle)
        return bundle

    @staticmethod
    def _log_total_parse(trace_id, started: float, outcome: str, bundle=None) -> None:
        if trace_id is None:
            return
        try:
            size_bytes = (
                sum(path.stat().st_size for path in bundle.paths if path.exists())
                if bundle is not None
                else "unknown"
            )
        except OSError:
            size_bytes = "unknown"
        logger.debug(
            "media_perf trace=%s stage=parse_total outcome=%s elapsed_ms=%.1f "
            "final_bytes=%s",
            trace_id,
            outcome,
            (time.perf_counter() - started) * 1000,
            size_bytes,
        )

    async def _parse(self, link: SupportedLink, *, reserve_space=None) -> MediaBundle:
        parser = self._parsers[link.platform]
        trace_id = MEDIA_TRACE_ID.get()
        metadata_started = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                self._metadata(parser, link), timeout=self.config.metadata_timeout_seconds
            )
        except BaseException as exc:
            if isinstance(exc, Exception):
                # Preserve exception type/cause for callers while naming its real phase.
                exc.media_stage = "metadata"
            if trace_id is not None:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                logger.debug(
                    "media_perf trace=%s stage=link_parse outcome=error "
                    "elapsed_ms=%.1f error_type=%s status_code=%s",
                    trace_id,
                    (time.perf_counter() - metadata_started) * 1000,
                    type(exc).__name__,
                    status if type(status) is int else "unknown",
                )
            raise
        if trace_id is not None:
            logger.debug(
                "media_perf trace=%s stage=link_parse outcome=ok elapsed_ms=%.1f",
                trace_id,
                (time.perf_counter() - metadata_started) * 1000,
            )
        materialize_started = time.perf_counter()
        try:
            immediate, forward = await self._content_nodes(result, reserve_space=reserve_space)
        except BaseException as exc:
            if trace_id is not None:
                logger.debug(
                    "media_perf trace=%s stage=materialize outcome=error "
                    "elapsed_ms=%.1f error_type=%s",
                    trace_id,
                    (time.perf_counter() - materialize_started) * 1000,
                    type(exc).__name__,
                )
            raise
        if result.repost is not None:
            repost_immediate, repost_forward = await self._content_nodes(result.repost, reserve_space=reserve_space)
            immediate.extend(repost_immediate)
            if repost_forward:
                forward.append(MediaNode("text", text=">>>>>原帖<<<<<"))
                forward.extend(repost_forward)
        nodes = tuple(immediate + forward)
        if trace_id is not None:
            try:
                media_bytes = sum(
                    node.path.stat().st_size
                    for node in nodes
                    if node.path is not None and node.path.exists()
                )
            except OSError:
                media_bytes = "unknown"
            logger.debug(
                "media_perf trace=%s stage=materialize outcome=ok elapsed_ms=%.1f "
                "final_bytes=%s",
                trace_id,
                (time.perf_counter() - materialize_started) * 1000,
                media_bytes,
            )
        if not nodes:
            raise RuntimeError("parser-lite returned no sendable media")
        return MediaBundle(nodes)

    async def _metadata(self, parser, link):
        import httpx
        from curl_cffi.requests.exceptions import RequestException
        from ._vendor.parser_lite.download.client import RetryableDownloadError
        for attempt in range(pconfig.max_retries + 1):
            try:
                return await parser.parse(link.url)
            except (httpx.TransportError, RequestException, RetryableDownloadError, httpx.HTTPStatusError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                recoverable = status is None or status in {408, 429} or status >= 500
                # X owns its one guest refresh and intentionally does not retry API status errors.
                if not recoverable or attempt == pconfig.max_retries:
                    raise
                logger.debug("media_perf trace=%s stage=metadata_retry attempt=%d error_type=%s", MEDIA_TRACE_ID.get(), attempt + 1, type(exc).__name__)
                await asyncio.sleep(min(2 ** attempt, 8))

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            errors = await asyncio.gather(*(parser.aclose() for parser in self._parsers.values()), return_exceptions=True)
        finally:
            await release_runtime()
        for error in errors:
            if isinstance(error, BaseException):
                raise error


_runtime_users = 0

def acquire_runtime():
    global _runtime_users
    from ._vendor.parser_lite.download import DOWNLOADER
    from ._vendor.parser_lite.download.client import UniHttpClient
    from ._vendor.parser_lite.constants import DOWNLOAD_TIMEOUT
    from ._vendor.parser_lite.utils.bilibili import client
    if DOWNLOADER.client._httpx.is_closed:
        DOWNLOADER.client = UniHttpClient(DOWNLOAD_TIMEOUT)
    if client.CLIENT.is_closed:
        client.CLIENT = client.create_client()
    _runtime_users += 1

async def release_runtime():
    global _runtime_users
    _runtime_users -= 1
    if _runtime_users == 0:
        from ._vendor.parser_lite import shutdown_runtime
        await shutdown_runtime()
