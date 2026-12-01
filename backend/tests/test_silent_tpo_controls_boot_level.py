"""TPO-SILENT-A-N2: the tpo_controls INFO boot line must reach stderr.

create_app() calls log_tpo_controls, an INFO record on the
"tax_planning_ops.entitlement" logger. Under plain uvicorn
(docker-entrypoint.sh) neither that logger nor root carries a handler, so
records fall through to logging.lastResort, whose level is WARNING: the boot
line was dropped in production even once the app logger level was pinned to
INFO (SB1, send-back r2). The fix attaches one stderr StreamHandler to the
"tax_planning_ops" logger when neither it nor root has a handler, once and
idempotently.

The test strips every handler from root and from "tax_planning_ops" (then
restores them), calls create_app() and reads the real stderr with capsys:
this fails on the previous head, where only the level was set and caplog's
root handler was doing all the work. No caplog, no network, no Postgres.
"""
from __future__ import annotations

import logging

import pytest

from tests.helpers.upload_harness import env


def test_create_app_emits_tpo_controls_at_default_config(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.main import create_app

    env(monkeypatch)
    create_app()

    boot = [
        record
        for record in caplog.records
        if record.name.startswith("tax_planning_ops")
        and record.getMessage().startswith("tpo_controls")
    ]
    assert boot, (
        "create_app() emitted no tpo_controls boot line: the app logger "
        "level is dropping INFO"
    )


def test_boot_line_reaches_stderr_with_no_handler_anywhere(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.main import create_app

    env(monkeypatch)
    root = logging.getLogger()
    app_logger = logging.getLogger("tax_planning_ops")
    saved_root = root.handlers[:]
    saved_app = app_logger.handlers[:]
    root.handlers.clear()
    app_logger.handlers.clear()
    try:
        create_app()
        err = capsys.readouterr().err
        assert "tpo_controls" in err, (
            "the tpo_controls boot line never reached stderr: with no "
            "handler on root or on the app logger it dies in "
            "logging.lastResort (WARNING)"
        )
        # Idempotence: a second create_app() must not stack handlers.
        create_app()
        assert len(app_logger.handlers) == 1, (
            "create_app() is not idempotent: the app logger ended up with "
            f"{len(app_logger.handlers)} handlers, expected exactly 1"
        )
    finally:
        root.handlers[:] = saved_root
        app_logger.handlers[:] = saved_app
