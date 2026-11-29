"""App-side view of the systemd updater (scripts/update.sh).

The web app runs unprivileged: it only *reads* the status/log files written by the root update service
and drops a one-word request file ("update" or "check") that a systemd .path unit watches.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Literal

from .config import Settings

APP_ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = APP_ROOT / ".version.json"

BUSY_STATES = {"checking", "running"}
# The .path unit picks a request up within milliseconds: still there after this long, nobody is watching.
UNCLAIMED_AFTER = 60
# Between the updater deleting the request and writing its first status, the operation is in flight.
IN_FLIGHT_FOR = 120
# A busy state older than this was left by an updater that died (reboot, kill): stop showing it as busy.
# "running" covers a whole deployment (the service allows 30 min), "checking" a git fetch.
STALE_AFTER = {"checking": 10 * 60, "running": 35 * 60}


def version() -> dict[str, Any]:
    try:
        return json.loads(VERSION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"commit": "dev"}


def _paths(settings: Settings) -> tuple[Path, Path, Path]:
    d = settings.data_dir
    return d / "update-status.json", d / "update.log", d / "update-request"


def _sent_marker(settings: Settings) -> Path:
    return settings.data_dir / "update-request-sent"


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def status(settings: Settings, log_lines: int = 40) -> dict[str, Any]:
    status_path, log_path, request_path = _paths(settings)
    now = time.time()
    try:
        state = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    try:
        log = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-log_lines:]
    except OSError:
        log = []
    status_at = _mtime(status_path) or 0.0
    if state and state.get("state") in STALE_AFTER and now - status_at > STALE_AFTER[state["state"]]:
        state = {**state, "state": "interrupted",
                 "message": "La dernière opération ne s'est jamais terminée (serveur redémarré ?). Relance-la."}

    waiting_since = _mtime(request_path)
    unclaimed = waiting_since is not None and now - waiting_since > UNCLAIMED_AFTER
    # Sent from the admin but no status written since: the updater has not answered yet.
    sent_at = _mtime(_sent_marker(settings))
    in_flight = sent_at is not None and status_at < sent_at and now - sent_at < IN_FLIGHT_FOR
    return {
        "enabled": settings.updater == "systemd",
        "version": version(),
        "status": state,
        # True from the click until the updater writes its first status (the page keeps refreshing meanwhile).
        "pending_request": (waiting_since is not None and not unclaimed) or (in_flight and waiting_since is None),
        "unclaimed_request": unclaimed,
        "log": log,
    }


def request(settings: Settings, action: Literal["update", "check"]) -> None:
    if settings.updater != "systemd":
        raise RuntimeError("Mises à jour gérées en dehors de CardBrain (Docker ou installation manuelle).")
    _, _, request_path = _paths(settings)
    tmp = request_path.with_suffix(".tmp")
    tmp.write_text(action, encoding="utf-8")
    _sent_marker(settings).write_text(action, encoding="utf-8")
    os.replace(tmp, request_path)
