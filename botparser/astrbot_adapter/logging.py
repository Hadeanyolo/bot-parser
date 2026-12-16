import logging
import re

from ..observability import MEDIA_TRACE_ID


class Bridge(logging.Handler):
    def __init__(self, target):
        super().__init__()
        self.target = target
        self.users = 1

    def emit(self, record):
        message = record.getMessage()
        if record.name == "botparser.vendor" or not message.startswith("media_perf "):
            message = "media_perf stage=vendor outcome=diagnostic_payload_suppressed"
        else:
            # Only bounded metric tokens survive; never forward exceptions or payloads.
            allowed = {"trace", "stage", "platform", "outcome", "elapsed_ms", "error_type", "status_code", "id", "role", "started_at", "bytes", "avg_mib_s", "final_bytes", "input_bytes", "attempt", "observer"}
            fields = []
            for field in message.split()[1:]:
                key, sep, value = field.partition("=")
                if sep and key in allowed and re.fullmatch(r"[A-Za-z0-9_.:+-]{1,80}", value):
                    fields.append(field)
            message = "media_perf " + " ".join(fields)
        if "trace=" not in message:
            message += f" trace={MEDIA_TRACE_ID.get() or 'none'}"
        self.target.log(record.levelno, message)


def attach(target):
    source = logging.getLogger("botparser")
    for handler in source.handlers:
        if isinstance(handler, Bridge):
            handler.users += 1
            return handler
    bridge = Bridge(target)
    bridge.previous = source.level, source.propagate
    source.addHandler(bridge)
    source.setLevel(logging.DEBUG)
    source.propagate = False
    return bridge


def detach(bridge):
    bridge.users -= 1
    if bridge.users == 0:
        source = logging.getLogger("botparser")
        source.removeHandler(bridge)
        source.setLevel(bridge.previous[0])
        source.propagate = bridge.previous[1]
        bridge.close()
