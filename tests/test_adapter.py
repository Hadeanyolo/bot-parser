"""Offline behavior against real AstrBot types; run in the isolated candidate."""
import asyncio
import errno
import json
from itertools import product
import logging
import os
from pathlib import Path
import re
import time
import shutil
import subprocess
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import pytest

pytest.importorskip("astrbot", reason="Adapter tests require an isolated AstrBot candidate")
import pytest_asyncio
from aiocqhttp.exceptions import ActionFailed, NetworkError
from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, Image, Json, Nodes, Plain, Reply, Share, Video
from astrbot.api.platform import MessageType
from astrbot.core.config import AstrBotConfig
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from filelock import Timeout

from botparser import MediaBundle, MediaNode, MediaTooLarge, MediaTooLong, QueueFull, RateLimited
from botparser.astrbot_adapter.config import Settings, rendering_status
from botparser.astrbot_adapter.logging import Bridge, attach, detach
from botparser.astrbot_adapter.policy import select
from botparser.astrbot_adapter.runtime import Adapter, failure_message, messages
from botparser.observability import MEDIA_TRACE_ID

ROOT = Path(__file__).resolve().parents[1]
URL = "https://x.com/example/status/123"
BILI = "https://www.bilibili.com/video/BV1xx411c7mD"


def config():
    return {"groups": [{"platform_id": "instance", "bot_id": "100", "group_id": "200", "enabled": True, "websites": ["x"]}],
            "limits": {"user_jobs_per_minute": 50, "global_jobs_per_minute": 50}}


class Event:
    def __init__(self, segments=None, **changes):
        self.segments = [Plain(URL)] if segments is None else segments
        self.platform = "instance"
        self.bot = "100"
        self.user = "300"
        self.group = "200"
        self.kind = MessageType.GROUP_MESSAGE
        self.stopped = False
        self.sent = []
        self.on_send = None
        self.__dict__.update(changes)

    def get_platform_name(self): return "aiocqhttp"
    def get_platform_id(self): return self.platform
    def get_self_id(self): return self.bot
    def get_sender_id(self): return self.user
    def get_group_id(self): return self.group
    def get_message_type(self): return self.kind
    def get_messages(self): return self.segments
    def is_stopped(self): return self.stopped
    def stop_event(self): self.stopped = True

    async def send(self, chain):
        self.sent.append(chain)
        if self.on_send:
            await self.on_send(chain)


@pytest_asyncio.fixture
async def adapter(tmp_path):
    instance = Adapter(config(), tmp_path / "botparser" / "media", logging.getLogger("adapter-test"))
    await instance.start()
    yield instance
    await instance.close()


def choose(adapter, event, raw=None):
    settings = Settings.load(raw, adapter.settings.core.cache_dir) if raw is not None else adapter.settings
    return select(event, settings, adapter.core.backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger,segments", [
    ("link", [Plain(URL)]), ("at", [At(qq="100"), Plain(URL)]),
    ("reply", [Reply(id="1", sender_id=100), Plain(URL)]),
    ("command", [Plain("/parse " + URL)]),
])
async def test_each_trigger_independent_and_or(adapter, trigger, segments):
    raw = config()
    raw["triggers"] = dict.fromkeys(("at", "link", "reply", "command"), False)
    assert choose(adapter, Event(segments), raw) is None
    raw["triggers"][trigger] = True
    assert choose(adapter, Event(segments), raw)
    if trigger != "link":
        assert choose(adapter, Event([Plain(URL)]), raw) is None
    if trigger == "command":
        assert choose(adapter, Event([Plain(" /parse " + URL)]), raw) is None
        raw["triggers"]["at"] = True
        assert choose(adapter, Event([At(qq="100"), Plain("other " + URL)]), raw)


