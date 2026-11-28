"""App-side view of the systemd updater (scripts/update.sh).

The web app runs unprivileged: it only *reads* the status/log files written by the root update service
and drops a one-word request file ("update" or "check") that a systemd .path unit watches.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from .config import Settings

APP_ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = APP_ROOT / ".version.json"

BUSY_STATES = {"checking", "running"}


def version() -> dict[str, Any]:
    try:
        return json.loads(VERSION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"commit": "dev"}


def _paths(settings: Settings) -> tuple[Path, Path, Path]:
    d = settings.data_dir
    return d / "update-status.json", d / "update.log", d / "update-request"


def status(settings: Settings, log_lines: int = 40) -> dict[str, Any]:
    status_path, log_path, request_path = _paths(settings)
    try:
        state = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    try:
        log = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-log_lines:]
    except OSError:
        log = []
    return {
        "enabled": settings.updater == "systemd",
        "version": version(),
        "status": state,
        "pending_request": request_path.exists(),
        "log": log,
    }


def request(settings: Settings, action: Literal["update", "check"]) -> None:
    if settings.updater != "systemd":
        raise RuntimeError("Mises à jour gérées en dehors de CardBrain (Docker ou installation manuelle).")
    _, _, request_path = _paths(settings)
    tmp = request_path.with_suffix(".tmp")
    tmp.write_text(action, encoding="utf-8")
    os.replace(tmp, request_path)
