from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

MEDIA_PLATFORM_ORDER = ("douyin", "bilibili", "rednote", "x")
SUPPORTED_MEDIA_PLATFORMS = frozenset(MEDIA_PLATFORM_ORDER)
DEFAULT_MEDIA_PLATFORMS = SUPPORTED_MEDIA_PLATFORMS
BILI_QUALITIES = (16, 32, 64, 80, 100, 112, 116, 120, 127)


@dataclass(frozen=True, slots=True)
class PlatformConfig:
    max_size_mb: int = 150
    max_duration_seconds: int = 600
    retries: int = 2
    # Only Bilibili exposes a selectable quality in the retained implementation.
    bili_quality: int | None = None

    def __post_init__(self):
        for name in ("max_size_mb", "max_duration_seconds", "retries"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "retries" else 1):
                raise ValueError(f"invalid {name}")
        if self.retries > 5:
            raise ValueError("retries must be at most 5")
        if self.bili_quality is not None and self.bili_quality not in BILI_QUALITIES:
            raise ValueError("unsupported Bilibili quality")


@dataclass(frozen=True, slots=True)
class MediaConfig:
    cache_dir: Path
    platforms: Mapping[str, PlatformConfig] = field(default_factory=lambda: {
        name: PlatformConfig(bili_quality=80 if name == "bilibili" else None)
        for name in MEDIA_PLATFORM_ORDER
    })
    concurrency: int = 1
    queue_size: int = 2
    user_jobs_per_minute: int = 3
    global_jobs_per_minute: int = 5
    cache_ttl_seconds: int = 600
    residual_ttl_seconds: int = 3600
    cache_max_bytes: int = 1024 * 1024 * 1024
    metadata_timeout_seconds: float = 15
    download_timeout_seconds: float = 120
    no_progress_timeout_seconds: float = 30
    ffmpeg_timeout_seconds: float = 45
    total_timeout_seconds: float = 240

    def __post_init__(self):
        import math
        if not isinstance(self.cache_dir, Path) or not self.cache_dir.is_absolute():
            raise ValueError("cache_dir must be an absolute Path owned by BotParser")
        if set(self.platforms) != SUPPORTED_MEDIA_PLATFORMS:
            raise ValueError("configure exactly the four supported platforms")
        for name, value in self.platforms.items():
            if not isinstance(value, PlatformConfig):
                raise ValueError("invalid platform configuration")
            if name != "bilibili" and value.bili_quality is not None:
                raise ValueError("quality is only supported by Bilibili")
        object.__setattr__(self, "platforms", MappingProxyType(dict(self.platforms)))
        for name in self.__dataclass_fields__:
            if name in {"cache_dir", "platforms"}:
                continue
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < (0 if name == "queue_size" else 0.001):
                raise ValueError(f"invalid {name}")
        for name in ("concurrency", "queue_size", "user_jobs_per_minute", "global_jobs_per_minute", "cache_max_bytes"):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"{name} must be an integer")