@pytest.mark.asyncio
async def test_card_duplicates_reply_and_untrusted_boundaries(adapter):
    card = Json({"meta": {"news": {"jumpUrl": URL, "url": URL, "title": BILI}, "ignored": {"url": BILI}}, "url": BILI})
    assert choose(adapter, Event([card]))
    assert choose(adapter, Event([card, Plain(URL)])) is None
    assert choose(adapter, Event([card, card])) is None
    assert choose(adapter, Event([Share(url=URL, title="share")]))
    assert choose(adapter, Event([Plain(URL + " " + URL)])) is None
    assert choose(adapter, Event([Plain(URL + " " + BILI)])) is None
    assert choose(adapter, Event([Plain(BILI)])) is None
    assert choose(adapter, Event([Reply(id="1", sender_id="100", chain=[Plain(BILI)]), Plain(URL)]))
    assert choose(adapter, Event([Reply(id="1", sender_id="100", message_str=URL)])) is None
    raw = config()
    raw["triggers"] = {"link": False, "at": False, "command": False, "reply": True}
    assert choose(adapter, Event([Reply(id="1"), Plain(URL)]), raw) is None
    raw["triggers"]["link"] = True
    assert choose(adapter, Event([Reply(id="1"), Plain(URL)]), raw)
    malformed = ["http://[", "https://x.com:bad/status/123", "https://user:secret@x.com/example/status/123", "https://x.com.evil.invalid/example/status/123"]
    for url in malformed:
        assert choose(adapter, Event([Plain(url), Plain(" " + URL), Json.construct(data=None), Plain.construct()]))
    assert choose(adapter, Event([Plain("hello"), Json({"meta": {"news": None}})])) is None
    assert choose(adapter, Event(segments=42)) is None
    assert choose(adapter, Event(group={})) is None


@pytest.mark.asyncio
async def test_mini_app_link_only_all_switch_combinations_and_private_authorization(adapter):
    card = Json({"app": "com.tencent.miniapp_01", "meta": {"detail_1": {"qqdocurl": URL, "url": URL}}})
    for switches in product((False, True), repeat=4):
        raw = config()
        raw["triggers"] = dict(zip(("link", "at", "reply", "command"), switches))
        event = Event([At(qq="100"), Reply(id="1", sender_id="100"), Plain("/parse "), card])
        assert bool(choose(adapter, event, raw)) == (switches == (True, False, False, False))
        # The identical switches keep their OR behavior for ordinary text.
        text_event = Event([At(qq="100"), Reply(id="1", sender_id="100"), Plain("/parse " + URL)])
        assert bool(choose(adapter, text_event, raw)) == any(switches)
    raw["triggers"] = {"link": True, "at": False, "reply": False, "command": False}
    assert choose(adapter, Event([card, Plain(BILI)]), raw) is None
    assert choose(adapter, Event([card, Plain(URL)]), raw) is None
    assert choose(adapter, Event([card, card]), raw) is None
    assert choose(adapter, Event([card], group="other"), raw) is None
    private = Event([card], group="", kind=MessageType.FRIEND_MESSAGE)
    assert choose(adapter, private, raw) is None
    raw.update(private_enabled=True, private_users=[{"user_id": "300"}])
    raw["triggers"] = dict.fromkeys(("link", "at", "reply", "command"), False)
    assert choose(adapter, private, raw)
    raw["triggers"]["at"] = True
    assert choose(adapter, Event([card, Plain(URL)]), raw) is None


@pytest.mark.asyncio
async def test_identity_isolation_private_and_group_disabled(adapter):
    for changes in ({"platform": "other"}, {"bot": "101"}, {"group": "201"}, {"kind": MessageType.OTHER_MESSAGE}):
        assert choose(adapter, Event(**changes)) is None
    raw = config()
    raw["groups"][0]["enabled"] = False
    assert choose(adapter, Event(), raw) is None
    private = Event(group="", kind=MessageType.FRIEND_MESSAGE)
    assert choose(adapter, private) is None
    raw["private_enabled"] = True
    raw["private_users"] = [{"platform_id": "instance", "bot_id": "100", "user_id": "300"}]
    raw["triggers"] = dict.fromkeys(("at", "link", "reply", "command"), False)
    assert choose(adapter, private, raw)
    for changes in ({"platform": "other"}, {"bot": "101"}, {"user": "301"}):
        assert choose(adapter, Event(group="", kind=MessageType.FRIEND_MESSAGE, **changes), raw) is None


