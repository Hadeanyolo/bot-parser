import asyncio
from dataclasses import replace
import errno
import importlib.util
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from contextlib import asynccontextmanager

import httpx
from anyio import Path as AsyncPath

from botparser import (MediaBundle, MediaConfig, MediaNode, MediaService,
                       PlatformConfig, QueueFull, RateLimited, SupportedLink)
from botparser.cache import SharedMediaCache
from botparser.parser_lite import ParserLiteBackend, MediaTooLarge, MediaTooLong
from botparser._vendor.parser_lite.config import Config, config_scope, pconfig
from botparser._vendor.parser_lite.download import DOWNLOADER, StreamDownloader
from botparser._vendor.parser_lite.download.client import UniResponse, RetryableDownloadError, HTTPStatusError
from botparser._vendor.parser_lite.exception import ParseException, SizeLimitException
from botparser._vendor.parser_lite.utils.ffmpeg import FFmpeg


class FakeBackend:
    def __init__(self, root):
        self.root = root
        self.calls = 0
        self.delay = 0
        self.closed = False
        self.started = asyncio.Event()
        self.cancelled = False

    def match_url(self, url, platforms):
        return SupportedLink(url, url, "x") if url.startswith("https://x.com/") else None

    async def parse(self, link, *, reserve_space=None):
        self.calls += 1
        self.started.set()
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.root.mkdir(exist_ok=True)
        path = self.root / "video.mp4"
        path.write_bytes(b"video")
        return MediaBundle((MediaNode("video", path=path, immediate=True),))

    async def aclose(self):
        self.closed = True


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = FakeBackend(self.root)
        self.config = MediaConfig(cache_dir=self.root, user_jobs_per_minute=50, global_jobs_per_minute=50)
        self.service = MediaService(self.config, self.backend)

    async def asyncTearDown(self):
        await self.service.aclose()
        self.temp.cleanup()

    async def test_cache_hit_missing_file_and_expired_entry(self):
        first = await self.service.parse("https://x.com/1", user_key="test")
        second = await self.service.parse("https://x.com/1", user_key="test")
        self.assertEqual(self.backend.calls, 1)
        self.assertEqual(first.bundle, second.bundle)
        first.release()
        second.release()
        first.bundle.paths[0].unlink()
        (await self.service.parse("https://x.com/1", user_key="test")).release()
        self.assertEqual(self.backend.calls, 2)
        self.service._results["https://x.com/1"] = (0, first.bundle)
        (await self.service.parse("https://x.com/1", user_key="test")).release()
        self.assertEqual(self.backend.calls, 3)

    async def test_lease_nested_holds_and_retention_beat_ttl_and_capacity(self):
        lease = await self.service.parse("https://x.com/1", user_key="test")
        self.service.cache.max_bytes = 1
        nested = lease.hold()
        path = lease.bundle.paths[0]
        self.service.cache._deadlines[path] = 0
        await self.service.cleanup()
        self.assertTrue(path.exists())
        lease.release(0.05)
        lease.release()
        await asyncio.sleep(0.06)
        await self.service.cleanup()
        self.assertTrue(path.exists())
        nested.release(0.05)
        await self.service.cleanup()
        self.assertTrue(path.exists())
        await asyncio.sleep(0.06)
        await self.service.cleanup()
        self.assertFalse(path.exists())

    async def test_writer_protection_and_cancel_releases_gate(self):
        path = self.root / "incomplete.part"
        self.service.cache.residual_ttl = 0
        self.backend.delay = 20
        task = asyncio.create_task(self.service.parse("https://x.com/1", user_key="test"))
        await self.backend.started.wait()
        path.write_bytes(b"partial")
        await self.service.cleanup()
        self.assertTrue(path.exists())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.backend.cancelled)
        self.assertEqual(self.service.cache._writers, 0)
        self.backend.delay = 0
        (await self.service.parse("https://x.com/2", user_key="test")).release()

    async def configure_storage(self, max_bytes, concurrency=1):
        await self.service.aclose()
        sites = dict(self.config.platforms)
        sites["x"] = PlatformConfig(max_size_mb=1)
        self.backend = FakeBackend(self.root)
        self.service = MediaService(replace(self.config, platforms=sites, cache_max_bytes=max_bytes, concurrency=concurrency), self.backend)

    async def test_capacity_blocks_new_links_but_keeps_retained_files_and_cache_hit(self):
        budget = 4 * 1024 * 1024
        await self.configure_storage(budget + 5)
        paths = []
        async def download(link, *, reserve_space=None):
            self.backend.calls += 1
            path = self.root / f"{self.backend.calls}.mp4"
            path.write_bytes(b"video")
            paths.append(path)
            return MediaBundle((MediaNode("video", path=path, immediate=True),))
        with patch.object(self.backend, "parse", side_effect=download), patch("botparser.cache.shutil.disk_usage", return_value=SimpleNamespace(free=1024 ** 3)):
            first = await self.service.parse("https://x.com/1", user_key="test")
            first.release(self.config.residual_ttl_seconds)  # Unknown-send retention must survive.
            second = await self.service.parse("https://x.com/2", user_key="test")
            with self.assertRaises(OSError) as error:
                await self.service.parse("https://x.com/3", user_key="test")
            self.assertEqual(error.exception.errno, errno.ENOSPC)
            self.assertEqual(self.backend.calls, 2)
            with patch("botparser.cache.shutil.disk_usage", side_effect=AssertionError("cache hits need no disk budget")):
                hit = await self.service.parse("https://x.com/1", user_key="test")
                self.assertEqual(hit.bundle, first.bundle)
                hit.release()
            await self.service.cleanup()
            self.assertTrue(all(path.exists() for path in paths))
            second.release()
        self.assertEqual(self.service.cache._reserved_bytes, 0)
        self.assertEqual(self.service.cache._writers, 0)

    async def test_low_disk_headroom_rejects_before_backend_work(self):
        budget = 4 * 1024 * 1024
        await self.configure_storage(1024 ** 3)
        with patch("botparser.cache.shutil.disk_usage", return_value=SimpleNamespace(free=budget + 64 * 1024 * 1024 - 1)):
            with self.assertRaises(OSError) as error:
                await self.service.parse("https://x.com/1", user_key="test")
        self.assertEqual(error.exception.errno, errno.ENOSPC)
        self.assertEqual(self.backend.calls, 0)
        self.assertEqual(self.service.cache._reserved_bytes, 0)
        self.assertEqual(self.service.cache._writers, 0)

    async def test_concurrent_admission_and_cancelled_budget_release(self):
        budget = 4 * 1024 * 1024
        for capacity, free in ((budget, 1024 ** 3), (1024 ** 3, budget + 64 * 1024 * 1024)):
            with self.subTest(capacity=capacity, free=free):
                await self.configure_storage(capacity, concurrency=2)
                self.backend.delay = 30
                with patch("botparser.cache.shutil.disk_usage", return_value=SimpleNamespace(free=free)):
                    task = asyncio.create_task(self.service.parse("https://x.com/1", user_key="test"))
                    await self.backend.started.wait()
                    try:
                        with self.assertRaises(OSError) as error:
                            await self.service.parse("https://x.com/2", user_key="test")
                        self.assertEqual(error.exception.errno, errno.ENOSPC)
                        self.assertEqual(self.backend.calls, 1)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    self.assertEqual(self.service.cache._reserved_bytes, 0)
                    self.assertEqual(self.service.cache._writers, 0)
                    self.backend.delay = 0
                    lease = await self.service.parse("https://x.com/2", user_key="test")
                    lease.release()
                # The next subcase must start without the prior case's retained bytes.
                for path in self.root.iterdir():
                    path.unlink()

    async def test_failed_work_returns_budget_and_expired_files_are_reclaimed(self):
        budget = 4 * 1024 * 1024
        await self.configure_storage(budget)
        stale = self.root / "stale.part"
        stale.write_bytes(b"stale")
        os.utime(stale, (0, 0))
        with patch("botparser.cache.shutil.disk_usage", return_value=SimpleNamespace(free=1024 ** 3)):
            with patch.object(self.backend, "parse", side_effect=RuntimeError("synthetic failure")):
                with self.assertRaises(RuntimeError):
                    await self.service.parse("https://x.com/1", user_key="test")
            self.assertFalse(stale.exists())
            self.assertEqual(self.service.cache._reserved_bytes, 0)
            self.assertEqual(self.service.cache._writers, 0)
            (await self.service.parse("https://x.com/2", user_key="test")).release()

    async def test_metadata_budget_increase_is_checked_before_materialization(self):
        budget = 4 * 1024 * 1024
        await self.configure_storage(budget)
        materialize = Mock()
        async def gallery(link, *, reserve_space):
            reserve_space(5 * 1024 * 1024)
            materialize()
        with patch.object(self.backend, "parse", side_effect=gallery), patch("botparser.cache.shutil.disk_usage", return_value=SimpleNamespace(free=1024 ** 3)):
            with self.assertRaises(OSError) as error:
                await self.service.parse("https://x.com/gallery", user_key="test")
            self.assertEqual(error.exception.errno, errno.ENOSPC)
        materialize.assert_not_called()
        self.assertEqual(self.service.cache._reserved_bytes, 0)
        self.assertEqual(self.service.cache._writers, 0)

    async def test_expanded_budget_is_released_on_cancellation(self):
        budget = 8 * 1024 * 1024
        await self.configure_storage(budget)
        started = asyncio.Event()
        async def gallery(link, *, reserve_space):
            reserve_space(budget)
            started.set()
            await asyncio.sleep(30)
        with patch.object(self.backend, "parse", side_effect=gallery), patch("botparser.cache.shutil.disk_usage", return_value=SimpleNamespace(free=1024 ** 3)):
            task = asyncio.create_task(self.service.parse("https://x.com/gallery", user_key="test"))
            await started.wait()
            self.assertEqual(self.service.cache._reserved_bytes, budget)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.service.cache._reserved_bytes, 0)
        self.assertEqual(self.service.cache._writers, 0)

    async def test_short_queue_and_cancelled_waiter(self):
        self.service.gate._queue_size = 1
        self.backend.delay = 20
        first = asyncio.create_task(self.service.parse("https://x.com/1", user_key="test"))
        await self.backend.started.wait()
        second = asyncio.create_task(self.service.parse("https://x.com/2", user_key="test"))
        await asyncio.sleep(0)
        with self.assertRaises(QueueFull):
            await self.service.parse("https://x.com/3", user_key="test")
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        self.assertEqual(self.service.gate._queued, 0)
        await self.service.aclose()
        self.assertTrue(first.cancelled())
        self.assertTrue(self.backend.closed)

    async def test_total_timeout_and_rate_limit(self):
        self.service.config = replace(self.config, total_timeout_seconds=0.01)
        self.backend.delay = 1
        with self.assertRaises(TimeoutError):
            await self.service.parse("https://x.com/1", user_key="test")
        self.backend.delay = 0
        self.service.gate._user_rate = 1
        with self.assertRaises(RateLimited):
            await self.service.parse("https://x.com/2", user_key="test")

    async def test_reject_forged_link_and_closed_service(self):
        with self.assertRaises(ValueError):
            await self.service.parse(SupportedLink("https://x.com/1", "forged", "x"), user_key="test")
        await self.service.aclose()
        with self.assertRaises(RuntimeError):
            await self.service.parse("https://x.com/1", user_key="test")


