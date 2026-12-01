"""TPO-SILENT-A-N2: the tpo_controls INFO boot line must actually be emitted.

create_app() calls log_tpo_controls, which logs at INFO on the
"tax_planning_ops.entitlement" logger. The app runs under plain uvicorn
(docker-entrypoint.sh), whose default log config never touches the root
logger, and Python's root logger defaults to WARNING: with no level set on
the app logger the boot line was dropped. The fix pins the app logger
("tax_planning_ops") to the LOG_LEVEL setting (default INFO) in create_app.

The test uses caplog at its DEFAULT capture (no caplog.at_level): if the
level is dropping INFO the record never reaches the capture handler, so this
fails on the old code. No network, no Postgres.
"""
from __future__ import annotations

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
