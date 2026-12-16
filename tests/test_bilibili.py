"""Synthetic Bilibili redirects and anonymous API requests; no live credentials."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from botparser import MediaConfig, MediaService
from botparser._vendor.parser_lite.download import DOWNLOADER
from botparser._vendor.parser_lite.exception import ParseException
from botparser._vendor.parser_lite.parsers.bilibili import BilibiliParser
from botparser._vendor.parser_lite.utils.bilibili import client, sign
from botparser._vendor.parser_lite.utils.bilibili.credential import Credential
from botparser._vendor.parser_lite.utils.bilibili.video import Video

BVID = "BV1xx411c7mD"
SHORT = "https://b23.tv/synthetic"
TARGET = f"https://www.bilibili.com/video/{BVID}?p=2"


class BilibiliTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = MediaService(MediaConfig(cache_dir=Path(self.temp.name)))

    async def asyncTearDown(self):
        await self.service.aclose()
        self.temp.cleanup()

    async def test_short_link_uses_location_without_requesting_blocked_video_page(self):
        calls = []
        async def respond(request):
            calls.append(str(request.url))
            return httpx.Response(302, headers={"location": TARGET}) if request.url.host == "b23.tv" else httpx.Response(412)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as transport:
            with patch.object(DOWNLOADER.client, "_httpx", transport), patch.object(BilibiliParser, "parse_video", new=AsyncMock(return_value="video")) as parse:
                parser = BilibiliParser()
                assert await parser.parse(*parser.search_url(SHORT)) == "video"
                parse.assert_awaited_once_with(bvid=BVID, page_num=2)
        assert calls == [SHORT]

    async def test_short_link_relative_redirect_and_av_parameters(self):
        calls = []
        locations = ["/second", "https://www.bilibili.com/video/av170001?p=3"]
        async def respond(request):
            calls.append(str(request.url))
            assert len(calls) <= 2, "must not fetch the video page"
            return httpx.Response(302, headers={"location": locations[len(calls) - 1]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as transport:
            with patch.object(DOWNLOADER.client, "_httpx", transport), patch.object(BilibiliParser, "parse_video", new=AsyncMock(return_value="video")) as parse:
                parser = BilibiliParser()
                assert await parser.parse(*parser.search_url(SHORT)) == "video"
                parse.assert_awaited_once_with(avid=170001, page_num=3)
        assert len(calls) == 2

    async def test_short_link_rejects_missing_untrusted_malformed_and_loop_targets(self):
        targets = [None, "https://www.bilibili.com.evil.invalid/video/" + BVID,
                   "https://user:secret@www.bilibili.com/video/" + BVID,
                   "http://[", "https://www.bilibili.com:bad/video/" + BVID, SHORT]
        for target in targets:
            with self.subTest(target=target):
                calls = []
                async def respond(request):
                    calls.append(request)
                    return httpx.Response(302, headers={} if target is None else {"location": target})
                async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as transport:
                    with patch.object(DOWNLOADER.client, "_httpx", transport), patch.object(BilibiliParser, "parse_video", new=AsyncMock()) as parse:
                        parser = BilibiliParser()
                        with self.assertRaises((ParseException, httpx.InvalidURL, httpx.RemoteProtocolError, ValueError)):
                            await parser.parse(*parser.search_url(SHORT))
                        parse.assert_not_awaited()
                assert 1 <= len(calls) <= 5

    async def test_anonymous_view_nav_playurl_share_device_cookies_and_reuse_spi(self):
        calls = []
        async def respond(request):
            path = request.url.path
            calls.append(path)
            if path.endswith("/spi"):
                return httpx.Response(200, json={"code": 0, "data": {"b_3": "synthetic-3", "b_4": "synthetic-4"}})
            cookies = request.headers.get("cookie", "")
            assert cookies.count("buvid3=") == 1 and cookies.count("buvid4=") == 1
            if "SESSDATA=synthetic-session" in cookies:
                assert "buvid3=custom-3" in cookies and "buvid4=custom-4" in cookies
                assert "synthetic-3" not in cookies and "synthetic-4" not in cookies
                return httpx.Response(200, json={"code": 0, "data": {"ok": True}})
            if "buvid3=synthetic-3" not in cookies or "buvid4=synthetic-4" not in cookies:
                return httpx.Response(412)
            if path.endswith("/nav"):
                data = {"wbi_img": {"img_url": "https://example.invalid/" + "a" * 32 + ".png", "sub_url": "https://example.invalid/" + "b" * 32 + ".png"}}
            elif path.endswith("/view"):
                data = {"bvid": BVID, "pages": [{"cid": 1}]}
            else:
                data = {"dash": {"video": [], "audio": []}}
            return httpx.Response(200, json={"code": 0, "data": data})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), headers=client.HEADERS,
                                     event_hooks={"response": [client._check_status]}) as transport:
            with patch.object(client, "CLIENT", transport), patch.object(sign, "IMG_KEY", ""), patch.object(sign, "SUB_KEY", ""):
                video = Video(bvid=BVID)
                assert (await video.get_info())["bvid"] == BVID
                assert "dash" in await video.get_download_url(page_index=0)
                await Video(bvid=BVID).get_info()
                # Explicit account/device values must keep precedence over anonymous defaults.
                credential = Credential(sessdata="synthetic-session", buvid3="custom-3", buvid4="custom-4")
                assert (await Video(bvid=BVID, credential=credential).get_info())["ok"]
        assert calls.count("/x/frontend/finger/spi") == 1
        assert "/x/web-interface/nav" in calls and "/x/player/wbi/playurl" in calls
