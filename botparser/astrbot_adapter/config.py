from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
import math

from ..config import MEDIA_PLATFORM_ORDER, MediaConfig, PlatformConfig


def boolean(value):
    if type(value) is not bool:
        raise ValueError("expected boolean")
    return value


def identity(value):
    if not isinstance(value, str) or not value or value != value.strip() or value == "*":
        raise ValueError("identity must be an explicit nonempty string")
    return value


def authorization_key(row, recipient):
    platform, bot = row.get("platform_id", ""), row.get("bot_id", "")
    # Preserve explicit scopes from older configurations; new entries need only QQ IDs.
    if (platform, bot) != ("", ""):
        platform, bot = identity(platform), identity(bot)
    return platform, bot, identity(row.get(recipient))


def websites(value):
    if not isinstance(value, list) or any(site not in MEDIA_PLATFORM_ORDER for site in value) or len(set(value)) != len(value):
        raise ValueError("invalid or duplicate websites")
    return frozenset(value)


@dataclass(frozen=True)
class Settings:
    core: MediaConfig
    triggers: dict
    prefix: str
    groups: dict
    private_enabled: bool
    users: frozenset
    cards: bool
    send_timeout_seconds: float
    forward_sender_name: str
    reaction_emoji_enabled: bool
    reaction_emoji_id: str

    @classmethod
    def load(cls, raw, root):
        triggers = raw.get("triggers", {})
        switches = {key: boolean(triggers.get(key, default)) for key, default in
                    (("at", True), ("link", True), ("reply", False), ("command", True))}
        prefix = triggers.get("prefix", "/parse")
        if not isinstance(prefix, str) or not prefix.strip() or prefix != prefix.strip():
            raise ValueError("invalid command prefix")
        groups = {}
        for row in raw.get("groups", []):
            key = authorization_key(row, "group_id")
            if key in groups:
                raise ValueError("duplicate group identity")
            groups[key] = (boolean(row.get("enabled", True)), websites(row.get("websites", list(MEDIA_PLATFORM_ORDER))))
        users = set()
        for row in raw.get("private_users", []):
            key = authorization_key(row, "user_id")
            if key in users:
                raise ValueError("duplicate private identity")
            users.add(key)
        platforms = {}
        for site in MEDIA_PLATFORM_ORDER:
            values = raw.get("websites", {}).get(site, {})
            if site != "bilibili" and "bili_quality" in values:
                raise ValueError("quality is only supported by Bilibili")
            platforms[site] = PlatformConfig(**values)
        core_values = dict(raw.get("limits", {}))
        cache_mb = core_values.pop("cache_max_mb", 1024)
        if type(cache_mb) is not int or cache_mb <= 0:
            raise ValueError("invalid cache capacity")
        send_timeout = raw.get("send_timeout_seconds", 120)
        if isinstance(send_timeout, bool) or not isinstance(send_timeout, (float, int)) or not math.isfinite(send_timeout) or send_timeout <= 0:
            raise ValueError("invalid send timeout")
        forward_name = raw.get("forward_sender_name", "BotParser")
        emoji_id = raw.get("reaction_emoji_id", "127827")
        if not isinstance(forward_name, str):
            raise ValueError("invalid forward sender name")
        if not isinstance(emoji_id, str) or not emoji_id.isascii() or not emoji_id.isdecimal():
            raise ValueError("invalid reaction emoji ID")
        core = MediaConfig(cache_dir=root.resolve(), platforms=platforms,
                           cache_max_bytes=cache_mb * 1024**2, **core_values)
        if core.residual_ttl_seconds < core.cache_ttl_seconds:
            raise ValueError("residual TTL must cover normal retention")
        return cls(core,
                   switches, prefix, groups, boolean(raw.get("private_enabled", False)),
                   frozenset(users), boolean(raw.get("cards", False)), send_timeout,
                   forward_name.strip() or "BotParser",
                   boolean(raw.get("reaction_emoji_enabled", True)), emoji_id)


def rendering_status():
    dependency = "installed"
    try:
        installed_version = version("blitz-py")
    except PackageNotFoundError:
        dependency = "missing"
        installed_version = None
    return {"dependency": dependency,
            "version": installed_version, "render_path": "unavailable"}
