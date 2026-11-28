"""Collection-level views: deck/collection history, card availability, plan to assemble a deck, game stats."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from .library import _resolve_source


def _snapshots(conn: sqlite3.Connection, source_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM source_snapshots WHERE source_id = ? ORDER BY id", (source_id,)).fetchall()


def _as_counts(content: str) -> dict[tuple[str, str], int]:
    return {(board, name): qty for board, name, qty in json.loads(content)}


def _diff(old: dict[tuple[str, str], int], new: dict[tuple[str, str], int]) -> dict[str, list[dict[str, Any]]]:
    added, removed = [], []
    for key in sorted(set(old) | set(new), key=lambda k: (k[0], k[1])):
        delta = new.get(key, 0) - old.get(key, 0)
        if delta > 0:
            added.append({"board": key[0], "name": key[1], "quantity": delta})
        elif delta < 0:
            removed.append({"board": key[0], "name": key[1], "quantity": -delta})
    return {"added": added, "removed": removed}


def deck_changes(conn: sqlite3.Connection, ref: str | int, steps: int = 1) -> dict[str, Any] | None:
    """Difference between the latest synced version of a deck/binder and `steps` versions before."""
    src = _resolve_source(conn, ref)
    if not src:
        return None
    snaps = _snapshots(conn, src["id"])
    versions = [{"version": i + 1, "taken_at": s["taken_at"]} for i, s in enumerate(snaps)]
    if len(snaps) < 2:
        return {"source": src["name"], "versions": versions,
                "message": "Une seule version connue : les changements apparaîtront après une modification dans Mythic."}
    steps = max(1, min(steps, len(snaps) - 1))
    old, new = snaps[-1 - steps], snaps[-1]
    return {"source": src["name"], "from": old["taken_at"], "to": new["taken_at"], "versions": versions,
            **_diff(_as_counts(old["content"]), _as_counts(new["content"]))}


def collection_changes(conn: sqlite3.Connection, days: int = 30) -> dict[str, Any]:
    """Cards added to / removed from every source over the last `days` days."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).replace(microsecond=0).isoformat()
    out = []
    for src in conn.execute("SELECT id, name, kind FROM sources ORDER BY name"):
        snaps = _snapshots(conn, src["id"])
        if len(snaps) < 2:
            continue
        before = [s for s in snaps if s["taken_at"] <= cutoff]
        base = before[-1] if before else snaps[0]
        if base["id"] == snaps[-1]["id"]:
            continue
        diff = _diff(_as_counts(base["content"]), _as_counts(snaps[-1]["content"]))
        if diff["added"] or diff["removed"]:
            out.append({"source": src["name"], "kind": src["kind"], "since": base["taken_at"], **diff})
    return {"days": days, "sources": out,
            "note": "Historique disponible depuis la mise en place du suivi des versions."}


def availability(conn: sqlite3.Connection, names: list[str], for_source: int | None = None) -> list[dict[str, Any]]:
    """For each card: copies free in binders vs. committed to decks (and which decks)."""
    out = []
    for name in names:
        rows = conn.execute(
            """SELECT s.id AS source_id, COALESCE(s.name, s.url) AS source, s.kind, e.board, SUM(e.quantity) AS qty
               FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id
               LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
               WHERE c.name = ? COLLATE NOCASE OR c.name LIKE ? COLLATE NOCASE OR o.name_fr = ? COLLATE NOCASE
               GROUP BY s.id, e.board""", (name, f"{name} // %", name)).fetchall()
        free = sum(r["qty"] for r in rows if r["kind"] == "list")
        in_decks = [{"deck": r["source"], "board": r["board"], "quantity": r["qty"]}
                    for r in rows if r["kind"] == "deck" and r["source_id"] != for_source and r["board"] != "maybeboard"]
        out.append({"name": name, "total": sum(r["qty"] for r in rows), "free": free, "in_decks": in_decks})
    return out


def build_plan(conn: sqlite3.Connection, wanted: list[tuple[str, int]], for_source: int | None = None) -> dict[str, Any]:
    """Where to take each card of a decklist from: binders first, then other decks, else to buy."""
    from_binders, from_decks, to_buy = [], [], []
    for (name, qty), info in zip(wanted, availability(conn, [n for n, _ in wanted], for_source), strict=True):
        take_free = min(qty, info["free"])
        if take_free:
            from_binders.append({"name": name, "quantity": take_free})
        remaining = qty - take_free
        for d in info["in_decks"]:
            if remaining <= 0:
                break
            take = min(remaining, d["quantity"])
            from_decks.append({"name": name, "quantity": take, "from_deck": d["deck"]})
            remaining -= take
        if remaining > 0:
            to_buy.append({"name": name, "quantity": remaining})
    decks_touched = sorted({d["from_deck"] for d in from_decks})
    return {"from_binders": from_binders, "from_other_decks": from_decks, "to_buy": to_buy,
            "decks_affected": decks_touched,
            "summary": f"{sum(x['quantity'] for x in from_binders)} carte(s) libres, "
                       f"{sum(x['quantity'] for x in from_decks)} à prendre dans {len(decks_touched)} autre(s) deck(s), "
                       f"{sum(x['quantity'] for x in to_buy)} à acheter"}


def deck_stats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT s.id, s.name, d.stats, d.games FROM decks d JOIN sources s ON s.id = d.source_id"):
        stats = json.loads(r["stats"]) if r["stats"] else None
        games = json.loads(r["games"]) if r["games"] else None
        out.append({k: v for k, v in {"id": r["id"], "deck": r["name"], "stats": stats,
                                      "recent_games": games}.items() if v is not None})
    return out