class CacheTests(unittest.TestCase):
    def test_remote_media_names_cannot_be_paths(self):
        from botparser._vendor.parser_lite.utils.common import make_filename
        for name in ("", ".", "..", "/../"):
            with self.assertRaises(ValueError):
                make_filename(name)
        self.assertNotIn("/", make_filename("../../escape.mp4"))
        self.assertNotIn("\\", make_filename("..\\escape.mp4"))

    def test_config_rejects_invalid_limits_and_freezes_platform_mapping(self):
        for kwargs in ({"retries": -1}, {"retries": 6}, {"max_size_mb": 0}, {"bili_quality": 125}):
            with self.assertRaises(ValueError):
                PlatformConfig(**kwargs)
        config = MediaConfig(cache_dir=Path.cwd() / ".tmp")
        for kwargs in ({"queue_size": -1}, {"concurrency": 0}, {"total_timeout_seconds": float("nan")}, {"cache_dir": Path("relative")}):
            with self.assertRaises(ValueError):
                replace(config, **kwargs)
        with self.assertRaises(TypeError):
            config.platforms["x"] = PlatformConfig()

    def test_capacity_residual_expiry_and_directory_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "botparser"
            root.mkdir()
            sibling = Path(directory) / "other-plugin.dat"
            sibling.write_bytes(b"untouched")
            old = root / "old.part"
            old.write_bytes(b"old")
            os.utime(old, (0, 0))
            files = [root / f"{i}.mp4" for i in range(3)]
            for i, path in enumerate(files):
                path.write_bytes(b"1234")
                os.utime(path, (time.time() - 3 + i, time.time() - 3 + i))
            cache = SharedMediaCache(root, max_bytes=8, residual_ttl=60)
            cache.cleanup_sync()
            self.assertFalse(old.exists())
            self.assertEqual(sum(p.exists() for p in files), 2)
            with self.assertRaises(ValueError):
                cache.hold([sibling])
            self.assertEqual(sibling.read_bytes(), b"untouched")


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = ParserLiteBackend(MediaConfig(cache_dir=self.root))

    async def asyncTearDown(self):
        await self.backend.aclose()
        self.temp.cleanup()

    async def test_domain_boundaries_and_all_four_matchers(self):
        urls = ["https://www.douyin.com/video/123", "https://www.bilibili.com/video/BV1xx411c7mD", "https://www.xiaohongshu.com/explore/abc?xsec_token=offline", "https://x.com/example/status/123"]
        self.assertEqual([self.backend.match_url(u, frozenset(self.backend._parsers)).platform for u in urls], list(self.backend._parsers))
        for url in ("https://evil.invalid/douyin.com/video/123", "https://evilx.com/example/status/123", "https://x.com.evil.invalid/example/status/123", "https://[", "https://x.com:bad/example/status/123", "https://user:secret@x.com/example/status/123"):
            self.assertIsNone(self.backend.match_url(url, frozenset(self.backend._parsers)))

    async def test_item_budget_refuses_before_download(self):
        from botparser._vendor.parser_lite.data import ImageContent
        image = ImageContent(path_task=None)
        gallery = SimpleNamespace(author=SimpleNamespace(name="test"), content=[image], repost=None)
        guard = Mock(side_effect=OSError(errno.ENOSPC, "synthetic capacity refusal"))
        with patch.object(self.backend, "_metadata", new=AsyncMock(return_value=gallery)):
            with self.assertRaises(OSError):
                await self.backend.parse(SupportedLink("unused", "x", "x"), reserve_space=guard)
        guard.assert_called_once_with(150 * 1024 * 1024)

    async def test_bilibili_quality_changes_actual_stream_selection(self):
        from botparser._vendor.parser_lite.parsers.bilibili import BilibiliParser
        data = {"dash": {"video": [
            {"id": quality, "codecs": "avc1", "base_url": f"https://cdn.example.invalid/{quality}", "backup_url": []}
            for quality in (64, 80)
        ]}}
        video = SimpleNamespace(get_download_url=AsyncMock(return_value=data))
        parser = BilibiliParser()
        try:
            for quality in (64, 80):
                with config_scope(Config(plite_bili_video_quality=quality)):
                    url, audio = await parser.extract_download_urls(video)
                self.assertEqual(url, f"https://cdn.example.invalid/{quality}")
                self.assertIsNone(audio)
        finally:
            await parser.aclose()

    async def test_last_close_reopens_shared_clients_for_next_service(self):
        from botparser._vendor.parser_lite.utils.bilibili import client, credential
        await self.backend.aclose()
        self.assertTrue(DOWNLOADER.client._httpx.is_closed)
        self.assertTrue(client.CLIENT.is_closed)
        second = ParserLiteBackend(MediaConfig(cache_dir=self.root))
        try:
            self.assertFalse(DOWNLOADER.client._httpx.is_closed)
            self.assertFalse(credential.client.CLIENT.is_closed)
        finally:
            await second.aclose()

    async def test_platform_config_isolation_through_materialization(self):
        platforms = dict(self.backend.config.platforms)
        platforms["x"] = PlatformConfig(max_size_mb=2, retries=0)
        platforms["douyin"] = PlatformConfig(max_size_mb=7, retries=3)
        self.backend.config = replace(self.backend.config, platforms=platforms)
        seen = []
        barrier = asyncio.Event()
        async def fake_parse(link, *, reserve_space=None):
            seen.append((link.platform, pconfig.max_size, pconfig.max_retries, str(pconfig.cache_dir)))
            if len(seen) == 2:
                barrier.set()
            await barrier.wait()
            await asyncio.sleep(0)
            self.assertEqual(pconfig.max_size, 2 if link.platform == "x" else 7)
            return MediaBundle((MediaNode("text", text="test"),))
        with patch.object(self.backend, "_parse", side_effect=fake_parse):
            await asyncio.gather(self.backend.parse(SupportedLink("unused", "x", "x")), self.backend.parse(SupportedLink("unused", "d", "douyin")))
        self.assertEqual({row[:3] for row in seen}, {("x", 2, 0), ("douyin", 7, 3)})
        self.assertTrue(all(str(self.root) in row[3] for row in seen))

    async def test_bilibili_quality_scopes_fixed_name_disk_cache(self):
        paths = []
        async def materialize(link, *, reserve_space=None):
            paths.append(str(pconfig.cache_dir))
            return MediaBundle((MediaNode("text", text="test"),))
        link = SupportedLink("unused", "bili", "bilibili")
        with patch.object(self.backend, "_parse", side_effect=materialize):
            await self.backend.parse(link)
            sites = dict(self.backend.config.platforms)
            sites["bilibili"] = PlatformConfig(bili_quality=64)
            self.backend.config = replace(self.backend.config, platforms=sites)
            await self.backend.parse(link)
        self.assertNotEqual(paths[0], paths[1])

    async def test_size_limit_and_path_escape(self):
        path = self.root / "large.mp4"
        path.write_bytes(b"x" * (1024 * 1024 + 1))
        with config_scope(Config(plite_max_size=1)):
            with self.assertRaises(MediaTooLarge):
                await self.backend._path(asyncio.sleep(0, result=path), 1)
        with self.assertRaises(RuntimeError):
            await self.backend._path(asyncio.sleep(0, result=self.root.parent / "escape"), 1)

    async def test_recoverable_metadata_only_is_retried(self):
        link = SupportedLink("unused", "x", "x")
        parser = SimpleNamespace(parse=AsyncMock(side_effect=[httpx.ReadTimeout("offline"), "ok"]))
        with config_scope(Config(plite_max_retries=1)), patch("botparser.parser_lite.asyncio.sleep", new=AsyncMock()):
            self.assertEqual(await self.backend._metadata(parser, link), "ok")
        self.assertEqual(parser.parse.await_count, 2)
        for error in (ParseException("invalid metadata"), OSError("disk"), httpx.HTTPStatusError("auth", request=httpx.Request("GET", "https://example.invalid"), response=httpx.Response(403))):
            parser.parse = AsyncMock(side_effect=error)
            with config_scope(Config(plite_max_retries=3)), self.assertRaises(type(error)):
                await self.backend._metadata(parser, link)
            self.assertEqual(parser.parse.await_count, 1)

    async def test_failure_phase_keeps_exception_type_and_cause(self):
        link = SupportedLink("unused", "x", "x")
        cause = ValueError("private payload")
        metadata_error = httpx.ReadTimeout("https://secret.invalid/?token=secret")
        metadata_error.__cause__ = cause
        with patch.object(self.backend, "_metadata", side_effect=metadata_error):
            with self.assertRaises(httpx.ReadTimeout) as caught:
                await self.backend.parse(link)
        self.assertIs(caught.exception, metadata_error)
        self.assertIs(caught.exception.__cause__, cause)
        self.assertEqual(caught.exception.media_stage, "metadata")
        async def download():
            raise metadata_error
        with self.assertRaises(httpx.ReadTimeout) as caught:
            await self.backend._path(download(), 1)
        self.assertIs(caught.exception, metadata_error)
        self.assertIs(caught.exception.__cause__, cause)
        self.assertEqual(caught.exception.media_stage, "download")
        with self.assertRaises(FileNotFoundError) as caught:
            await self.backend._path(asyncio.sleep(0, result=self.root / "missing.jpg"), 1)
        self.assertEqual(caught.exception.media_stage, "file")

    async def test_no_framework_renderer_imports_and_pure_cleanup_close(self):
        from botparser import MediaService
        service = MediaService(MediaConfig(cache_dir=self.root))
        await service.cleanup()
        await service.aclose()
        for prefix in ("astrbot", "nonebot", "playwright", "jinja2", "botparser._vendor.parser_lite.render", "botparser._vendor.parser_lite.utils.browser"):
            self.assertFalse(any(name == prefix or name.startswith(prefix + ".") for name in sys.modules), prefix)
        self.assertEqual(logging.getLogger("botparser").handlers, [])


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_m3u8_remux_uses_shared_cancellable_ffmpeg(self):
        with tempfile.TemporaryDirectory() as directory:
            source = AsyncPath(directory) / "in.ts"
            target = AsyncPath(directory) / "out.mp4"
            await source.write_bytes(b"ts")
            with patch.object(FFmpeg, "remux_to_mp4", new=AsyncMock()) as remux:
                await DOWNLOADER._remux_to_mp4(source, target)
            remux.assert_awaited_once_with(source, target)
            self.assertFalse(await source.exists())

    async def test_real_stream_size_limit_and_cancel_cleanup(self):
        class Bytes(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * (1024 * 1024 + 1)

        @asynccontextmanager
        async def stream(*args, **kwargs):
            # A lying Content-Length must not bypass the actual byte limit.
            yield UniResponse(httpx.Response(200, headers={"content-length": "1"}, stream=Bytes(), request=httpx.Request("GET", "https://example.invalid")))

        with tempfile.TemporaryDirectory() as directory, config_scope(Config(base_dir=Path(directory), plite_max_size=1, plite_max_retries=0)):
            with patch.object(DOWNLOADER.client, "stream", new=stream):
                with self.assertRaises(SizeLimitException):
                    await DOWNLOADER.streamd(url="https://example.invalid/v", file_name="v.mp4")
            self.assertFalse(list(Path(directory).rglob("*.part")))
            started = asyncio.Event()
            async def slow(**kwargs):
                await kwargs["file_path"].write_bytes(b"partial")
                started.set()
                await asyncio.sleep(30)
            with patch.object(DOWNLOADER, "_StreamDownloader__download_once", side_effect=slow):
                task = asyncio.ensure_future(DOWNLOADER.streamd(url="https://example.invalid/v", file_name="v.mp4"))
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(list(Path(directory).rglob("*.part")))
            self.assertFalse(DOWNLOADER._active_downloads)

    async def test_no_progress_deadline(self):
        class Stalled(httpx.AsyncByteStream):
            async def __aiter__(self):
                await asyncio.sleep(30)
                yield b"unreachable"
        response = UniResponse(httpx.Response(200, stream=Stalled()))
        with config_scope(Config(no_progress_timeout=0.01)):
            with self.assertRaises(RetryableDownloadError):
                await anext(response.aiter_bytes())

    async def test_retry_budget_and_cancel_removes_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config(base_dir=Path(directory), plite_max_retries=1)
            async def fail(**kwargs):
                await kwargs["file_path"].write_bytes(b"partial")
                raise RetryableDownloadError("synthetic")
            with config_scope(cfg), patch.object(DOWNLOADER, "_StreamDownloader__download_once", side_effect=fail) as call, patch("botparser._vendor.parser_lite.download.asyncio.sleep", new=AsyncMock()):
                with self.assertRaises(Exception):
                    await DOWNLOADER.streamd(url="https://example.invalid/media?signature=SECRET", file_name="test.mp4")
                self.assertEqual(call.await_count, 2)
                self.assertFalse(list(Path(directory).rglob("*.part")))

    async def test_dash_parallel_and_failure_cancels_sibling(self):
        with tempfile.TemporaryDirectory() as directory, config_scope(Config(base_dir=Path(directory))):
            started = set()
            ready = asyncio.Event()
            async def transfer(**kwargs):
                started.add(kwargs["url"])
                if len(started) == 2:
                    ready.set()
                await ready.wait()
                return AsyncPath(directory) / "stream"
            with patch.object(DOWNLOADER, "download_video", side_effect=transfer), patch.object(DOWNLOADER, "download_audio", side_effect=transfer), patch.object(FFmpeg, "merge_av", new=AsyncMock(return_value="merged")):
                self.assertEqual(await asyncio.wait_for(DOWNLOADER.download_av_and_merge("v", "a", "out"), 1), "merged")
            cancelled = asyncio.Event()
            async def audio(**kwargs):
                try:
                    ready.set()
                    await asyncio.sleep(30)
                finally:
                    cancelled.set()
            async def video(**kwargs):
                await ready.wait()
                raise OSError("disk")
            ready.clear()
            with patch.object(DOWNLOADER, "download_video", side_effect=video), patch.object(DOWNLOADER, "download_audio", side_effect=audio):
                with self.assertRaises(OSError):
                    await DOWNLOADER.download_av_and_merge("v", "a", "out")
            self.assertTrue(cancelled.is_set())

    async def test_http_status_classification_and_tls_default(self):
        for status in (403, 404, 429, 500):
            response = UniResponse(httpx.Response(status, request=httpx.Request("GET", "https://example.invalid/?token=SECRET")))
            with self.assertRaises(RetryableDownloadError if status in (429, 500) else HTTPStatusError) as caught:
                response.raise_for_status()
            self.assertNotIn("SECRET", str(caught.exception))
        from botparser._vendor.parser_lite.download.client import UniHttpClient
        with patch("botparser._vendor.parser_lite.download.client.AsyncClient") as hx, patch("botparser._vendor.parser_lite.download.client.AsyncSession") as curl:
            UniHttpClient(httpx.Timeout(1))
        self.assertIs(hx.call_args.kwargs["verify"], True)
        self.assertIs(curl.call_args.kwargs["verify"], True)

    async def test_ffmpeg_cancellation_kills_and_waits(self):
        process = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=[asyncio.CancelledError(), (b"", b"")]))
        process.kill = lambda: setattr(process, "returncode", -1)
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            with self.assertRaises(asyncio.CancelledError):
                await FFmpeg.exec_ffmpeg(["-version"])
        self.assertEqual(process.returncode, -1)
        self.assertEqual(process.communicate.await_count, 2)

    async def test_ffmpeg_deadline_kills_and_waits(self):
        calls = 0
        async def communicate():
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.sleep(30)
            return b"", b""
        process = SimpleNamespace(returncode=None, communicate=communicate)
        process.kill = lambda: setattr(process, "returncode", -1)
        with config_scope(Config(ffmpeg_timeout=0.01)), patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            with self.assertRaises(TimeoutError):
                await FFmpeg.exec_probe(["-version"])
        self.assertEqual(calls, 2)
        self.assertEqual(process.returncode, -1)

    async def test_ffmpeg_merge_uses_stream_copy(self):
        with tempfile.TemporaryDirectory() as directory, config_scope(Config(base_dir=Path(directory))):
            video = AsyncPath(directory) / "v.m4s"
            audio = AsyncPath(directory) / "a.m4s"
            await video.write_bytes(b"v")
            await audio.write_bytes(b"a")
            async def create_output(cmd):
                await AsyncPath(cmd[-1]).write_bytes(b"merged")
            with patch.object(FFmpeg, "exec_ffmpeg", new=AsyncMock(side_effect=create_output)) as run:
                await FFmpeg.merge_av(video, audio)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
            self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
