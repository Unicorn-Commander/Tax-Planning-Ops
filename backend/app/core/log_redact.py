"""TPO-LOGLEAK-1a: mask secrets in log output.

One logging.Filter, attached to handlers (not loggers) so records from child
loggers are covered too. Rules that matter:
- uvicorn.access records: redact the string ARGS in place (AccessFormatter
  unpacks the args tuple) and leave msg, the template, alone.
- every other record: render with getMessage(), redact, and only if it
  changed set msg=clean and args=None. Never redact msg while args remain.
- never raise: a logging filter must not break the request.
"""

from __future__ import annotations

import logging
import re

_NAMES = (
    r"code|state|token|access_token|id_token|refresh_token|key|api_key|"
    r"secret|password|signature"
)
_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s@]+@")
_PARAM = re.compile(
    r"(?<![A-Za-z0-9])((?:[A-Za-z0-9]+[_\-])*(?:" + _NAMES + r")|X-Amz-[\w\-]+)"
    r"=[^&\s\"'#]*",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]+")


def redact(text: str) -> str:
    text = _USERINFO.sub(r"\1***@", text)
    text = _PARAM.sub(r"\1=***", text)
    return _BEARER.sub(r"\1 ***", text)


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.name == "uvicorn.access":
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        redact(a) if isinstance(a, str) else a
                        for a in record.args
                    )
                return True
            clean = redact(record.getMessage())
            if clean != record.getMessage():
                record.msg = clean
                record.args = None
        except Exception:  # noqa: S110 - a filter must never raise
            pass
        return True


def attach_redaction(*loggers: logging.Logger) -> None:
    """Add one RedactionFilter to every handler of the given loggers (idempotent)."""
    for lg in loggers:
        for h in lg.handlers:
            if not any(isinstance(f, RedactionFilter) for f in h.filters):
                h.addFilter(RedactionFilter())
