from pathlib import Path

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import json_response
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .botparser.astrbot_adapter.runtime import Adapter
from .botparser.astrbot_adapter.config import rendering_status


class BotParser(Star):
    def __init__(self, context: Context, config):
        super().__init__(context)
        self.adapter = Adapter(config, Path(get_astrbot_plugin_data_path()) / "botparser" / "media", self.logger)

    async def initialize(self):
        await self.adapter.start()
        self.context.register_web_api("/botparser/rendering", self.rendering_status, ["GET"], "只读渲染状态")

    async def rendering_status(self):
        return json_response({**rendering_status(), "cards_requested": self.adapter.settings.cards},
                             headers={"Cache-Control": "no-store"})

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_message(self, event: AstrMessageEvent):
        await self.adapter.handle(event)

    async def terminate(self):
        self.context.registered_web_apis[:] = [api for api in self.context.registered_web_apis if api[1] != self.rendering_status]
        await self.adapter.close()
