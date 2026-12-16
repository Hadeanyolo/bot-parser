"""Run from an EMPTY candidate root via python -c exec(...), passing the plugin ZIP.

Uses AstrBot's real ZIP installer and the bundled Core, with separate Core
imports forbidden. No bot platform or HTTP server is started; network is denied.
"""
import asyncio
import hashlib
import json
import importlib
import importlib.abc
import os
from pathlib import Path
import shutil
import socket
import sys
from zipfile import ZipFile

_connect = socket.socket.connect


def no_network(*args, **kwargs):
    raise AssertionError("candidate network disabled")


def guarded_connect(sock, address):
    fallback = getattr(socket, "_fallback_socketpair", None)
    if fallback is not None and sys._getframe(1).f_code is fallback.__code__:
        return _connect(sock, address)
    return no_network()


async def no_async_network(*args, **kwargs):
    no_network()


def install_network_guard():
    # Windows event loops need stdlib's private loopback socketpair, no bot TCP.
    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = no_network
    socket.create_connection = no_network
    socket.getaddrinfo = no_network
    asyncio.BaseEventLoop.create_connection = no_async_network
    asyncio.BaseEventLoop.create_datagram_endpoint = no_async_network
    os.environ["ASTRBOT_DISABLE_METRICS"] = "1"