@pytest.mark.asyncio
async def test_qq_only_rules_use_event_identity_and_keep_existing_scopes(adapter):
    raw = {"groups": [{"group_id": "200", "enabled": True, "websites": ["x"]}],
           "private_enabled": True, "private_users": [{"user_id": "300"}]}
    for platform, bot in (("instance", "100"), ("other", "101")):
        selected = choose(adapter, Event(platform=platform, bot=bot), raw)
        assert selected[1] == (platform, bot, "300")
        assert choose(adapter, Event(platform=platform, bot=bot, group="", kind=MessageType.FRIEND_MESSAGE), raw)
    assert choose(adapter, Event(group="201"), raw) is None
    assert choose(adapter, Event(group="", user="301", kind=MessageType.FRIEND_MESSAGE), raw) is None
    raw["private_enabled"] = False
    assert choose(adapter, Event(group="", kind=MessageType.FRIEND_MESSAGE), raw) is None
    # An existing scoped deny takes precedence over a new QQ-only group rule.
    raw["groups"].append(dict(config()["groups"][0], enabled=False))
    assert choose(adapter, Event(), raw) is None
    assert choose(adapter, Event(platform="other", bot="101"), raw)
    assert choose(adapter, Event(platform="other"), config()) is None


def test_qq_only_schema_save_reload_preserves_hidden_old_scope(tmp_path):
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    for section, template in (("groups", "group"), ("private_users", "user")):
        fields = schema[section]["templates"][template]["items"]
        assert fields["platform_id"]["invisible"] and fields["bot_id"]["invisible"]
    path = tmp_path / "simple.json"
    native = AstrBotConfig(str(path), schema=schema)
    native["groups"] = [{"__template_key": "group", "group_id": "200"},
                        dict(config()["groups"][0], __template_key="group")]
    native["private_enabled"] = True
    native["private_users"] = [{"__template_key": "user", "user_id": "300"}]
    native.save_config()
    loaded = AstrBotConfig(str(path), schema=schema)
    settings = Settings.load(loaded, tmp_path)
    assert ("", "", "200") in settings.groups
    assert ("instance", "100", "200") in settings.groups
    assert ("", "", "300") in settings.users
    for raw in ({"groups": [{"group_id": ""}]},
                {"private_users": [{"user_id": ""}]},
                {"groups": [{"group_id": "200"}] * 2},
                {"groups": [{"group_id": "200", "platform_id": "instance"}]}):
        with pytest.raises(ValueError):
            Settings.load(raw, tmp_path)


def test_native_schema_persistence_validation_and_render_status(tmp_path, caplog):
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    path = tmp_path / "plugin.json"
    native = AstrBotConfig(str(path), schema=schema)
    assert Settings.load(native, tmp_path).groups == {}
    assert not Settings.load(native, tmp_path).private_enabled
    native.update(config())
    native["cards"] = True
    native["forward_sender_name"] = "  自定义转载  "
    native["reaction_emoji_enabled"] = False
    native["reaction_emoji_id"] = "128077"
    native.save_config()
    loaded = AstrBotConfig(str(path), schema=schema)
    settings = Settings.load(loaded, tmp_path)
    assert settings.cards and settings.groups[("instance", "100", "200")][1] == {"x"}
    assert settings.forward_sender_name == "自定义转载"
    assert not settings.reaction_emoji_enabled and settings.reaction_emoji_id == "128077"
    old = Settings.load(config(), tmp_path)
    assert old.forward_sender_name == "BotParser" and old.reaction_emoji_enabled and old.reaction_emoji_id == "127827"
    assert Settings.load({"forward_sender_name": " "}, tmp_path).forward_sender_name == "BotParser"
    assert "bili_quality" in schema["websites"]["items"]["bilibili"]["items"]
    assert "bili_quality" not in schema["websites"]["items"]["x"]["items"]
    cases = [dict(groups=config()["groups"] * 2), dict(private_users=[{"platform_id": "i", "bot_id": "b", "user_id": "u"}] * 2),
             dict(groups=[dict(config()["groups"][0], websites=["x", "x"])]), dict(groups=[dict(config()["groups"][0], bot_id="*")]),
             dict(limits={"concurrency": True}), dict(limits={"cache_max_mb": -1}), dict(limits={"download_timeout_seconds": float("nan")}), dict(limits={"residual_ttl_seconds": 1}),
             dict(websites={"x": {"bili_quality": 80}}), dict(websites={"x": {"retries": 6}}), dict(send_timeout_seconds=0),
             dict(forward_sender_name=None), dict(reaction_emoji_enabled="yes"),
             dict(reaction_emoji_id="bad"), dict(reaction_emoji_id=""), dict(reaction_emoji_id=123)]
    for raw in cases:
        with pytest.raises(ValueError):
            Settings.load(raw, tmp_path)
    with patch("botparser.astrbot_adapter.config.version", side_effect=__import__('importlib.metadata', fromlist=['PackageNotFoundError']).PackageNotFoundError):
        assert rendering_status() == {"dependency": "missing", "version": None, "render_path": "unavailable"}
    with patch("botparser.astrbot_adapter.config.version", return_value="0.6.0"):
        assert rendering_status() == {"dependency": "installed", "version": "0.6.0", "render_path": "unavailable"}
    with patch("botparser.astrbot_adapter.config.version", return_value=None):
        assert rendering_status() == {"dependency": "installed", "version": None, "render_path": "unavailable"}


