"""Deck drafts written by Claude: a deck to create in Mythic Tools, or the working copy of a deck that is in Mythic.

Mythic Tools is the source of truth (the user's choice, 2026-12-13): a Mythic deck has at most one draft, which
takes the deck's list whenever the deck changed in Mythic, and goes away with the deck (see MythicOps)."""

from __future__ import annotations

import hashlib
import json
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
    for r in conn.execute("SELECT id, name, commander, decklist, notes, updated_at, mythic_url FROM drafts "
                          "ORDER BY updated_at DESC"):
        out.append({"id": r["id"], "name": r["name"], "commander": r["commander"], "notes": r["notes"],
                    "updated_at": r["updated_at"], "card_count": _count(r["decklist"]),
                    "in_mythic": r["mythic_url"]})
    return out


def delete(conn: sqlite3.Connection, draft_id: int) -> bool:
    return conn.execute("DELETE FROM drafts WHERE id = ?", (draft_id,)).rowcount > 0


def link(conn: sqlite3.Connection, draft_id: int, url: str) -> list[int]:
    """This draft is now the one of the Mythic deck at `url`: other drafts of that deck (older versions of it) are
    folded into it (their notes added to its notes when they say something else) and deleted. Returns their ids.
    The next sync of the deck aligns the draft with Mythic (see follow_mythic)."""
    url = url.rstrip("/")
    conn.execute("UPDATE drafts SET mythic_url = ?, mythic_fp = NULL WHERE id = ?", (url, draft_id))
    others = conn.execute("SELECT id, notes FROM drafts WHERE mythic_url = ? AND id != ? ORDER BY updated_at DESC",
                          (url, draft_id)).fetchall()
    if not others:
        return []
    notes = conn.execute("SELECT notes FROM drafts WHERE id = ?", (draft_id,)).fetchone()["notes"] or ""
    for other in others:
        extra = (other["notes"] or "").strip()
        if extra and extra not in notes:
            notes = f"{notes.rstrip()}\n\n{extra}" if notes.strip() else extra
    conn.execute("UPDATE drafts SET notes = ? WHERE id = ?", (notes or None, draft_id))
    conn.execute(f"DELETE FROM drafts WHERE id IN ({', '.join('?' * len(others))})", [o["id"] for o in others])
    return [o["id"] for o in others]


def follow_mythic(conn: sqlite3.Connection, source_id: int) -> list[int]:
    """After a sync of a deck: its draft takes the deck's list from Mythic Tools whenever the deck changed in Mythic
    since the draft last saw it (a change made by hand in Mythic wins; a change saved in the draft and not sent
    yet, Mythic untouched, is kept). The draft's previous list stays as a version. Returns the drafts rewritten."""
    src = conn.execute("SELECT url, kind FROM sources WHERE id = ?", (source_id,)).fetchone()
    if not src or src["kind"] != "deck":
        return []
    url = src["url"].rstrip("/")
    linked = conn.execute("SELECT * FROM drafts WHERE mythic_url = ? ORDER BY updated_at DESC", (url,)).fetchall()
    if not linked:
        return []
    if len(linked) > 1:  # left by older versions: one draft per deck, the latest one, with the others' notes
        link(conn, linked[0]["id"], url)
        linked = conn.execute("SELECT * FROM drafts WHERE mythic_url = ?", (url,)).fetchall()
    rows = conn.execute("SELECT e.board, c.name, SUM(e.quantity) AS q FROM entries e "
                        "JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.source_id = ? "
                        "GROUP BY e.board, c.name", (source_id,)).fetchall()
    mythic = {(r["board"], r["name"]): int(r["q"]) for r in rows if r["q"]}
    if not mythic:  # an empty read never wipes a draft (a deck deleted in Mythic is the discovery's business)
        return []
    fp = hashlib.sha1(json.dumps(sorted(f"{b}|{n}|{q}" for (b, n), q in mythic.items())).encode()).hexdigest()
    rewritten = []
    for d in linked:
        if d["mythic_fp"] == fp:
            continue  # Mythic unchanged since the draft last saw it
        if _key(_draft_counts(d["decklist"], d["commander"])) != _key(mythic):
            commanders = [n for (b, n) in mythic if b == "commander"]
            commander = commanders[0] if len(commanders) == 1 else d["commander"]
            conn.execute("INSERT INTO draft_versions (draft_id, decklist, notes, created_at) VALUES (?, ?, ?, ?)",
                         (d["id"], d["decklist"], d["notes"], d["updated_at"]))
            conn.execute("UPDATE drafts SET decklist = ?, commander = ?, mythic_fp = ?, updated_at = ? WHERE id = ?",
                         (_text(mythic), commander, fp, utcnow(), d["id"]))
            rewritten.append(d["id"])
        else:
            conn.execute("UPDATE drafts SET mythic_fp = ? WHERE id = ?", (fp, d["id"]))
    return rewritten


def _draft_counts(decklist: str, commander: str | None) -> dict[tuple[str, str], int]:
    from .analysis import parse_decklist

    out: dict[tuple[str, str], int] = {}
    for qty, name, board in parse_decklist(decklist):
        out[(board, name)] = out.get((board, name), 0) + qty
    if commander and not any(b == "commander" for b, _ in out):
        for name in commander.split(" + "):
            out[("commander", name.strip())] = 1
    return out


def _key(counts: dict[tuple[str, str], int]) -> dict[tuple[str, str], int]:
    """Counts compared by front face, case ignored ("Eirdu, Carrier of Dawn" = the full double-faced name)."""
    out: dict[tuple[str, str], int] = {}
    for (board, name), qty in counts.items():
        k = (board, name.split(" // ")[0].strip().casefold())
        out[k] = out.get(k, 0) + qty
    return out


def _text(counts: dict[tuple[str, str], int]) -> str:
    parts = []
    for board, title in (("commander", "Commander"), ("main", "Deck"), ("sideboard", "Sideboard"),
                         ("maybeboard", "Maybeboard")):
        cards = sorted((n, q) for (b, n), q in counts.items() if b == board)
        if cards:
            parts.append("\n".join([title] + [f"{q} {n}" for n, q in cards]))
    return "\n\n".join(parts)


def _count(decklist: str) -> int:
    from .analysis import parse_decklist

    return sum(q for q, _, board in parse_decklist(decklist) if board in ("commander", "main"))
