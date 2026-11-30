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
    """For each card: copies free in binders vs. committed to decks (and which decks).

    A binder copy that Mythic links to a deck ("collection status") is listed in both places: it counts once,
    in the deck, and is not free. Deck copies not linked to the collection are counted as the user's own copies
    sitting in that deck (decks built before collection tracking)."""
    out = []
    for name in names:
        rows = conn.execute(
            """SELECT s.id AS source_id, COALESCE(s.name, s.url) AS source, s.kind, e.board, e.quantity,
                      e.holdings, e.linked, COALESCE(e.linked_qty, 0) AS linked_qty
               FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id
               LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
               WHERE c.name = ? COLLATE NOCASE OR c.name LIKE ? COLLATE NOCASE OR o.name_fr = ? COLLATE NOCASE""",
            (name, f"{name} // %", name)).fetchall()
        used = {h for r in rows if r["kind"] == "deck" and r["linked"] for h in json.loads(r["linked"])}
        free = 0
        for r in rows:
            if r["kind"] != "list":
                continue
            holdings = json.loads(r["holdings"]) if r["holdings"] else []
            free += max(0, r["quantity"] - sum(1 for h in holdings if h in used))
        decks: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            if r["kind"] == "deck" and r["source_id"] != for_source and r["board"] != "maybeboard":
                d = decks.setdefault((r["source"], r["board"]), {"deck": r["source"], "board": r["board"], "quantity": 0})
                d["quantity"] += r["quantity"]
                if r["linked_qty"]:
                    d["linked_to_collection"] = d.get("linked_to_collection", 0) + r["linked_qty"]
        own_decks = sum(r["quantity"] for r in rows if r["kind"] == "deck")
        out.append({"name": name, "total": free + own_decks, "free": free, "in_decks": list(decks.values())})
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


def deck_moves(conn: sqlite3.Connection, wanted: list[tuple[str, int]], for_source: int | None = None) -> dict[str, Any]:
    """Cards Mythic can take from the user's other decks ("Take from another deck"), after free binder copies.

    Mythic only moves a copy that is linked to the collection: a deck card that is not linked is not a collection
    copy, so it is reported apart (`not_takeable`)."""
    moves, not_takeable = [], []
    for (name, qty), info in zip(wanted, availability(conn, [n for n, _ in wanted], for_source), strict=True):
        remaining = qty - min(qty, info["free"])
        for d in sorted(info["in_decks"], key=lambda x: -(x.get("linked_to_collection") or 0)):
            if remaining <= 0:
                break
            take = min(remaining, d.get("linked_to_collection") or 0)
            if take:
                moves.append({"name": name, "quantity": take, "from_deck": d["deck"]})
                remaining -= take
            elif d["quantity"]:
                not_takeable.append({"name": name, "deck": d["deck"],
                                     "reason": "carte non reliée à la collection dans ce deck"})
    return {"moves": moves, "decks_affected": sorted({m["from_deck"] for m in moves}), "not_takeable": not_takeable}


def unlinked_cards(conn: sqlite3.Connection, source_id: int) -> list[tuple[str, int]]:
    """Cards of a synced deck that are not taken from the collection yet (basic lands left out)."""
    rows = conn.execute(
        "SELECT c.name, SUM(e.quantity - MIN(e.quantity, COALESCE(e.linked_qty, 0))) AS q FROM entries e "
        "JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.source_id = ? AND e.board != 'maybeboard' "
        "AND c.type_line NOT LIKE '%Basic%' GROUP BY c.name HAVING q > 0 ORDER BY c.name", (source_id,)).fetchall()
    return [(r["name"], r["q"]) for r in rows]


def deck_stats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT s.id, s.name, d.stats, d.games FROM decks d JOIN sources s ON s.id = d.source_id"):
        stats = json.loads(r["stats"]) if r["stats"] else None
        games = json.loads(r["games"]) if r["games"] else None
        out.append({k: v for k, v in {"id": r["id"], "deck": r["name"], "stats": stats,
                                      "recent_games": games}.items() if v is not None})
    return out

def shopping_list(conn: sqlite3.Connection, deck, include_basics: bool = False) -> dict[str, Any]:
    """Cards to buy to build `deck` (analysis.Deck) without taking any card out of another deck.

    Only free copies (in binders/boxes) count as available; a copy sitting in another deck is to buy, so no
    card ever has to move between decks. Copies already in this very deck (synced deck) are owned.
    """
    own_source = (deck.source or {}).get("id")
    tracked = bool(own_source) and conn.execute(
        "SELECT 1 FROM entries WHERE source_id = ? AND linked_qty > 0 LIMIT 1", (own_source,)).fetchone() is not None
    lines, total, owned_here = [], 0.0, 0
    for e in deck.playable:
        card = e.card or {}
        if not include_basics and "Basic" in (card.get("type_line") or ""):
            continue
        info = availability(conn, [e.name], for_source=own_source)[0]
        in_this_deck = 0
        if own_source:
            row = conn.execute(
                "SELECT SUM(en.quantity), SUM(COALESCE(en.linked_qty, 0)) FROM entries en "
                "JOIN cards c ON c.scryfall_id = en.scryfall_id "
                "WHERE en.source_id = ? AND (c.name = ? COLLATE NOCASE OR c.name LIKE ? COLLATE NOCASE)",
                (own_source, e.name, f"{e.name} // %")).fetchone()
            # A deck that uses Mythic's collection tracking: unlinked cards are only planned, not owned.
            in_this_deck = (row[1] or 0) if tracked else (row[0] or 0)
        covered = min(e.quantity, in_this_deck + info["free"])
        owned_here += covered
        missing = e.quantity - covered
        if missing <= 0:
            continue
        price = card.get("price_eur")
        total += (price or 0) * missing
        lines.append({k: v for k, v in {
            "name": e.name, "name_fr": card.get("name_fr"), "quantity": missing, "price_eur": price,
            "in_other_decks": [d["deck"] for d in info["in_decks"]] or None,
        }.items() if v is not None})
    lines.sort(key=lambda x: -((x.get("price_eur") or 0) * x["quantity"]))
    text = "\n".join(f"{x['quantity']} {x['name']}" for x in lines)
    return {
        "cards": lines,
        "count": sum(x["quantity"] for x in lines),
        "total_eur": round(total, 2),
        "covered_by_collection": owned_here,
        "collection_tracked": tracked,
        "text": text,
        "note": "Une carte présente dans un autre deck est comptée à acheter (aucune carte ne passe d'un deck à l'autre). "
                + ("" if include_basics else "Terrains de base exclus. ")
                + "Prix : tendance Cardmarket de l'impression la moins chère. Le texte est importable dans les "
                  "listes d'achat Cardmarket (Wants → import).",
    }
