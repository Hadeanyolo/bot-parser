import asyncio
from datetime import datetime, timezone
import errno
import json
import math
import re
import time

from aiocqhttp.exceptions import ActionFailed
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image, Node, Nodes, Plain, Record, Video
from astrbot.api.platform import MessageType
from filelock import FileLock
import httpx

from .. import MediaService, MediaTooLarge, MediaTooLong, QueueFull, RateLimited
from .._vendor.parser_lite.exception import DownloadException, ParseException
from ..observability import MEDIA_TRACE_ID, new_trace_id
from .config import Settings, rendering_status
from .logging import attach, detach
from .policy import select

_failed_cache_locks = []


def failure_stage(exc):
    if isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)) or (
            isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EIO, errno.EROFS, errno.EBADF, errno.EMFILE, errno.ENFILE, errno.ENAMETOOLONG}):
        return "file"
    for error in (exc, exc.__cause__):
        stage = getattr(error, "media_stage", None)
        if stage in ("metadata", "download", "file"):
            return stage
    return "download" if isinstance(exc, DownloadException) else "parse"


def failure_message(exc):
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "媒体存储空间不足，请稍后再试。"
    if isinstance(exc, MediaTooLarge):
        return "媒体超过大小限制。"
    if isinstance(exc, MediaTooLong):
        return "媒体超过时长限制。"
    if isinstance(exc, QueueFull):
        return "解析队列已满，请稍后再试。"
    if isinstance(exc, RateLimited):
        return "解析过于频繁，请稍后再试。"
    if isinstance(exc, FileNotFoundError):
        return "媒体文件不存在或已被移除，请重新解析。"
    if isinstance(exc, PermissionError):
        return "媒体文件读取权限不足，请联系管理员。"
    stage = failure_stage(exc)
    if stage == "file":
        return "媒体文件读写失败，请联系管理员。"
    if (getattr(getattr(exc, "response", None), "status_code", None) in (401, 403)
            or (isinstance(exc, ParseException) and str(exc) in {"X API HTTP 401", "X API HTTP 403"})):
        return "媒体平台鉴权失败，请检查登录凭据。"
    if stage == "metadata":
        return "媒体信息获取失败，请稍后再试。"
    if stage == "download":
        return "媒体下载失败，请稍后再试。"
    if isinstance(exc, TimeoutError):
        return "媒体解析超时，请稍后再试。"
    if isinstance(exc, httpx.TransportError):
        return "媒体网络请求失败，请稍后再试。"
    if isinstance(exc, ParseException):
        return "媒体信息获取失败，链接可能失效或需要登录。"
    return "媒体解析失败，请稍后再试。"


def component(node):
    if node.kind == "text":
        return Plain(node.text)
    factory = {"image": Image, "video": Video, "audio": Record}[node.kind]
    return factory.fromFileSystem(str(node.path))


def messages(bundle, bot_id, forward_sender_name="BotParser"):
    immediate, remaining = [], []
    for node in bundle.nodes:
        comp = component(node)
        if node.immediate and node.kind in ("video", "audio"):
            immediate.append(MessageChain([comp]))
        else:
            remaining.append(comp)
    if len(remaining) == 1:
        immediate.append(MessageChain(remaining))
    elif remaining:
        immediate.append(MessageChain([Nodes([Node(uin=bot_id, name=forward_sender_name, content=[comp]) for comp in remaining])]))
    return immediate


