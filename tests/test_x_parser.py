"""Offline regression checks for the selectively backported X parser.

Synthetic GraphQL fixtures follow upstream 270f8e75a9ee api_txt/x schemas;
no account credentials, user transcripts, or live network are needed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from msgspec import convert

ROOT = Path(__file__).resolve().parents[1]


from botparser.config import MediaConfig
from botparser.parser_lite import MediaTooLong, ParserLiteBackend
from botparser._vendor.parser_lite import Parser, clear_result_cache
from botparser._vendor.parser_lite.data import ImageContent, VideoContent
from botparser._vendor.parser_lite.download.client import UniHttpClient, UniResponse
from botparser._vendor.parser_lite.exception import ParseException
from botparser._vendor.parser_lite.parsers.x import DOWNLOADER, XParser
from botparser._vendor.parser_lite.parsers.x.model import TweetEntry


def entry(tweet_id="123", *, wrapped=False, old_user=False):
    user = {
        "id": "synthetic", "rest_id": "42", "is_blue_verified": False,
        "core": {"name": "Example", "screen_name": "example", "created_at": ""},
        "avatar": {"image_url": "https://example.invalid/avatar_normal.png"},
    }
    if old_user:
        user["legacy"] = {"description": "old bio", "followers_count": 0}
    else:
        user["profile_bio"] = {"description": "new bio"}
    tweet = {
        "__typename": "Tweet", "rest_id": tweet_id,
        "core": {"user_results": {"result": user}}, "views": {"count": "10"},
        "legacy": {
            "bookmark_count": 1, "favorite_count": 2, "retweet_count": 3,
            "quote_count": 4, "reply_count": 5, "full_text": "hello",
            "created_at": "Fri Feb 20 16:33:16 +0000 2026", "display_text_range": [0, 5],
        },
    }
    return {"result": {"__typename": "TweetWithVisibilityResults", "tweet": tweet} if wrapped else tweet}


def raw_tweet(raw):
    return raw["result"].get("tweet", raw["result"])


def photo():
    return {"type": "photo", "media_url_https": "https://example.invalid/photo.jpg"}


def video(*, gif=False, duration=7083):
    return {
        "type": "animated_gif" if gif else "video",
        "media_url_https": "https://example.invalid/cover.jpg",
        "video_info": {
            "duration_millis": duration,
            "variants": [
                {"content_type": "application/x-mpegURL", "url": "https://example.invalid/stream.m3u8"},
                {"content_type": "video/mp4", "bitrate": 0 if gif else 432000, "url": "https://example.invalid/low.mp4"},
                *([] if gif else [{"content_type": "video/mp4", "bitrate": 1280000, "url": "https://example.invalid/high.mp4"}]),
            ],
        },
    }


def response(data, status=200):
    kwargs = {"json": data} if not isinstance(data, bytes) else {"content": data}
    return UniResponse(httpx.Response(status, request=httpx.Request("GET", "https://x.com/test"), **kwargs))


class XParserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.parser = XParser()
        self.raw = entry()
        self.client = SimpleNamespace(
            post=AsyncMock(return_value=response({"guest_token": "synthetic-guest"})),
            get=AsyncMock(side_effect=lambda *args, **kwargs: response({"data": {"tweetResult": self.raw}})),
        )
        self.client_patch = patch.object(DOWNLOADER, "client", self.client)
        self.client_patch.start()
        self.matched = Parser([XParser]).match("https://x.com/example/status/123").searched

    async def asyncTearDown(self):
        self.client_patch.stop()
        await self.parser.aclose()

    async def parse(self):
        return await self.parser._parse(self.matched)

    def collect(self, raw=None):
        return self.parser.collect_data(convert(raw or self.raw, TweetEntry))

    async def test_guest_graphql_request_and_headers_stay_local(self):
        result = await self.parse()
        self.assertEqual(result.url, "https://x.com/example/status/123")
        self.assertEqual(result.author.description, "new bio")
        self.assertEqual(result.content, ["hello"])
        for call in (self.client.post.call_args, self.client.get.call_args):
            self.assertTrue(call.kwargs["use_curl_cffi"])
            self.assertNotIn("Host", call.kwargs["headers"])
            self.assertNotIn("Cookie", call.kwargs["headers"])
        call = self.client.get.call_args
        self.assertTrue(call.args[0].endswith("/TweetResultByRestId"))
        self.assertEqual(json.loads(call.kwargs["params"]["variables"])["tweetId"], "123")
        self.assertEqual(call.kwargs["headers"]["x-guest-token"], "synthetic-guest")
        self.assertNotIn("Authorization", self.parser.headers)
        self.assertNotIn("x-guest-token", self.parser.headers)

    async def test_guest_token_reuse_and_two_hour_refresh(self):
        with patch("botparser._vendor.parser_lite.parsers.x.monotonic", return_value=100):
            await self.parse()
        with patch("botparser._vendor.parser_lite.parsers.x.monotonic", return_value=7299):
            await self.parse()
        self.assertEqual(self.client.post.await_count, 1)
        with patch("botparser._vendor.parser_lite.parsers.x.monotonic", return_value=7300):
            await self.parse()
        self.assertEqual(self.client.post.await_count, 2)

    async def test_guest_state_is_per_parser_instance(self):
        await self.parse()
        other = XParser()
        try:
            self.assertIsNone(other._guest_token)
        finally:
            await other.aclose()

    async def test_auth_failure_refreshes_once(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.parser._guest_token = "expired"
                self.parser._guest_token_created_at = float("inf")
                self.client.get.side_effect = [response({}, status), response({"data": {"tweetResult": self.raw}})]
                self.client.post.reset_mock()
                await self.parse()
                self.assertEqual(self.client.post.await_count, 1)

    async def test_repeated_auth_failure_is_bounded(self):
        self.client.get.side_effect = None
        self.client.get.return_value = response({}, 403)
        with self.assertRaisesRegex(ParseException, "HTTP 403"):
            await self.parse()
        self.assertEqual(self.client.post.await_count, 2)
        self.assertEqual(self.client.get.await_count, 2)
        self.assertIsNone(self.parser._guest_token)

    async def test_rate_limits_and_server_errors_are_not_retried_or_logged(self):
        for status in (429, 500, 404):
            with self.subTest(status=status):
                self.client.get.reset_mock()
                self.client.get.side_effect = None
                self.client.get.return_value = response({"private": "do-not-log"}, status)
                with self.assertRaisesRegex(ParseException, f"HTTP {status}") as exc:
                    await self.parse()
                self.assertNotIn("do-not-log", str(exc.exception))
                self.assertEqual(self.client.get.await_count, 1)

    async def test_activation_errors_are_controlled(self):
        for data in ({}, {"guest_token": ""}, {"guest_token": 1}, [], b"not-json"):
            with self.subTest(data=data):
                self.parser._guest_token = None
                self.client.post.return_value = response(data)
                with self.assertRaisesRegex(ParseException, "activation returned invalid"):
                    await self.parse()
        self.client.post.return_value = response({}, 429)
        with self.assertRaisesRegex(ParseException, "HTTP 429"):
            await self.parse()
        self.client.get.assert_not_awaited()

    async def test_bad_unavailable_or_wrong_post_results_are_controlled(self):
        for data in (
            b"not-json", [], {}, {"data": None}, {"errors": [{"message": "do-not-log"}]},
            {"data": {"tweetResult": {"result": {"__typename": "TweetUnavailable"}}}},
            {"data": {"tweetResult": entry("999")}},
        ):
            with self.subTest(data=data):
                self.client.get.side_effect = None
                self.client.get.return_value = response(data)
                with self.assertRaisesRegex(ParseException, "unavailable or returned invalid"):
                    await self.parse()

    def test_old_and_new_user_profiles_and_visibility_wrapper(self):
        for wrapped in (False, True):
            for old_user in (False, True):
                with self.subTest(wrapped=wrapped, old_user=old_user):
                    result = self.collect(entry(wrapped=wrapped, old_user=old_user))
                    self.assertEqual(result.author.description, "old bio" if old_user else "new bio")
                    self.assertEqual(result.author.avatar.url, "https://example.invalid/avatar_bigger.png")
        user = raw_tweet(self.raw)["core"]["user_results"]["result"]
        user["legacy"] = {"description": "stale", "followers_count": 0}
        self.assertEqual(self.collect().author.description, "new bio")

    def test_missing_or_null_view_count(self):
        for wrapped in (False, True):
            for views in (None, {}, {"count": None}):
                with self.subTest(wrapped=wrapped, views=views):
                    raw = entry(wrapped=wrapped)
                    if views is None:
                        del raw_tweet(raw)["views"]
                    else:
                        raw_tweet(raw)["views"] = views
                    self.assertEqual(self.collect(raw).stats.view_count, "-")

    def test_photos_best_mp4_gif_and_fractional_duration(self):
        raw_tweet(self.raw)["legacy"]["extended_entities"] = {"media": [photo(), video(), video(gif=True)]}
        content = self.collect().content
        self.assertIsInstance(content[1], ImageContent)
        self.assertEqual(content[1].path_task.url, "https://example.invalid/photo.jpg:orig")
        self.assertIsInstance(content[2], VideoContent)
        self.assertEqual(content[2].path_task.url, "https://example.invalid/high.mp4")
        self.assertAlmostEqual(content[2].duration, 7.083)
        self.assertIsInstance(content[3], VideoContent)
        self.assertEqual(content[3].path_task.url, "https://example.invalid/low.mp4")

    def test_quote_retweet_and_one_level_depth(self):
        for kind in ("quoted_status_result", "retweeted_status_result"):
            for wrapped in (False, True):
                with self.subTest(kind=kind, wrapped=wrapped):
                    raw = entry(wrapped=wrapped)
                    quote = entry("99", wrapped=True)
                    raw_tweet(quote)["quoted_status_result"] = entry("98")
                    raw_tweet(raw)[kind] = quote
                    result = self.collect(raw)
                    self.assertEqual(result.repost.url, "https://x.com/example/status/99")
                    self.assertIsNone(result.repost.repost)

    def test_unavailable_quote_does_not_hide_root(self):
        raw_tweet(self.raw)["quoted_status_result"] = {"result": {"__typename": "TweetUnavailable"}}
        self.assertEqual(self.collect().content, ["hello"])
        self.assertIsNone(self.collect().repost)

    def test_note_tweet_and_utf16_text_range(self):
        raw = raw_tweet(self.raw)
        raw["legacy"].update(full_text="A😀中文 https://t.co/x", display_text_range=[0, 5])
        self.assertEqual(self.collect().content, ["A😀中文"])
        raw["note_tweet"] = {"note_tweet_results": {"result": {"text": "complete long post 😀"}}}
        self.assertEqual(self.collect().content, ["complete long post 😀"])


class XCoreIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        clear_result_cache()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.client_patch = patch.object(DOWNLOADER, "client", UniHttpClient(httpx.Timeout(1)))
        self.client_patch.start()
        self.backend = ParserLiteBackend(MediaConfig(cache_dir=self.root, metadata_timeout_seconds=1))
        self.raw = entry()
        raw_tweet(self.raw)["legacy"]["extended_entities"] = {"media": [photo(), video()]}
        self.post = patch.object(DOWNLOADER.client, "post", AsyncMock(return_value=response({"guest_token": "synthetic-guest"})))
        self.get = patch.object(DOWNLOADER.client, "get", AsyncMock(side_effect=lambda *args, **kwargs: response({"data": {"tweetResult": self.raw}})))
        self.post.start()
        self.get.start()

    async def asyncTearDown(self):
        self.post.stop()
        self.get.stop()
        await self.backend.aclose()
        self.client_patch.stop()
        self.temp.cleanup()

    def link(self):
        return self.backend.match_url("https://twitter.com/example/status/123?s=20", frozenset({"x"}))

    async def test_real_backend_keeps_video_only_and_absolute_cache_paths(self):
        path = self.root / "video.mp4"
        path.write_bytes(b"synthetic-video")
        with patch.object(VideoContent, "get_path", AsyncMock(return_value=path)) as download, patch.object(ImageContent, "get_path", AsyncMock()) as image:
            result = await self.backend.parse(self.link())
        download.assert_awaited_once()
        image.assert_not_awaited()
        self.assertEqual(len(result.nodes), 1)
        self.assertEqual(result.nodes[0].kind, "video")
        self.assertEqual(result.nodes[0].path, path.resolve())
        self.assertTrue(result.nodes[0].immediate)

    async def test_real_backend_rejects_duration_before_download(self):
        raw_tweet(self.raw)["legacy"]["extended_entities"] = {"media": [video(duration=600500)]}
        with patch.object(VideoContent, "get_path", AsyncMock()) as download:
            with self.assertRaises(MediaTooLong):
                await self.backend.parse(self.link())
        download.assert_not_awaited()

    async def test_metadata_timeout_cancels_activation(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(2)
        with patch.object(DOWNLOADER.client, "post", side_effect=slow):
            with self.assertRaises(TimeoutError):
                await self.backend.parse(self.link())