class NoSeparateCore(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "botparser" or fullname.startswith("botparser."):
            raise ModuleNotFoundError("A separate Core must not be required", name=fullname)


def bundled_core(plugin):
    return importlib.import_module(type(plugin).__module__.rsplit(".", 1)[0] + ".botparser")


async def verify_settings_and_unload(manager, context, plugin):
    """Exercise official Dashboard routes in memory; no listening HTTP server."""
    from types import SimpleNamespace
    from unittest.mock import patch
    from urllib.parse import urljoin
    import httpx
    import jwt
    from fastapi import FastAPI
    from astrbot.api.web import json_response
    from astrbot.dashboard.api.plugins import router
    from astrbot.dashboard.responses import ApiError, error
    from astrbot.dashboard.services.plugin_page_service import PluginPageService
    core = bundled_core(plugin)
    MEDIA_TRACE_ID = importlib.import_module(core.__name__ + ".observability").MEDIA_TRACE_ID
    config_module = importlib.import_module(core.__name__ + ".astrbot_adapter.config")

    secret = "isolated-candidate-only-not-a-real-dashboard-secret-0000000000000000"
    pages = PluginPageService(manager, config={"dashboard": {"jwt_secret": secret}})
    discovered = await pages.serialize_plugin_pages(context.get_registered_star("botparser"))
    assert [view["name"] for view in discovered] == ["settings"]
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.jwt_secret = secret
    app.state.db = context._db
    app.state.core_lifecycle = SimpleNamespace(star_context=context)
    app.state.services = SimpleNamespace(plugin_pages=pages)
    @app.exception_handler(ApiError)
    async def api_error(_request, exc):
        return json_response(error(exc.message, exc.data), status_code=exc.status_code)

    headers = {"Authorization": "Bearer " + jwt.encode({"username": "offline-candidate"}, secret, algorithm="HS256")}
    status_url = "/api/v1/plugins/extensions/botparser/rendering"
    page_url = "/api/v1/plugins/botparser/views/settings"
    token = MEDIA_TRACE_ID.set("candidate-view")  # Do not log scoped asset tokens via HTTPX.
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://candidate") as client:
            for url in (status_url, page_url):
                assert (await client.get(url)).status_code == 401
                assert (await client.get(url, headers={"Authorization": "Bearer invalid"})).status_code == 401
            response = await client.get(status_url, headers=headers)
            assert response.json() == {"dependency": "missing", "version": None, "render_path": "unavailable", "cards_requested": True}
            assert response.headers["cache-control"] == "no-store"
            with patch.object(config_module, "version", return_value="0.6.0"):
                assert (await client.get(status_url, headers=headers)).json() == {
                    "dependency": "installed", "version": "0.6.0", "render_path": "unavailable", "cards_requested": True}
            assert (await client.post(status_url, headers=headers)).json()["status"] == "error"
            entry = (await client.get(page_url, headers=headers)).json()
            assert entry["status"] == "ok"
            content_url = entry["data"]["content_path"]
            html = await client.get(content_url)
            assert html.status_code == 200 and 'id="installation"' in html.text
            assert "查看镜像 / 部署安装步骤" in html.text and "--no-index" in html.text
            assert "bridge-sdk.js" in html.text
            script = await client.get(urljoin(content_url, "status.js"))
            assert script.status_code == 200 and 'bridge.apiGet("rendering")' in script.text
            assert (await client.get(page_url + "/_t/invalid/")).status_code == 401
            assert sum(api[0] == "/botparser/rendering" for api in context.registered_web_apis) == 1
            await manager.turn_off_plugin("botparser")
            assert not plugin.adapter.accepting and plugin.adapter.core._closed
            assert not any(api[0] == "/botparser/rendering" for api in context.registered_web_apis)
            assert any(api[0] == "/unrelated/probe" for api in context.registered_web_apis)
            assert (await client.get(status_url, headers=headers)).json()["status"] == "error"
            assert (await client.get(content_url)).status_code == 403
    finally:
        MEDIA_TRACE_ID.reset(token)


async def probe(artifact):
    from astrbot import __version__ as astrbot_version
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    assert "botparser" not in sys.modules
    sys.meta_path.insert(0, NoSeparateCore())
    from astrbot.core import astrbot_config, db_helper, sp
    from astrbot.core.star import Context, PluginManager
    from astrbot.core.star.star import star_map
    from astrbot.core.star.star_handler import EventType, star_handlers_registry
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
    from astrbot.api.message_components import Plain, Video
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.pipeline.process_stage.method.star_request import StarRequestSubStage
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
    from astrbot.core.pipeline.whitelist_check.stage import WhitelistCheckStage
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.dashboard.services.config_service import validate_config

    root = Path.cwd()
    assert Path(os.environ["ASTRBOT_ROOT"]).resolve() == root
    plugins = root / "data" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (root / "data" / "config").mkdir(exist_ok=True)
    with ZipFile(artifact) as archive:
        assert archive.testzip() is None
        assert "astrbot_plugin_botparser/botparser/service.py" in archive.namelist()
        assert not any(name.endswith(".whl") for name in archive.namelist())
        import yaml
        expected_version = str(yaml.safe_load(archive.read("astrbot_plugin_botparser/metadata.yaml"))["version"])
        assert archive.read("astrbot_plugin_botparser/logo.png").startswith(b"\x89PNG\r\n\x1a\n")
    await db_helper.initialize()
    await sp.initialize()
    context = Context(asyncio.Queue(), astrbot_config, db_helper, None,
                      SimpleNamespace(platform_insts=[]), None, None, None,
                      SimpleNamespace(get_conf=lambda umo: astrbot_config), None, None)
    manager = PluginManager(context, astrbot_config)
    async def unrelated():
        return {"untouched": True}
    context.register_web_api("/unrelated/probe", unrelated, ["GET"], "test isolation")
    try:
        upload = root / "upload.zip"
        shutil.copyfile(artifact, upload)
        info = await manager.install_plugin_from_file(str(upload))
        assert info["name"] == "botparser"
        module_path = "data.plugins.botparser.main"
        metadata = star_map[module_path]
        assert metadata.star_cls.adapter.accepting
        assert metadata.version == expected_version
        assert Path(metadata.logo_path).is_file()
        core = bundled_core(metadata.star_cls)
        assert Path(core.__file__).is_relative_to(plugins)
        assert "botparser" not in sys.modules
        handlers = star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent)
        handler = next(h for h in handlers if h.handler_module_path == module_path)
        assert handler.extras_configs["priority"] == 100
        assert len(handlers) == 1
        conf = metadata.config
        errors, normalized = validate_config(dict(conf), conf.schema, is_core=False)
        assert not errors, errors
        assert not conf["groups"] and not conf["private_enabled"]
        new_conf = dict(conf)
        new_conf["groups"] = [{"__template_key": "group", "group_id": "200", "enabled": True, "websites": ["x"]}]
        new_conf["cards"] = True
        new_conf["forward_sender_name"] = "Candidate forward"
        new_conf["reaction_emoji_enabled"] = True
        new_conf["reaction_emoji_id"] = "127827"
        errors, normalized = validate_config(new_conf, conf.schema, is_core=False)
        assert not errors, errors
        old = metadata.star_cls.adapter
        conf.save_config(normalized)
        ok, error = await manager.reload("botparser")
        assert ok, error
        assert old.core._closed and not old.accepting and not old.jobs
        metadata = star_map[module_path]
        plugin = metadata.star_cls
        assert plugin.adapter is not old and plugin.adapter.settings.cards
        assert len(star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent)) == 1
        assert sum(api[0] == "/botparser/rendering" for api in context.registered_web_apis) == 1
        assert next(api[1].__self__ for api in context.registered_web_apis if api[0] == "/botparser/rendering") is plugin

        # Uploading the ZIP again exercises the real hot-update/backup path.
        previous, previous_core = plugin.adapter, bundled_core(plugin)
        shutil.copyfile(artifact, upload)
        await manager.install_plugin_from_file(str(upload))
        plugin = star_map[module_path].star_cls
        core = bundled_core(plugin)
        assert previous.core._closed and not previous.accepting
        assert core is not previous_core and plugin.adapter.settings.cards
        assert plugin.adapter.settings.forward_sender_name == "Candidate forward"
        assert plugin.adapter.settings.reaction_emoji_enabled and plugin.adapter.settings.reaction_emoji_id == "127827"
        assert "botparser" not in sys.modules
        obs = importlib.import_module(core.__name__ + ".observability")
        import logging
        assert sum(type(item).__module__ == obs.__name__ for item in logging.getLogger("httpx").filters) == 1

        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.self_id = "100"
        message.group_id = "200"
        message.sender = MessageMember(user_id="300", nickname="offline")
        message.message = [Plain("https://x.com/example/status/123")]
        message.message_id = "-123"
        message.raw_message = None
        platform = PlatformMetadata(name="aiocqhttp", description="offline candidate", id="candidate")
        event = AiocqhttpMessageEvent("offline", message, platform, "200", None)
        # Guarded transport double only: real official serialization and dispatch
        # execute, but the bot has no account, connection, or network capability.
        bot = SimpleNamespace(send_group_msg=AsyncMock(return_value={"message_id": "synthetic-not-an-ack"}),
                              set_msg_emoji_like=AsyncMock(return_value={}))
        event.bot = bot
        path = plugin.adapter.settings.core.cache_dir / "candidate.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"offline synthetic video")
        plugin.adapter.core.backend.parse = AsyncMock(return_value=core.MediaBundle((core.MediaNode("video", path=path, immediate=True),)))
        handler = next(h for h in star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent) if h.handler_module_path == module_path)
        pipeline = PipelineContext(astrbot_config, manager, "candidate")
        waking = WakingCheckStage()
        await waking.initialize(pipeline)
        await waking.process(event)
        assert event.get_extra("activated_handlers") == [handler]
        assert not event.is_at_or_wake_command
        # Host admission remains in control even for a plugin-authorized link.
        blocked = AiocqhttpMessageEvent("offline", message, platform, "200", bot)
        denied_config = dict(astrbot_config)
        denied_config["platform_settings"] = dict(astrbot_config["platform_settings"],
                                                  enable_id_white_list=True, id_whitelist=["not-this-session"],
                                                  id_whitelist_log=False)
        whitelist = WhitelistCheckStage()
        await whitelist.initialize(PipelineContext(denied_config, manager, "candidate"))
        await whitelist.process(blocked)
        assert blocked.is_stopped()
        await plugin.on_message(blocked)
        assert bot.send_group_msg.await_count == 0
        bot.set_msg_emoji_like.assert_not_awaited()
        plugin.adapter.core.backend.parse.assert_not_awaited()
        # Official processing stage calls the registered listener and stops after takeover.
        stage = StarRequestSubStage()
        async for _ in stage.process(event):
            pass
        assert event.is_stopped()
        bot.send_group_msg.assert_awaited_once()
        bot.set_msg_emoji_like.assert_awaited_once_with(message_id="-123", emoji_id="127827", set=True)
        payload = bot.send_group_msg.call_args.kwargs["message"]
        assert payload == [{"type": "video", "data": {"file": path.as_uri()}}]
        assert not plugin.adapter.core.cache._holds[path] and path.exists()
        await verify_settings_and_unload(manager, context, plugin)
        import logging
        Bridge = importlib.import_module(core.__name__ + ".astrbot_adapter.logging").Bridge
        assert not any(isinstance(h, Bridge) for h in logging.getLogger("botparser").handlers)
        print(json.dumps({"astrbot": astrbot_version, "plugin": expected_version,
                          "plugin_logo": "passed",
                          "core_origin": core.__file__, "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                          "separate_core_import": "forbidden",
                          "native_zip_install": "passed", "native_zip_hot_update": "passed",
                          "plugin_load": "passed", "native_schema": "passed", "persistence_reload": "passed",
                          "registered_listener_pipeline": "passed", "official_serialization": "passed",
                          "forward_name_persistence": "passed", "reaction_dispatch": "passed",
                          "host_admission": "passed",
                          "settings_view_and_installation": "passed",
                          "settings_missing_and_simulated_installed": "passed",
                          "settings_host_authentication": "passed",
                          "settings_unload_cleanup": "passed",
                          "unload": "passed", "network": "disabled", "onebot_ack": "unobserved", "qq_delivery": "unobserved"}, ensure_ascii=False, indent=2))
    finally:
        for metadata in list(star_map.values()):
            if metadata.star_cls and hasattr(metadata.star_cls, "adapter"):
                await metadata.star_cls.terminate()
        await sp.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    install_network_guard()
    artifact = Path(sys.argv[1]).resolve(strict=True)
    if "ASTRBOT_ROOT" not in os.environ:
        raise RuntimeError("Set ASTRBOT_ROOT to a fresh isolated candidate directory")
    asyncio.run(probe(artifact))
