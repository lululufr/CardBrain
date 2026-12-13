"""Versions of the user's Mythic decks: what changed, when, and what the user asked for.

v5 is a deck's 5th version made through CardBrain, after the user said "oui". The version is also in the deck's name
in Mythic ("Eirdu v5", renamed with the change; v1 has no suffix, and a deck the user named "Lyra v2" starts at v2).
A change the user made by hand in Mythic, seen at a sync, is a sub-version (v5.1, v5.2…) and does not rename the
deck; the next change made through CardBrain is v6. Each version keeps the whole list, the cards that came in and
went out and, for a change made through CardBrain, the user's request and a one-line summary.

Versions are recorded from what Mythic holds (the source of truth), at the sync that follows a change: a write made
through CardBrain leaves a note (expect), which that sync turns into the version. They are keyed by the deck's link,
moved when the deck is recreated, and go away with the deck (the user's choice, 2026-12-13)."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from .db import utcnow

SUFFIX = re.compile(r"^(?P<base>.*\S)\s+v(?P<major>\d{1,4})(?:\.\d+)?$", re.I)
LABEL = re.compile(r"^v?(?P<major>\d{1,4})(?:\.(?P<minor>\d{1,4}))?$", re.I)
NOTE_TTL = timedelta(days=1)  # a change no sync saw within a day did not reach Mythic: its note is dropped
ORIGINS = {"start": "première version connue de CardBrain", "cardbrain": "changement fait par Claude",
           "mythic": "modifié à la main dans Mythic"}

Counts = dict[tuple[str, str], int]


def label(major: int, minor: int = 0) -> str:
    return f"v{major}.{minor}" if minor else f"v{major}"


def split_name(name: str | None) -> tuple[str, int | None]:
    """'Lyra v2' -> ('Lyra', 2); 'Eirdu' -> ('Eirdu', None)."""
    name = (name or "").strip()
    found = SUFFIX.match(name)
    return (found["base"], int(found["major"])) if found else (name, None)


def versioned_name(name: str, major: int) -> str:
    """The deck's name in Mythic at version `major` (v1 has no suffix); Mythic keeps 100 characters."""
    base = split_name(name)[0] or name.strip()
    if major <= 1:
        return base[:100]
    suffix = f" v{major}"
    return base[:100 - len(suffix)].rstrip() + suffix


def _content(conn: sqlite3.Connection, source_id: int) -> Counts:
    rows = conn.execute("SELECT e.board, c.name, SUM(e.quantity) AS q FROM entries e "
                        "JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.source_id = ? "
                        "GROUP BY e.board, c.name", (source_id,)).fetchall()
    return {(r["board"], r["name"]): int(r["q"]) for r in rows if r["q"]}


def _dump(counts: Counts) -> str:
    return json.dumps(sorted([b, n, q] for (b, n), q in counts.items()), ensure_ascii=False, separators=(",", ":"))


def _load(text: str) -> Counts:
    return {(b, n): q for b, n, q in json.loads(text)}


def _diff(old: Counts, new: Counts) -> dict[str, list[dict[str, Any]]]:
    from .collection import _diff

    return _diff(old, new)


def latest(conn: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM deck_versions WHERE deck_url = ? ORDER BY id DESC LIMIT 1",
                        (url.rstrip("/"),)).fetchone()


def _note(conn: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM deck_version_notes WHERE deck_url = ?", (url.rstrip("/"),)).fetchone()
    if row and datetime.fromisoformat(row["at"]) < datetime.now(UTC) - NOTE_TTL:
        conn.execute("DELETE FROM deck_version_notes WHERE deck_url = ?", (url.rstrip("/"),))
        return None
    return row


def _insert(conn: sqlite3.Connection, url: str, *, major: int, minor: int, origin: str, name: str | None,
            content: Counts, previous: Counts | None, request: str | None = None, summary: str | None = None,
            at: str | None = None) -> dict[str, Any]:
    diff = _diff(previous, content) if previous is not None else {"added": None, "removed": None}
    conn.execute(
        "INSERT INTO deck_versions (deck_url, major, minor, at, origin, name, request, summary, added, removed, "
        "content) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (url.rstrip("/"), major, minor, at or utcnow(), origin, name, request, summary,
         json.dumps(diff["added"], ensure_ascii=False) if diff["added"] is not None else None,
         json.dumps(diff["removed"], ensure_ascii=False) if diff["removed"] is not None else None, _dump(content)))
    return {"version": label(major, minor), "origin": origin}


def ensure_start(conn: sqlite3.Connection, url: str) -> None:
    """A deck CardBrain knows but has no version of yet: its current list becomes its first version (the version
    in its name, else v1)."""
    url = url.rstrip("/")
    if latest(conn, url):
        return
    src = conn.execute("SELECT id, name, kind, last_synced_at FROM sources WHERE url = ?", (url,)).fetchone()
    if not src or src["kind"] != "deck":
        return
    content = _content(conn, src["id"])
    if content:
        _insert(conn, url, major=split_name(src["name"])[1] or 1, minor=0, origin="start", name=src["name"],
                content=content, previous=None, at=src["last_synced_at"])


def upcoming(conn: sqlite3.Connection, url: str | None, name: str | None) -> dict[str, Any]:
    """The version a change made now through CardBrain creates, and the deck's name in Mythic after it. A deck the
    user renamed by hand to a higher version ("Eirdu v9") goes on from there."""
    last = latest(conn, url) if url else None
    note = _note(conn, url) if url else None
    in_name = split_name(name)[1]
    if last:
        now = label(last["major"], last["minor"])
    else:
        now = label(in_name or 1)
    major = max(last["major"] if last else (in_name or 1), in_name or 0, note["major"] if note else 0) + 1
    return {"now": now, "next": label(major), "major": major, "name": name,
            "new_name": versioned_name(name, major) if name else None}