def seed(adapter, nodes=None):
    path = adapter.settings.core.cache_dir / "synthetic.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"offline")
    bundle = MediaBundle(tuple(nodes or [MediaNode("video", path=path, immediate=True)]))
    adapter.core.backend.parse = AsyncMock(return_value=bundle)
    return path


@pytest.mark.asyncio
async def test_official_components_order_and_serialization(tmp_path):
    path = tmp_path / "image and video.bin"
    path.write_bytes(b"offline")
    bundle = MediaBundle((MediaNode("text", text="caption"), MediaNode("image", path=path),
                          MediaNode("video", path=path, immediate=True), MediaNode("audio", path=path, immediate=True),
                          MediaNode("video", path=path)))
    chains = messages(bundle, "100")
    assert [c.chain[0].type.value for c in chains] == ["Video", "Record", "Nodes"]
    assert chains[0].chain[0].file == path.as_uri()
    assert chains[1].chain[0].file == path.as_uri()
    payload = await AiocqhttpMessageEvent._parse_onebot_json(chains[0])
    assert payload == [{"type": "video", "data": {"file": path.as_uri()}}]
    forward = await chains[2].chain[0].to_dict()
    assert [n["data"]["content"][0]["type"] for n in forward["messages"]] == ["text", "image", "video"]
    assert forward["messages"][1]["data"]["content"][0]["data"]["file"].startswith("base64://")
    single = messages(MediaBundle((MediaNode("image", path=path),)), "100")
    assert isinstance(single[0].chain[0], Image)
    custom = messages(bundle, "100", "自定义转载")
    forwarded = (await custom[-1].chain[0].to_dict())["messages"]
    assert all(node["data"]["nickname"] == "自定义转载" and str(node["data"]["user_id"]) == "100" for node in forwarded)
    assert [node["data"]["content"] for node in forwarded] == [node["data"]["content"] for node in forward["messages"]]


@pytest.mark.asyncio
async def test_pass_through_takeover_lease_and_trace(adapter, caplog):
    path = seed(adapter)
    rejected = Event([Plain("hello")])
    await adapter.handle(rejected)
    assert not rejected.stopped and not rejected.sent
    adapter.core.backend.parse.assert_not_awaited()
    event = Event()
    async def send(chain):
        assert event.stopped and adapter.core.cache._holds[path] == 1
        adapter.core.cache._deadlines[path] = 0
        await adapter.core.cleanup()
        assert path.exists()
    event.on_send = send
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert adapter.core.cache._holds[path] == 0
    assert adapter.core.cache._deadlines[path] > time.time()
    records = [r.getMessage() for r in caplog.records if "media_perf" in r.getMessage()]
    traces = {re.search(r"trace=(\w+)", r)[1] for r in records}
    assert len(traces) == 1
    assert any("stage=receive" in r for r in records) and any("stage=job" in r for r in records)
    assert any("stage=overall outcome=send_call_completed" in r for r in records)
    assert not any("ack=success" in r for r in records)
    assert MEDIA_TRACE_ID.get() is None


