"""Copies of the SQLite database in <data_dir>/backups: every day, before each new version starts, and on demand.

Each copy is a compact snapshot (VACUUM INTO, consistent while the app keeps running) without the HTTP cache of
external services, gzipped. Rotation keeps the 3 newest copies, the newest of each of the last 7 days and of each
of the last 8 weeks. To restore one: stop the service, gunzip it over cardbrain.db (drop cardbrain.db-wal and
cardbrain.db-shm), start the service again (see README).
"""

from __future__ import annotations

import gzip
import logging
import re
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KEEP_LAST = 3
KEEP_DAYS = 7
KEEP_WEEKS = 8
REASONS = {"daily": "quotidienne", "update": "avant mise à jour", "manual": "manuelle"}
NAME = re.compile(r"^cardbrain-(\d{8}-\d{6})-(daily|update|manual)(?:-[0-9a-z]+)?\.db\.gz$")
LAST_VERSION_FILE = "last-version"


def backup_dir(data_dir: Path) -> Path:
    return data_dir / "backups"


def _when(name: str) -> datetime | None:
    m = NAME.match(name)
    return datetime.strptime(m[1], "%Y%m%d-%H%M%S").replace(tzinfo=UTC) if m else None


def create(db_path: Path, data_dir: Path, reason: str = "daily", tag: str | None = None,
           now: datetime | None = None) -> Path:
    """Write a new backup, then rotate. Blocking: run it in a thread from async code."""
    if reason not in REASONS:
        raise ValueError(f"raison inconnue : {reason}")
    folder = backup_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    suffix = f"-{re.sub(r'[^0-9a-z]', '', tag.lower())[:12]}" if tag else ""
    target = folder / f"cardbrain-{stamp}-{reason}{suffix}.db.gz"
    raw = folder / f".{target.name}.tmp"
    raw.unlink(missing_ok=True)
    try:
        src = sqlite3.connect(db_path, timeout=30)
        try:
            src.execute("VACUUM INTO ?", (str(raw),))
        finally:
            src.close()
        copy = sqlite3.connect(raw)
        try:  # cached answers of Scryfall/EDHREC/Spellbook: big, and fetched again when needed
            if copy.execute("SELECT 1 FROM sqlite_master WHERE name = 'http_cache'").fetchone():
                copy.execute("DELETE FROM http_cache")
                copy.commit()
                copy.execute("VACUUM")
        finally:
            copy.close()
        part = target.with_name(target.name + ".part")
        with raw.open("rb") as fin, gzip.open(part, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
        part.replace(target)
    finally:
        raw.unlink(missing_ok=True)
    rotate(data_dir)
    log.info("database backup written: %s", target.name)
    return target


def rotate(data_dir: Path) -> list[str]:
    """Delete the copies the policy no longer keeps. Returns their names."""
    files = sorted(((when, p) for p in backup_dir(data_dir).glob("cardbrain-*.db.gz") if (when := _when(p.name))),
                   reverse=True)
    keep = {p for _, p in files[:KEEP_LAST]}
    days: dict[Any, Path] = {}
    weeks: dict[Any, Path] = {}
    for when, p in files:  # newest first: the first copy seen for a day/week is its newest
        day, week = when.date(), when.isocalendar()[:2]
        if day not in days and len(days) < KEEP_DAYS:
            days[day] = p
        if week not in weeks and len(weeks) < KEEP_WEEKS:
            weeks[week] = p
    keep |= set(days.values()) | set(weeks.values())
    removed = []
    for _, p in files:
        if p not in keep:
            p.unlink(missing_ok=True)
            removed.append(p.name)
    return removed


def list_backups(data_dir: Path) -> list[dict[str, Any]]:
    out = []
    for p in backup_dir(data_dir).glob("cardbrain-*.db.gz"):
        m = NAME.match(p.name)
        if not m:
            continue
        out.append({"name": p.name, "created_at": _when(p.name).isoformat(), "reason": REASONS[m[2]],
                    "size": p.stat().st_size})
    return sorted(out, key=lambda b: b["created_at"], reverse=True)


def path_of(data_dir: Path, name: str) -> Path | None:
    """A backup file by name, only if it is one of ours (no path tricks)."""
    if not NAME.match(name):
        return None
    path = backup_dir(data_dir) / name
    return path if path.is_file() else None


def before_new_version(db_path: Path, data_dir: Path, version: str | None) -> Path | None:
    """At startup, before migrations: back the database up when the code version changed since the last start."""
    if not version or version == "dev":
        return None
    marker = data_dir / LAST_VERSION_FILE
    previous = marker.read_text(encoding="utf-8").strip() if marker.exists() else None
    made = None
    if previous != version and db_path.exists():
        made = create(db_path, data_dir, "update", tag=previous or "avant")
    marker.write_text(version, encoding="utf-8")
    return made
