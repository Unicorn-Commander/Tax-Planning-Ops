"""TPO-LOGLEAK-1a: the redaction filter masks secrets without breaking logging."""

from __future__ import annotations

import io
import logging

from uvicorn.logging import AccessFormatter

from app.core.log_redact import RedactionFilter, attach_redaction, redact


def _record(name: str, msg: str, args) -> logging.LogRecord:
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, None)


def test_access_record_masks_code_and_state():
    rec = _record(
        "uvicorn.access",
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5", "GET", "/api/auth/keycloak/callback?code=abc&state=xyz", "1.1", 302),
    )
    template = rec.msg
    assert RedactionFilter().filter(rec) is True
    assert rec.msg == template  # the template is never touched
    out = AccessFormatter("%(client_addr)s - \"%(request_line)s\" %(status_code)s").format(rec)
    assert "code=***" in out and "state=***" in out
    assert "abc" not in out and "xyz" not in out


def test_token_arg_formats_without_logging_error(capsys):
    stream = io.StringIO()
    h = logging.StreamHandler(stream)
    h.setFormatter(logging.Formatter("%(message)s"))
    lg = logging.getLogger("tax_planning_ops.test_redact")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    lg.addHandler(h)
    try:
        attach_redaction(lg)
        lg.info("link ?token=%s", "abc123")
        lg.info("all good %s", "here")
    finally:
        lg.removeHandler(h)
    lines = stream.getvalue().splitlines()
    assert lines == ["link ?token=***", "all good here"]
    assert "--- Logging error ---" not in capsys.readouterr().err


def test_normal_line_unchanged():
    rec = _record("tax_planning_ops", "plan %d ready for %s", (3, "client"))
    RedactionFilter().filter(rec)
    assert rec.args == (3, "client") and rec.getMessage() == "plan 3 ready for client"


def test_userinfo_bearer_and_amz():
    assert redact("https://user:pw@example.com/x") == "https://***@example.com/x"
    assert redact("Authorization: Bearer abc.def-1") == "Authorization: Bearer ***"
    out = redact("/f?X-Amz-Signature=aa&X-Amz-Credential=bb&id_token=cc&keep=1")
    assert out == "/f?X-Amz-Signature=***&X-Amz-Credential=***&id_token=***&keep=1"


def test_filter_never_raises():
    class Boom:
        def __str__(self):
            raise RuntimeError("x")

    rec = _record("tax_planning_ops", "v %s", (Boom(),))
    assert RedactionFilter().filter(rec) is True


def test_describe_exc_hides_url_keeps_status():
    import httpx

    from app.integrations.llm import describe_exc

    req = httpx.Request("GET", "https://example.com/v1?key=SECRET1")
    err = httpx.ConnectError("boom https://example.com/v1?key=SECRET1", request=req)
    assert describe_exc(err) == "ConnectError"
    resp = httpx.Response(502, request=req)
    st = httpx.HTTPStatusError("bad https://example.com/v1?key=SECRET1", request=req, response=resp)
    assert describe_exc(st) == "HTTPStatusError status=502"
    assert describe_exc(None) == "None"


def test_app_logging_quiets_http_clients_and_attaches_filter():
    from app.core.config import get_settings
    from app.main import _configure_app_logging

    uv = logging.getLogger("uvicorn.access")
    h = logging.StreamHandler(io.StringIO())
    uv.addHandler(h)
    try:
        _configure_app_logging(get_settings())
        _configure_app_logging(get_settings())
        for n in ("httpx", "httpcore", "urllib3", "requests"):
            assert logging.getLogger(n).level == logging.WARNING
        assert sum(isinstance(f, RedactionFilter) for f in h.filters) == 1
    finally:
        uv.removeHandler(h)
