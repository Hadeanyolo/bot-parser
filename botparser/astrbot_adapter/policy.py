from astrbot.api.message_components import At, Json, Plain, Reply, Share
from astrbot.api.platform import MessageType

from ..routing import supported_links


def card_links(segment, backend):
    urls = []
    if isinstance(segment, Share):
        urls.append(getattr(segment, "url", None))
    elif isinstance(segment, Json):
        data = getattr(segment, "data", None)
        if not isinstance(data, dict):
            return ()
        meta = data.get("meta")
        if not isinstance(meta, dict):
            return ()
        # QQ's explicit news/mini-app share targets, never arbitrary card strings.
        for key in ("news", "detail_1"):
            detail = meta.get(key)
            if isinstance(detail, dict):
                urls.extend(detail.get(field) for field in ("jumpUrl", "qqdocurl", "url"))
    found = {}
    for url in urls:
        if not isinstance(url, str):
            continue
        links = supported_links(url, backend)
        for link in links:
            found[(link.platform, link.cache_key)] = link
    return tuple(found.values())


def select(event, settings, backend):
    if event.get_platform_name() != "aiocqhttp":
        return None
    platform, bot, user = event.get_platform_id(), event.get_self_id(), event.get_sender_id()
    if any(not isinstance(value, str) or not value or value == "0" for value in (platform, bot, user)):
        return None
    group = event.get_group_id()
    kind = event.get_message_type()
    if kind == MessageType.GROUP_MESSAGE:
        if not isinstance(group, str) or not group:
            return None
        enabled, sites = settings.groups.get(
            (platform, bot, group), settings.groups.get(("", "", group), (False, ()))
        )
        if not enabled:
            return None
    elif kind == MessageType.FRIEND_MESSAGE:
        if not settings.private_enabled or not {(platform, bot, user), ("", "", user)} & settings.users:
            return None
        sites = settings.core.platforms
    else:
        return None
    segments = event.get_messages() or []
    if not isinstance(segments, (list, tuple)):
        return None
    text = "".join(s.text for s in segments if isinstance(s, Plain) and isinstance(getattr(s, "text", None), str))
    if kind == MessageType.GROUP_MESSAGE:
        triggers = settings.triggers
        hit = (triggers["link"] or
               (triggers["command"] and text.startswith(settings.prefix)) or
               (triggers["at"] and any(isinstance(s, At) and str(getattr(s, "qq", "")) == bot for s in segments)) or
               (triggers["reply"] and any(isinstance(s, Reply) and str(getattr(s, "sender_id", "")) == bot for s in segments)))
        if not hit:
            return None
    links = []
    mini_app = False
    for segment in segments:
        if isinstance(segment, Plain) and isinstance(getattr(segment, "text", None), str):
            links.extend(supported_links(segment.text, backend))
        elif isinstance(segment, (Share, Json)):
            found = card_links(segment, backend)
            links.extend(found)
            if found and isinstance(segment, Json) and segment.data.get("app") == "com.tencent.miniapp_01":
                mini_app = True
    if len(links) != 1 or links[0].platform not in sites:
        return None
    if kind == MessageType.GROUP_MESSAGE and mini_app:
        triggers = settings.triggers
        if not triggers["link"] or any(triggers[key] for key in ("at", "reply", "command")):
            return None
    return links[0], (platform, bot, user)