def first(name: str | None) -> dict[str, Any]:
    """The version of a deck CardBrain creates: the one in its name, else v1 (its name is kept)."""
    major = split_name(name)[1] or 1
    return {"now": None, "next": label(major), "major": major, "name": name, "new_name": name}


def expect(conn: sqlite3.Connection, url: str, *, major: int, name: str | None = None, request: str | None = None,
           summary: str | None = None) -> None:
    """A change was just made in Mythic through CardBrain: the next sync that sees the deck changed records it as
    version `major`, with the user's request and the summary. Two changes before a sync make one version."""
    url = url.rstrip("/")
    ensure_start(conn, url)
    request = (request or "").strip()[:500] or None
    summary = (summary or "").strip()[:500] or None
    old = _note(conn, url)
    if old:
        request = " · ".join(x for x in (old["request"], request) if x) or None
        summary = " · ".join(x for x in (old["summary"], summary) if x) or None
    conn.execute("INSERT INTO deck_version_notes (deck_url, major, name, request, summary, at) VALUES (?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT (deck_url) DO UPDATE SET major = excluded.major, name = excluded.name, "
                 "request = excluded.request, summary = excluded.summary, at = excluded.at",
                 (url, major, name, request, summary, utcnow()))


def on_sync(conn: sqlite3.Connection, source_id: int) -> dict[str, Any] | None:
    """After a deck was read from Mythic: a new version when its list changed since the last one (the change CardBrain
    made, or a sub-version for a change made by hand), its first version when it has none. Returns what was added."""
    src = conn.execute("SELECT url, name, kind FROM sources WHERE id = ?", (source_id,)).fetchone()
    if not src or src["kind"] != "deck":
        return None
    url = src["url"].rstrip("/")
    content = _content(conn, source_id)
    if not content:  # an empty read is never a version (a deck deleted in Mythic is the discovery's business)
        return None
    last, note = latest(conn, url), _note(conn, url)
    if last and _load(last["content"]) == content:
        return None
    if not last and not note:
        return _insert(conn, url, major=split_name(src["name"])[1] or 1, minor=0, origin="start", name=src["name"],
                       content=content, previous=None)
    previous = _load(last["content"]) if last else {}
    if note:
        major = note["major"] if not last or note["major"] > last["major"] else last["major"] + 1
        conn.execute("DELETE FROM deck_version_notes WHERE deck_url = ?", (url,))
        return _insert(conn, url, major=major, minor=0, origin="cardbrain", name=src["name"], content=content,
                       previous=previous, request=note["request"], summary=note["summary"])
    return _insert(conn, url, major=last["major"], minor=last["minor"] + 1, origin="mythic", name=src["name"],
                   content=content, previous=previous)


def _public(row: sqlite3.Row, with_list: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"version": label(row["major"], row["minor"]), "at": row["at"], "origin": row["origin"],
                           "origin_label": ORIGINS.get(row["origin"], row["origin"]), "name": row["name"]}
    for key in ("request", "summary"):
        if row[key]:
            out[key] = row[key]
    if row["added"] is not None:
        out["added"] = json.loads(row["added"])
        out["removed"] = json.loads(row["removed"] or "[]")
    if with_list:
        from .drafts import _text

        out["decklist"] = _text(_load(row["content"]))
    return out


def history(conn: sqlite3.Connection, url: str, limit: int = 10) -> dict[str, Any]:
    """The deck's versions, newest first, and a change CardBrain made that no sync has seen yet."""
    url = url.rstrip("/")
    rows = conn.execute("SELECT * FROM deck_versions WHERE deck_url = ? ORDER BY id DESC LIMIT ?",
                        (url, max(1, limit))).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM deck_versions WHERE deck_url = ?", (url,)).fetchone()[0]
    out: dict[str, Any] = {"current": label(rows[0]["major"], rows[0]["minor"]) if rows else None, "total": total,
                           "versions": [_public(r) for r in rows]}
    note = _note(conn, url)
    if note:
        out["pending"] = {"version": label(note["major"]), "at": note["at"], "request": note["request"],
                          "summary": note["summary"],
                          "note": "Changement fait dans Mythic, enregistré à la prochaine synchro du deck."}
    return out


def get(conn: sqlite3.Connection, url: str, version: str) -> dict[str, Any] | None:
    """One version with its whole list (decklist text, ready for save_draft to go back to it)."""
    found = LABEL.match(version.strip())
    if not found:
        return None
    row = conn.execute("SELECT * FROM deck_versions WHERE deck_url = ? AND major = ? AND minor = ? ORDER BY id DESC "
                       "LIMIT 1", (url.rstrip("/"), int(found["major"]), int(found["minor"] or 0))).fetchone()
    return _public(row, with_list=True) if row else None


def move(conn: sqlite3.Connection, old_url: str, new_url: str) -> None:
    """The deck was recreated (new link): its history follows it."""
    old_url, new_url = old_url.rstrip("/"), new_url.rstrip("/")
    conn.execute("UPDATE deck_versions SET deck_url = ? WHERE deck_url = ?", (new_url, old_url))
    conn.execute("DELETE FROM deck_version_notes WHERE deck_url = ?", (new_url,))
    conn.execute("UPDATE deck_version_notes SET deck_url = ? WHERE deck_url = ?", (new_url, old_url))


def forget(conn: sqlite3.Connection, url: str) -> None:
    """The deck left Mythic (or CardBrain): its history goes with it."""
    url = url.rstrip("/")
    conn.execute("DELETE FROM deck_versions WHERE deck_url = ?", (url,))
    conn.execute("DELETE FROM deck_version_notes WHERE deck_url = ?", (url,))
