"""Deck drafts written by Claude, kept in CardBrain until they can be pushed to Mythic Tools."""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import utcnow


def save(conn: sqlite3.Connection, *, name: str, decklist: str, commander: str | None = None,
         notes: str | None = None, draft_id: int | None = None) -> dict[str, Any]:
    name = (name or "").strip()[:120] or "Sans titre"
    now = utcnow()
    if draft_id is not None:
        row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if not row:
            raise ValueError(f"Brouillon {draft_id} introuvable.")
        # Keep the previous list as a version so changes can be compared or undone.
        conn.execute("INSERT INTO draft_versions (draft_id, decklist, notes, created_at) VALUES (?, ?, ?, ?)",
                     (draft_id, row["decklist"], row["notes"], row["updated_at"]))
        conn.execute("UPDATE drafts SET name = ?, commander = ?, decklist = ?, notes = ?, updated_at = ? WHERE id = ?",
                     (name, commander, decklist, notes, now, draft_id))
    else:
        draft_id = conn.execute(
            "INSERT INTO drafts (name, commander, decklist, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (name, commander, decklist, notes, now, now)).lastrowid
    return get(conn, int(draft_id))


def get(conn: sqlite3.Connection, draft_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
    if not row:
        return None
    versions = conn.execute("SELECT COUNT(*) FROM draft_versions WHERE draft_id = ?", (draft_id,)).fetchone()[0]
    return {**dict(row), "previous_versions": versions,
            "card_count": _count(row["decklist"])}


def list_all(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT id, name, commander, decklist, notes, updated_at FROM drafts ORDER BY updated_at DESC"):
        out.append({"id": r["id"], "name": r["name"], "commander": r["commander"], "notes": r["notes"],
                    "updated_at": r["updated_at"],
                    "card_count": _count(r["decklist"])})
    return out


def delete(conn: sqlite3.Connection, draft_id: int) -> bool:
    return conn.execute("DELETE FROM drafts WHERE id = ?", (draft_id,)).rowcount > 0


def _count(decklist: str) -> int:
    from .analysis import parse_decklist

    return sum(q for q, _, board in parse_decklist(decklist) if board in ("commander", "main"))
