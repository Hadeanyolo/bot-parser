from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from contextlib import asynccontextmanager
import time
from typing import AsyncIterator


class RateLimited(Exception):
    pass


class QueueFull(Exception):
    pass


class JobGate:
    def __init__(self, *, concurrency: int, queue_size: int, user_rate: int, global_rate: int):
        self._semaphore = asyncio.Semaphore(concurrency)
        self._queue_size = queue_size
        self._queued = 0
        self._lock = asyncio.Lock()
        self._user_rate = user_rate
        self._global_rate = global_rate
        self._users: dict[str, deque[float]] = defaultdict(deque)
        self._global: deque[float] = deque()

    @staticmethod
    def _trim(bucket: deque[float], now: float) -> None:
        while bucket and now - bucket[0] >= 60:
            bucket.popleft()

    @asynccontextmanager
    async def slot(self, user_id: str) -> AsyncIterator[None]:
        queued = False
        async with self._lock:
            now = time.monotonic()
            user_bucket = self._users[user_id]
            self._trim(user_bucket, now)
            self._trim(self._global, now)
            if len(user_bucket) >= self._user_rate or len(self._global) >= self._global_rate:
                raise RateLimited
            if self._semaphore.locked():
                if self._queued >= self._queue_size:
                    raise QueueFull
                self._queued += 1
                queued = True
            user_bucket.append(now)
            self._global.append(now)
        try:
            await self._semaphore.acquire()
            if queued:
                async with self._lock:
                    self._queued -= 1
                queued = False
            try:
                yield
            finally:
                self._semaphore.release()
        finally:
            if queued:
                async with self._lock:
                    self._queued -= 1
