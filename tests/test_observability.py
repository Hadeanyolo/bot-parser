from __future__ import annotations

import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from botparser.observability import MEDIA_TRACE_ID
from botparser.parser_lite import ParserLiteBackend


class DownloadObservationTests(unittest.IsolatedAsyncioTestCase):
    def test_httpx_filter_suppresses_only_core_context(self):
        from botparser.observability import _CoreHttpLogFilter
        record = logging.LogRecord("httpx", logging.INFO, "", 0, "https://example.invalid/?token=synthetic", (), None)
        filt = _CoreHttpLogFilter()
        self.assertTrue(filt.filter(record))
        token = MEDIA_TRACE_ID.set("trace-test")
        try:
            self.assertFalse(filt.filter(record))
        finally:
            MEDIA_TRACE_ID.reset(token)
        self.assertTrue(filt.filter(record))

    async def test_real_transfer_logs_host_role_size_speed_without_signed_url(self):
        class FakeDownloader:
            async def __download_with_retry(
                self, *, url, file_path, partial_path, headers, desc
            ):
                Path(file_path).write_bytes(b"x" * 4096)

        downloader = FakeDownloader()
        ParserLiteBackend._install_download_observer(downloader)
        method_name = "_FakeDownloader__download_with_retry"
        token = MEDIA_TRACE_ID.set("trace-test")
        try:
            with tempfile.TemporaryDirectory(
                dir=Path(__file__).resolve().parents[1]
            ) as directory:
                target = Path(directory) / "bvid_video.m4s"
                with self.assertLogs("botparser", "DEBUG") as logs:
                    await getattr(downloader, method_name)(
                        url="https://cdn.example/video.m4s?sign=do-not-log",
                        file_path=target,
                        partial_path=target.with_suffix(".part"),
                        headers={},
                        desc="bvid_video.m4s",
                    )
            record = "\n".join(logs.output)
            self.assertIn("stage=cdn_download", record)
            self.assertIn("role=video", record)
            self.assertIn("host=cdn.example", record)
            self.assertIn("bytes=4096", record)
            self.assertIn("avg_mib_s=", record)
            self.assertNotIn("sign=", record)
            self.assertNotIn("video.m4s?", record)
        finally:
            MEDIA_TRACE_ID.reset(token)

    async def test_audio_download_is_labeled_and_failure_is_reported(self):
        class FakeDownloader:
            async def __download_with_retry(
                self, *, url, file_path, partial_path, headers, desc
            ):
                raise TimeoutError

        downloader = FakeDownloader()
        ParserLiteBackend._install_download_observer(downloader)
        token = MEDIA_TRACE_ID.set("trace-test")
        try:
            with self.assertLogs("botparser", "DEBUG") as logs:
                with self.assertRaises(TimeoutError):
                    await downloader._FakeDownloader__download_with_retry(
                        url="https://cdn.example/audio.m4s?token=secret",
                        file_path="unused",
                        partial_path="unused.part",
                        headers={},
                        desc="bvid_audio.m4s",
                    )
            record = "\n".join(logs.output)
            self.assertIn("role=audio", record)
            self.assertIn("outcome=error", record)
            self.assertIn("error_type=TimeoutError", record)
            self.assertNotIn("secret", record)
        finally:
            MEDIA_TRACE_ID.reset(token)
