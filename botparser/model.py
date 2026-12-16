from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class MediaNode:
    kind: str
    text: str = ""
    path: Path | None = None
    immediate: bool = False

    def __post_init__(self) -> None:
        if self.kind not in {"text", "image", "video", "audio"}:
            raise ValueError("unsupported media node")
        if self.kind == "text" and (not self.text or self.path is not None):
            raise ValueError("invalid text node")
        if self.kind != "text" and (self.path is None or self.text):
            raise ValueError("invalid file node")
        if self.immediate and self.kind not in {"video", "audio"}:
            raise ValueError("only audio/video can be immediate")


@dataclass(frozen=True, slots=True)
class MediaBundle:
    nodes: tuple[MediaNode, ...]

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(node.path for node in self.nodes if node.path is not None)