def reaction_event(segments=None, **changes):
    event = Event(segments, **changes)
    event.get_self_id = lambda: "100"
    event.bot = SimpleNamespace(set_msg_emoji_like=AsyncMock())
    event.message_obj = SimpleNamespace(message_id="-123")
    return event


@pytest.mark.asyncio
async def test_reaction_starts_before_parse_and_custom_name_reaches_forward_nodes(adapter, caplog):
    from dataclasses import replace
    adapter.settings = replace(adapter.settings, forward_sender_name="转载测试", reaction_emoji_id="128077")
    seed(adapter, [MediaNode("text", text="original author"), MediaNode("text", text="second")])
    bundle = adapter.core.backend.parse.return_value
    event = reaction_event()
    async def parse(*args, **kwargs):
        event.bot.set_msg_emoji_like.assert_awaited_once_with(message_id="-123", emoji_id="128077", set=True)
        return bundle
    adapter.core.backend.parse.side_effect = parse
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    nodes = event.sent[0].chain[0].nodes
    assert all(node.name == "转载测试" and str(node.uin) == "100" for node in nodes)
    assert "stage=reaction outcome=api_call_completed qq_visible=unobserved" in caplog.text
    assert len({re.search(r"trace=(\w+)", r.getMessage())[1] for r in caplog.records if "trace=" in r.getMessage()}) == 1
    assert not adapter.jobs


@pytest.mark.asyncio
async def test_reaction_skips_rejected_private_disabled_and_missing_ids(adapter):
    from dataclasses import replace
    seed(adapter)
    for event in (reaction_event([Plain("hello")]), reaction_event([Plain(URL + " " + URL)]),
                  reaction_event(group="other"), reaction_event([Plain(BILI)])):
        await adapter.handle(event)
        event.bot.set_msg_emoji_like.assert_not_awaited()
        assert not event.stopped
    adapter.settings = replace(adapter.settings, private_enabled=True, users=frozenset({("", "", "300")}))
    event = reaction_event(group="", kind=MessageType.FRIEND_MESSAGE)
    await adapter.handle(event)
    assert event.sent
    event.bot.set_msg_emoji_like.assert_not_awaited()
    for message_id in (None, "", 0, "bad", "--123"):
        event = reaction_event()
        event.message_obj.message_id = message_id
        await adapter.handle(event)
        assert event.sent
        event.bot.set_msg_emoji_like.assert_not_awaited()
    adapter.settings = replace(adapter.settings, reaction_emoji_enabled=False)
    event = reaction_event()
    await adapter.handle(event)
    assert event.sent
    event.bot.set_msg_emoji_like.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("secret"), ActionFailed({"secret": "payload"})])
async def test_reaction_failure_is_redacted_and_does_not_block_send(adapter, error, caplog):
    seed(adapter)
    event = reaction_event()
    event.bot.set_msg_emoji_like.side_effect = error
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert event.sent and "stage=overall outcome=send_call_completed" in caplog.text
    assert "stage=reaction outcome=unavailable" in caplog.text
    assert "secret" not in caplog.text and "payload" not in caplog.text
    assert event.bot.set_msg_emoji_like.await_count == 1