class Adapter:
    def __init__(self, config, cache_dir, logger):
        try:
            self.settings = Settings.load(config, cache_dir)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("BotParser 配置无效：检查身份重复、网站和数值；插件未启用。") from None
        self.logger = logger
        self.core = None
        self.accepting = False
        self.jobs = set()
        self.bridge = None
        self.lock = None
        self._close_task = None

    async def start(self):
        if self.core is not None or self._close_task is not None:
            raise RuntimeError("BotParser instance already started or closed")
        root = self.settings.core.cache_dir
        root.parent.mkdir(parents=True, exist_ok=True)
        lock = FileLock(root.parent / "service.lock")
        lock.acquire(timeout=0)
        self.lock = lock
        self.bridge = attach(self.logger)
        try:
            self.core = MediaService(self.settings.core)
            retention = root.parent / "retention.json"
            if retention.exists():
                for relative, deadline in json.loads(retention.read_text(encoding="utf-8")):
                    path = self.core.cache._owned(root / relative)
                    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
                        raise ValueError("invalid retention checkpoint")
                    if path.is_file() and deadline > time.time():
                        self.core.cache.retain([path], deadline - time.time())
            status = rendering_status()
            self.logger.log(30 if self.settings.cards else 20,
                            "BotParser cards_requested=%s dependency=%s render_path=%s；卡片渲染不生效，普通媒体可用。安装及镜像流程见 README。",
                            self.settings.cards, status["dependency"], status["render_path"])
            self.accepting = True
        except BaseException:
            if self.core is not None and self.lock is not None:
                await self.core.aclose()
            detach(self.bridge)
            self.bridge = None
            self.lock.release()
            self.lock = None
            raise

    async def _notice(self, event, text, trace):
        try:
            async with asyncio.timeout(min(5, self.settings.send_timeout_seconds)):
                await event.send(MessageChain([Plain(text + f" [追踪 {trace}]")]))
        except Exception:
            self.logger.warning("media_perf trace=%s stage=notice outcome=unavailable", trace)

    async def _react(self, event, trace):
        message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        react = getattr(getattr(event, "bot", None), "set_msg_emoji_like", None)
        if (not callable(react) or isinstance(message_id, bool)
                or not isinstance(message_id, (str, int))
                or not re.fullmatch(r"-?[0-9]+", str(message_id)) or int(message_id) == 0):
            return
        try:
            async with asyncio.timeout(2):
                await react(message_id=message_id, emoji_id=self.settings.reaction_emoji_id, set=True)
            self.logger.debug("media_perf trace=%s stage=reaction outcome=api_call_completed qq_visible=unobserved", trace)
        except Exception as exc:
            self.logger.debug("media_perf trace=%s stage=reaction outcome=unavailable error_type=%s", trace, type(exc).__name__)

    async def handle(self, event):
        received_at = getattr(event, "created_at", time.time())
        if isinstance(received_at, bool) or not isinstance(received_at, (int, float)) or not math.isfinite(received_at) or not 0 < received_at <= time.time():
            received_at = time.time()
        received = datetime.fromtimestamp(received_at, timezone.utc).isoformat(timespec="milliseconds")
        started = time.perf_counter()
        if not self.accepting or event.is_stopped():
            return
        selected = select(event, self.settings, self.core.backend)
        if selected is None:
            return
        link, user_key = selected
        event.stop_event()
        task = asyncio.current_task()
        self.jobs.add(task)
        trace = new_trace_id()
        token = MEDIA_TRACE_ID.set(trace)
        self.logger.info("media_perf trace=%s stage=receive received_at=%s outcome=accepted", trace, received)
        lease = None
        send_active = False
        retain_residual = False
        outcome = "error"
        stage = "parse"
        ack = "unobserved"
        reaction = None
        try:
            if self.settings.reaction_emoji_enabled and event.get_message_type() == MessageType.GROUP_MESSAGE:
                reaction = asyncio.create_task(self._react(event, trace))
                # Start the acknowledgment without waiting for its network response.
                await asyncio.sleep(0)
            lease = await self.core.parse(link, user_key=json.dumps(user_key), trace_id=trace)
            chains = messages(lease.bundle, event.get_self_id(), self.settings.forward_sender_name)
            stage = "send"
            for index, chain in enumerate(chains):
                call_started = time.perf_counter()
                send_active = True
                retain_residual = True
                try:
                    async with asyncio.timeout(self.settings.send_timeout_seconds):
                        await event.send(chain)
                finally:
                    self.logger.debug("media_perf trace=%s stage=send index=%d elapsed_ms=%.1f", trace, index, (time.perf_counter() - call_started) * 1000)
                send_active = False
                self.logger.info("media_perf trace=%s stage=send outcome=send_call_completed ack=unobserved qq_delivery=unobserved", trace)
            retain_residual = False
            outcome = "send_call_completed"
        except asyncio.CancelledError:
            outcome = "send_unknown" if send_active else "cancelled"
            if send_active:
                self.logger.warning("media_perf trace=%s stage=send outcome=send_unknown error_type=CancelledError", trace)
                await self._notice(event, "媒体发送结果未知，请先检查 QQ；不会自动重发。", trace)
            raise
        except Exception as exc:
            if stage == "send" and failure_stage(exc) == "file":
                stage = "file"
                outcome = "send_failed"
                text = failure_message(exc)
            elif stage == "send":
                unknown = not isinstance(exc, ActionFailed)
                if not unknown:
                    ack = "error_response"
                outcome = "send_unknown" if unknown else "send_failed"
                text = "媒体发送结果未知，请先检查 QQ；不会自动重发。" if unknown else "媒体发送失败；若已有部分消息，请先检查 QQ。不会自动重发。"
            else:
                outcome = "parse_failed"
                stage = failure_stage(exc)
                text = failure_message(exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            self.logger.warning("media_perf trace=%s stage=%s outcome=%s error_type=%s status_code=%s",
                                trace, stage, outcome, type(exc).__name__, status if type(status) is int else "unknown")
            await self._notice(event, text, trace)
        finally:
            if lease is not None:
                lease.release(self.settings.core.residual_ttl_seconds if retain_residual else None)
            if reaction is not None:
                reaction.cancel()
                await asyncio.gather(reaction, return_exceptions=True)
            self.logger.info("media_perf trace=%s stage=overall outcome=%s elapsed_ms=%.1f end_to_end_ms=%.1f ack=%s qq_delivery=unobserved", trace, outcome, (time.perf_counter() - started) * 1000, (time.time() - received_at) * 1000, ack)
            MEDIA_TRACE_ID.reset(token)
            self.jobs.discard(task)

    async def close(self):
        self.accepting = False
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._close_task)

    async def _shutdown(self):
        jobs = list(self.jobs)
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        try:
            if self.core is not None and self.lock is not None:
                try:
                    await self.core.aclose()
                finally:
                    # Hand the exact deadlines to the next instance, even if its TTL is shorter.
                    root = self.settings.core.cache_dir
                    with self.core.cache._lock:
                        retained = [(str(path.relative_to(root)), deadline) for path, deadline in self.core.cache._deadlines.items() if deadline > time.time() and path.is_file()]
                    checkpoint = root.parent / "retention.tmp"
                    try:
                        checkpoint.write_text(json.dumps(retained), encoding="utf-8")
                        checkpoint.replace(root.parent / "retention.json")
                    except OSError:
                        # Failed persistence must block reload from cleaning old send files.
                        _failed_cache_locks.append(self.lock)
                        self.lock = None
                        self.logger.error("media_perf stage=lifecycle outcome=retention_checkpoint_failed cache=locked_until_restart")
                        raise RuntimeError("BotParser 保留期限保存失败，缓存保持锁定；腾出空间后重启候选进程。") from None
        finally:
            if self.bridge is not None:
                detach(self.bridge)
                self.bridge = None
            if self.lock is not None:
                self.lock.release()
                self.lock = None
