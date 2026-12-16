from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Protocol

from .config import DEFAULT_MEDIA_PLATFORMS, SUPPORTED_MEDIA_PLATFORMS


_URL_RE = re.compile(r"https?://[^\s<>\[\]{}\"']+", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SupportedLink:
    url: str
    cache_key: str
    platform: str

    def __post_init__(self) -> None:
        if self.platform not in SUPPORTED_MEDIA_PLATFORMS:
            raise ValueError("supported link has an invalid platform")


class LinkMatcher(Protocol):
    def match_url(
        self, url: str, enabled_platforms: frozenset[str]
    ) -> SupportedLink | None: ...


def supported_links(
    text: str,
    matcher: LinkMatcher,
    enabled_platforms: Iterable[str] = DEFAULT_MEDIA_PLATFORMS,
) -> tuple[SupportedLink, ...]:
    enabled = frozenset(enabled_platforms)
    if not enabled.issubset(SUPPORTED_MEDIA_PLATFORMS):
        raise ValueError("enabled media platforms contain an unsupported platform")
    if not enabled:
        return ()
    links = []
    for found in _URL_RE.finditer(text):
        url = found.group(0).rstrip(".,;:!?，。；：！？、)")
        if matched := matcher.match_url(url, enabled):
            links.append(matched)
    return tuple(links)