@pytest.mark.asyncio
async def test_reaction_real_timeout_and_finished_message_cancel_pending_task(adapter, caplog):
    seed(adapter)
    bundle = adapter.core.backend.parse.return_value
    event = reaction_event()
    finished = asyncio.Event()
    async def react(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    event.bot.set_msg_emoji_like.side_effect = react
    async def parse(*args, **kwargs):
        # The two-second reaction deadline expires independently of parsing.
        await asyncio.wait_for(finished.wait(), 3)
        return bundle
    adapter.core.backend.parse.side_effect = parse
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert event.sent and "stage=reaction outcome=unavailable error_type=TimeoutError" in caplog.text
    finished.clear()
    event = reaction_event()
    event.bot.set_msg_emoji_like.side_effect = react
    adapter.core.backend.parse.side_effect = None
    await asyncio.wait_for(adapter.handle(event), 1)
    assert finished.is_set() and event.sent and not adapter.jobs


@pytest.mark.asyncio
async def test_unload_cancels_pending_reaction_with_message_task(adapter):
    seed(adapter)
    event = reaction_event()
    finished = asyncio.Event()
    parsing = asyncio.Event()
    async def react(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    async def parse(*args, **kwargs):
        parsing.set()
        await asyncio.Event().wait()
    event.bot.set_msg_emoji_like.side_effect = react
    adapter.core.backend.parse.side_effect = parse
    task = asyncio.create_task(adapter.handle(event))
    await parsing.wait()
    await adapter.close()
    assert task.cancelled() and finished.is_set() and not adapter.jobs


@pytest.mark.asyncio
async def test_real_backend_metadata_download_and_receive_time_share_trace(adapter, caplog):
    from types import SimpleNamespace
    from botparser._vendor.parser_lite.data import ImageContent
    from botparser._vendor.parser_lite.download.task import DownloadTaskWrapper
    from botparser.observability import observe_cdn_download
    path = adapter.settings.core.cache_dir / "trace.jpg"
    async def download():
        async def transfer():
            assert MEDIA_TRACE_ID.get()
            path.write_bytes(b"x" * 2048)
            return path
        return await observe_cdn_download(url="https://cdn.invalid/image?sign=secret", role="image", file_path=path, operation=transfer())
    result = SimpleNamespace(author=SimpleNamespace(name="offline"), repost=None,
                             content=[ImageContent(DownloadTaskWrapper(download, (), {}, "offline"))])
    adapter.core.backend._metadata = AsyncMock(return_value=result)
    event = Event(created_at=time.time() - 2)
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    records = [r.getMessage() for r in caplog.records if "trace=" in r.getMessage()]
    assert len({re.search(r"trace=(\w+)", row)[1] for row in records}) == 1
    for stage in ("receive", "link_parse", "cdn_download", "materialize", "parse_total", "send", "overall"):
        assert any(f"stage={stage} " in row for row in records)
    assert "bytes=2048" in caplog.text and "avg_mib_s=" in caplog.text
    assert float(re.search(r"end_to_end_ms=([0-9.]+)", caplog.text)[1]) >= 2000
    assert "sign=secret" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error,unknown", [(TimeoutError("secret"), True), (ConnectionError("secret"), True), (NetworkError("secret"), True), (ActionFailed({"retcode": 100, "secret": "payload"}), False)])
async def test_send_failure_unknown_no_resend_and_retention(adapter, error, unknown, caplog):
    path = seed(adapter)
    event = Event()
    calls = 0
    async def send(chain):
        nonlocal calls
        calls += 1
        if isinstance(chain.chain[0], Video):
            raise error
    event.on_send = send
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert event.stopped and calls == 2
    assert adapter.core.cache._holds[path] == 0
    assert adapter.core.cache._deadlines[path] >= time.time() + adapter.settings.core.residual_ttl_seconds - 2
    assert "检查 QQ" in event.sent[-1].chain[0].text
    assert ("结果未知" in event.sent[-1].chain[0].text) == unknown
    assert "secret" not in caplog.text and "payload" not in caplog.text
    if not unknown:
        assert "ack=error_response" in caplog.text


@pytest.mark.asyncio
async def test_send_deadline_and_failed_notice_do_not_leak_or_retry(adapter, caplog):
    from dataclasses import replace
    path = seed(adapter)
    adapter.settings = replace(adapter.settings, send_timeout_seconds=0.02)
    event = Event()
    async def send(chain):
        if isinstance(chain.chain[0], Video):
            await asyncio.Event().wait()
        else:
            raise RuntimeError("cookie=secret https://secret.invalid/response")
    event.on_send = send
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert len(event.sent) == 2 and adapter.core.backend.parse.await_count == 1
    assert not adapter.core.cache._holds[path]
    assert adapter.core.cache._deadlines[path] > time.time() + 3598
    assert "send_unknown" in caplog.text and "stage=notice outcome=unavailable" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_unload_cancels_send_releases_lease_and_exclusive_cache(adapter, caplog):
    path = seed(adapter)
    updated = config()
    updated["limits"].update(cache_ttl_seconds=1, residual_ttl_seconds=1)
    other = Adapter(updated, adapter.settings.core.cache_dir, logging.getLogger("adapter-test"))
    with pytest.raises(Timeout):
        await other.start()
    event = Event()
    sending = asyncio.Event()
    async def send(chain):
        if isinstance(chain.chain[0], Video):
            sending.set()
            await asyncio.Event().wait()
    event.on_send = send
    task = asyncio.create_task(adapter.handle(event))
    await sending.wait()
    assert adapter.core.cache._holds[path] == 1
    await adapter.close()
    assert task.cancelled() and adapter.core._closed
    assert not adapter.jobs and not adapter.core.cache._holds[path]
    assert adapter.core.cache._deadlines[path] >= time.time() + 3598
    assert path.exists()
    os.utime(path, (0, 0))
    await other.start()
    try:
        await other.core.cleanup()
        assert path.exists()
    finally:
        await other.close()
    assert not any(isinstance(h, Bridge) for h in logging.getLogger("botparser").handlers)
    after = Event()
    await adapter.handle(after)
    assert not after.stopped


@pytest.mark.asyncio
async def test_unload_cancels_parse_and_parse_failure_stays_taken(adapter, caplog):
    entered = asyncio.Event()
    async def parse(*args, **kw):
        entered.set()
        await asyncio.Event().wait()
    adapter.core.backend.parse = parse
    task = asyncio.create_task(adapter.handle(Event()))
    await entered.wait()
    await adapter.close()
    assert task.cancelled() and adapter.core.cache._reserved_bytes == 0
    caplog.clear()
    fresh = Adapter(config(), adapter.settings.core.cache_dir, logging.getLogger("adapter-test"))
    await fresh.start()
    try:
        fresh.core.backend.parse = AsyncMock(side_effect=OSError(errno.ENOSPC, "https://secret.invalid/?token=secret"))
        event = Event()
        with caplog.at_level(logging.DEBUG, logger="adapter-test"):
            await fresh.handle(event)
        assert event.stopped and "空间不足" in event.sent[-1].chain[0].text
        assert "token=secret" not in caplog.text
        traces = {re.search(r"trace=(\w+)", r.getMessage())[1] for r in caplog.records if "trace=" in r.getMessage()}
        assert len(traces) == 1
    finally:
        await fresh.close()


def test_bridge_single_handler_levels_redaction_and_restore(caplog):
    source = logging.getLogger("botparser")
    before = source.level, source.propagate, list(source.handlers)
    target = logging.getLogger("adapter-test")
    first = attach(target)
    second = attach(target)
    assert first is second and sum(isinstance(h, Bridge) for h in source.handlers) == 1
    try:
        with caplog.at_level(logging.DEBUG, logger="adapter-test"):
            source.info("media_perf trace=test stage=job outcome=ok url=https://secret.invalid Cookie=private")
            source.getChild("vendor").warning("secret URL cookie response", exc_info=True)
        assert "secret" not in caplog.text and "private" not in caplog.text and "Traceback" not in caplog.text
        assert [r.levelno for r in caplog.records] == [logging.INFO, logging.WARNING]
        assert len(caplog.records) == 2
    finally:
        detach(first)
        detach(second)
    assert (source.level, source.propagate, source.handlers) == before


@pytest.mark.asyncio
async def test_checkpoint_disk_failure_keeps_cache_locked_until_restart(tmp_path, caplog):
    from botparser.astrbot_adapter.runtime import _failed_cache_locks
    root = tmp_path / "botparser" / "media"
    adapter = Adapter(config(), root, logging.getLogger("adapter-test"))
    await adapter.start()
    seed(adapter)
    await adapter.handle(Event())
    try:
        with patch.object(Path, "replace", side_effect=OSError(errno.ENOSPC, "secret")):
            with pytest.raises(RuntimeError, match="缓存保持锁定"):
                await adapter.close()
        assert adapter.core._closed and not adapter.jobs
        assert not any(isinstance(h, Bridge) for h in logging.getLogger("botparser").handlers)
        other = Adapter(config(), root, logging.getLogger("adapter-test"))
        with pytest.raises(Timeout):
            await other.start()
        assert "secret" not in caplog.text
    finally:
        # The production lock deliberately lives until exit; release this test's lock.
        _failed_cache_locks.pop().release()


@pytest.mark.parametrize("error,fragment", [(MediaTooLarge(), "大小"), (MediaTooLong(), "时长"), (QueueFull(), "队列"), (RateLimited(), "频繁"), (PermissionError(), "文件读取权限"), (TimeoutError(), "超时"), (RuntimeError("secret"), "解析失败")])
def test_safe_failure_messages(error, fragment):
    assert fragment in failure_message(error) and "secret" not in failure_message(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase,fragment,expected_stage", [
    ("metadata", "媒体信息获取失败", "metadata"),
    ("auth", "媒体平台鉴权失败", "metadata"),
    ("download", "媒体下载失败", "download"),
    ("missing", "媒体文件不存在", "file"),
    ("permission", "媒体文件读取权限不足", "file"),
    ("space", "媒体存储空间不足", "file"),
])
async def test_real_backend_failure_phase_and_safe_notice(adapter, caplog, phase, fragment, expected_stage):
    from types import SimpleNamespace
    import httpx
    from botparser._vendor.parser_lite.data import ImageContent
    from botparser._vendor.parser_lite.download.task import DownloadTaskWrapper
    error = {"metadata": httpx.ReadTimeout("https://secret.invalid/?token=secret"),
             "auth": httpx.HTTPStatusError("secret response", request=httpx.Request("GET", "https://secret.invalid"), response=httpx.Response(403)),
             "download": httpx.ReadTimeout("secret payload"),
             "missing": FileNotFoundError(errno.ENOENT, "secret path"),
             "permission": PermissionError(errno.EACCES, "secret path"),
             "space": OSError(errno.ENOSPC, "secret path")}[phase]
    cause = ValueError("secret response")
    error.__cause__ = cause
    target = adapter.settings.core.cache_dir / "missing.jpg"
    async def download():
        if phase == "download":
            raise error
        return target
    image = ImageContent(DownloadTaskWrapper(download, (), {}, "offline"))
    result = SimpleNamespace(author=SimpleNamespace(name="offline"), content=[image], repost=None)
    adapter.core.backend._metadata = AsyncMock(side_effect=error) if phase in ("metadata", "auth") else AsyncMock(return_value=result)
    original_stat = Path.stat
    def stat(path, *args, **kwargs):
        if path == target:
            raise error
        return original_stat(path, *args, **kwargs)
    event = Event()
    with patch.object(Path, "stat", stat), caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert event.stopped and len(event.sent) == 1
    assert fragment in event.sent[0].chain[0].text
    assert f"stage={expected_stage} outcome=parse_failed" in caplog.text
    assert error.__cause__ is cause
    if phase == "auth":
        assert "status_code=403" in caplog.text
    assert not adapter.core.cache._holds and adapter.core.cache._reserved_bytes == 0
    assert "secret" not in caplog.text and "secret" not in event.sent[0].chain[0].text
    traces = {re.search(r"trace=(\w+)", row.getMessage())[1] for row in caplog.records if "trace=" in row.getMessage()}
    assert len(traces) == 1


@pytest.mark.asyncio
async def test_official_send_local_file_error_is_not_unknown(adapter, caplog):
    path = seed(adapter)
    event = Event()
    async def send(chain):
        if isinstance(chain.chain[0], Video):
            raise PermissionError(errno.EACCES, "secret path")
    event.on_send = send
    with caplog.at_level(logging.DEBUG, logger="adapter-test"):
        await adapter.handle(event)
    assert "文件读取权限不足" in event.sent[-1].chain[0].text
    assert "stage=file outcome=send_failed" in caplog.text and "send_unknown" not in caplog.text
    assert not adapter.core.cache._holds[path]
    assert "secret" not in caplog.text


def test_settings_script_displays_status_and_handles_host_failure():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed to execute the shipped settings script")
    subprocess.run([node, str(ROOT / "tests/test_render_settings.cjs"), str(ROOT / "views/settings/status.js")], check=True)
