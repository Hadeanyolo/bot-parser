"""Vendor payload logging is suppressed; Core owns safe stage diagnostics."""
import logging

class ParserLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        # Upstream diagnostics can contain cookies, signed URLs and full API data.
        kwargs.pop("exc_info", None)
        return "ParserLite diagnostic (payload suppressed)", kwargs

    def log(self, level, msg, *args, **kwargs):
        super().log(level, msg, **kwargs)

    def success(self, message, *args, **kwargs):
        self.info(message, **kwargs)

logger = ParserLogger(logging.getLogger("botparser.vendor"), {})
