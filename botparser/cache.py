from collections import Counter
import errno
import os
from pathlib import Path
import shutil
import threading
import time


class SharedMediaCache:
    """Own only this directory; leases outrank TTL and capacity eviction."""

    def __init__(self, root: Path, *, max_bytes: int, residual_ttl: float):
        self.root = root.resolve()
        self.max_bytes = max_bytes
        self.residual_ttl = residual_ttl
        self._deadlines = {}
        self._holds = Counter()
        self._writers = 0
        self._reserved_bytes = 0
        self._lock = threading.RLock()

    def _owned(self, path: Path) -> Path:
        resolved = path.resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise ValueError("media escaped BotParser cache")
        return resolved

    def begin_write(self, required_bytes=0):
        with self._lock:
            if required_bytes:
                self.root.mkdir(parents=True, exist_ok=True)
                self.cleanup_sync()
                self.reserve_space(required_bytes)
            self._writers += 1

    def reserve_space(self, required_bytes, *, replacing=0):
        with self._lock:
            used = sum(path.stat().st_size for path in self._files())
            needed = self._reserved_bytes - replacing + required_bytes
            if used + needed > self.max_bytes:
                raise OSError(errno.ENOSPC, "BotParser cache capacity exhausted")
            if shutil.disk_usage(self.root).free < needed + 64 * 1024 * 1024:
                raise OSError(errno.ENOSPC, "BotParser disk headroom exhausted")
            self._reserved_bytes = needed

    def end_write(self, required_bytes=0):
        with self._lock:
            self._writers -= 1
            self._reserved_bytes -= required_bytes

    def _files(self):
        for directory, dirs, names in os.walk(self.root, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(directory) / name).is_symlink()
                       and (Path(directory) / name).resolve().is_relative_to(self.root)]
            for name in names:
                path = Path(directory) / name
                if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(self.root):
                    yield path

    def hold(self, paths):
        owned = tuple(self._owned(p) for p in paths)
        with self._lock:
            self._holds.update(owned)
        return owned

    def release(self, paths, ttl_seconds):
        with self._lock:
            self.retain(paths, ttl_seconds)
            self._holds.subtract(paths)
            self._holds += Counter()

    def retain(self, paths, ttl_seconds):
        with self._lock:
            deadline = time.time() + ttl_seconds
            for path in paths:
                owned = self._owned(path)
                self._deadlines[owned] = max(self._deadlines.get(owned, 0), deadline)

    def cleanup_sync(self):
        with self._lock:
            if self._writers or not self.root.exists():
                return
            now = time.time()
            files = []
            protected_bytes = 0
            for path in self._files():
                try:
                    owned = self._owned(path)
                    stat = path.stat()
                except (OSError, ValueError):
                    continue
                deadline = self._deadlines.get(owned)
                if self._holds[owned] or (deadline is not None and deadline > now):
                    protected_bytes += stat.st_size
                    continue
                expired = deadline <= now if deadline is not None else now - stat.st_mtime >= self.residual_ttl
                if expired:
                    self._unlink(path)
                else:
                    files.append((stat.st_mtime, stat.st_size, path))
            # Protected bytes still count, but protected files are never evicted.
            total = protected_bytes + sum(size for _, size, _ in files)
            for _, size, path in sorted(files):
                if total <= self.max_bytes:
                    break
                if self._unlink(path):
                    total -= size
            for path in list(self._deadlines):
                if not path.exists():
                    self._deadlines.pop(path, None)

    def _unlink(self, path):
        try:
            path.unlink()
        except OSError:
            return False
        self._deadlines.pop(path.resolve(), None)
        return True

    async def cleanup(self):
        import asyncio
        await asyncio.to_thread(self.cleanup_sync)
