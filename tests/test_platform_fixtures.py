"""Synthetic response schemas; no real users, credentials or signed URLs."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from botparser import MediaConfig, MediaService
from botparser._vendor.parser_lite.data import VideoContent, ImageContent
from botparser._vendor.parser_lite.parsers.douyin import DouyinParser
from botparser._vendor.parser_lite.parsers.rednote import RedNoteParser
from botparser._vendor.parser_lite.parsers.bilibili import BilibiliParser
from botparser._vendor.parser_lite.utils.bilibili.video import Video
from botparser._vendor.parser_lite.download import DOWNLOADER
from botparser._vendor.parser_lite.download.client import UniResponse

from test_x_parser import entry, raw_tweet, video, response


class PlatformFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service = MediaService(MediaConfig(cache_dir=self.root, user_jobs_per_minute=50, global_jobs_per_minute=50))
        self.media = self.root / "offline.mp4"
        self.media.write_bytes(b"offline-video")
        self.download = patch.object(VideoContent, "get_path", new=AsyncMock(return_value=self.media))
        self.download.start()

    async def asyncTearDown(self):
        self.download.stop()
        await self.service.aclose()
        self.temp.cleanup()

    async def assert_video(self, url, platform):
        with self.assertLogs("botparser", level="DEBUG") as captured:
            lease = await self.service.parse(url, user_key="synthetic")
        self.assertEqual([n.kind for n in lease.bundle.nodes], ["video"])
        self.assertTrue(lease.bundle.nodes[0].immediate)
        self.assertEqual(lease.bundle.paths, (self.media.resolve(),))
        self.assertTrue(any("stage=link_parse outcome=ok" in line for line in captured.output))
        self.assertTrue(any("stage=materialize outcome=ok" in line for line in captured.output))
        self.assertTrue(any("stage=job platform=" + platform in line for line in captured.output))
        self.assertFalse(any("xsec_token" in line or "signature=" in line for line in captured.output))
        lease.release()

    async def test_douyin_response_to_bundle(self):
        data = {"aweme_detail": {
            "author": {"uid": "synthetic", "nickname": "Example", "avatar_thumb": {"url_list": ["https://example.invalid/avatar"]}, "signature": ""},
            "share_info": {"share_desc": "test", "share_desc_info": "test"},
            "statistics": {}, "create_time": 0, "share_url": "https://www.douyin.com/video/123", "region": "",
            "video": {"cover": {"url_list": ["https://example.invalid/cover"]}, "duration": 1500, "play_addr": {"uri": "synthetic"}},
        }}
        async def get(parser, url, **kwargs):
            return httpx.Response(200, json=data, request=httpx.Request("GET", url))
        with patch("httpx.AsyncClient.get", new=get):
            await self.assert_video("https://www.douyin.com/video/123", "douyin")

    async def test_rednote_existing_fixture_schema_to_bundle(self):
        # Representative RedNote INITIAL_STATE schema.
        note = {"title": "Example", "desc": "Example", "user": {"nickName": "Example", "avatar": "https://example.invalid/avatar", "userId": "synthetic"},
                "lastUpdateTime": 0, "interactInfo": {"likedCount": "0", "collectedCount": "0", "commentCount": "0", "shareCount": "0"},
                "cover": {"fileId": "synthetic"}, "video": {"capa": {"duration": 1.5}, "consumer": {"originVideoKey": "synthetic"}}}
        data = {"noteData": {"data": {"noteData": note}}}
        html = "<script>window.__INITIAL_STATE__=" + json.dumps(data) + "</script>"
        async def get(parser, url, **kwargs):
            return httpx.Response(200, text=html, request=httpx.Request("GET", url))
        with patch("httpx.AsyncClient.get", new=get):
            await self.assert_video("https://www.xiaohongshu.com/explore/abc?xsec_token=offline", "rednote")

    async def test_x_backport_response_to_bundle(self):
        raw = entry()
        raw_tweet(raw)["legacy"]["extended_entities"] = {"media": [video()]}
        with patch.object(DOWNLOADER.client, "post", new=AsyncMock(return_value=response({"guest_token": "synthetic"}))), patch.object(DOWNLOADER.client, "get", new=AsyncMock(return_value=response({"data": {"tweetResult": raw}}))):
            await self.assert_video("https://x.com/example/status/123", "x")

    async def test_bilibili_response_to_bundle(self):
        info = {"bvid": "BV1xx411c7mD", "title": "Example", "desc": "", "duration": 1, "owner": {"mid": 0, "name": "Example", "face": "https://example.invalid/avatar"},
                "stat": {name: 0 for name in ("view", "danmaku", "reply", "favorite", "coin", "share", "like")}, "pubdate": 0, "ctime": 0}
        with patch.object(Video, "get_info", new=AsyncMock(return_value=info)), patch.object(BilibiliParser, "extract_download_urls", new=AsyncMock(return_value=("https://example.invalid/v", "https://example.invalid/a"))), patch.object(BilibiliParser, "_fetch_comments", new=AsyncMock(return_value=[])):
            await self.assert_video("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili")
