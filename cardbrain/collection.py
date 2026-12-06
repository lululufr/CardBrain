"""Collection-level views: deck/collection history, card availability, plan to assemble a deck, game stats."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from .library import STATUS_LABELS, _resolve_source
from .mythic.parser import STATUSES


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
    """For each card, the user's copies as Mythic Tools counts them (store.recompute_ownership): free in
    boxes/binders, or taken from the collection by a deck (which deck). A deck card Mythic does not link to the
    collection is not a copy of the user's: it is listed apart (`planned_in_decks`, with its Mythic marker)."""
    out = []
    for name in names:
        rows = conn.execute(
            """SELECT s.id AS source_id, COALESCE(s.name, s.url) AS source, s.kind, e.board, e.quantity,
                      COALESCE(e.copies_here, 0) AS here, e.collection_status
               FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id
               LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
               WHERE c.name = ? COLLATE NOCASE OR c.name LIKE ? COLLATE NOCASE OR o.name_fr = ? COLLATE NOCASE""",
            (name, f"{name} // %", name)).fetchall()
        free = sum(r["here"] for r in rows if r["kind"] == "list")
        decks: dict[tuple[str, str], dict[str, Any]] = {}
        planned: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            if r["kind"] != "deck" or r["source_id"] == for_source:
                continue
            if r["here"]:
                d = decks.setdefault((r["source"], r["board"]), {"deck": r["source"], "board": r["board"], "quantity": 0})
                d["quantity"] += r["here"]
            if r["quantity"] > r["here"] and r["board"] != "maybeboard":
                p = planned.setdefault((r["source"], r["board"]), {"deck": r["source"], "board": r["board"], "quantity": 0})
                p["quantity"] += r["quantity"] - r["here"]
                if r["collection_status"]:
                    p["collection"] = r["collection_status"]
        item: dict[str, Any] = {"name": name, "total": sum(r["here"] for r in rows), "free": free,
                                "in_decks": list(decks.values())}
        if planned:
            item["planned_in_decks"] = list(planned.values())
        out.append(item)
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

    Only a copy of the collection can move: a deck card Mythic does not link to the collection is not one, so it
    is reported apart (`not_takeable`)."""
    moves, not_takeable = [], []
    for (name, qty), info in zip(wanted, availability(conn, [n for n, _ in wanted], for_source), strict=True):
        remaining = qty - min(qty, info["free"])
        for d in sorted(info["in_decks"], key=lambda x: (x["board"] == "maybeboard", -x["quantity"])):
            if remaining <= 0:
                break
            take = min(remaining, d["quantity"])
            moves.append({"name": name, "quantity": take, "from_deck": d["deck"]})
            remaining -= take
        if remaining > 0:
            for p in info.get("planned_in_decks") or []:
                not_takeable.append({"name": name, "deck": p["deck"],
                                     "reason": "carte non reliée à la collection dans ce deck (Mythic ne la compte pas)"})
    return {"moves": moves, "decks_affected": sorted({m["from_deck"] for m in moves}), "not_takeable": not_takeable}


def unlinked_cards(conn: sqlite3.Connection, source_id: int) -> list[tuple[str, int]]:
    """Cards of a synced deck that are not taken from the collection yet (basic lands left out)."""
    rows = conn.execute(
        "SELECT c.name, SUM(e.quantity - MIN(e.quantity, COALESCE(e.linked_qty, 0))) AS q FROM entries e "
        "JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.source_id = ? AND e.board != 'maybeboard' "
        "AND c.type_line NOT LIKE '%Basic%' GROUP BY c.name HAVING q > 0 ORDER BY c.name", (source_id,)).fetchall()
    return [(r["name"], r["q"]) for r in rows]


# --- Mythic collection markers --------------------------------------------------------------------------

_STATUS_ACTIONS = {
    "exact_match": "mythic_link_collection relie d'un coup ces cartes aux exemplaires libres de tes classeurs "
                   "(« Update to Match Collection »).",
    "alt_version": "mythic_link_collection les relie aussi (n'importe quelle impression libre).",
    "in_deck_only": "mythic_take_from_decks les prend dans l'autre deck, seulement si l'utilisateur le demande "
                    "(l'autre deck les garde marquées non possédées).",
    "none": "À acheter : shopping_list (prix, texte pour Cardmarket) ou wishlist_add.",
}


def _status_rows(conn: sqlite3.Connection, source_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT e.board, e.quantity, COALESCE(e.linked_qty, 0) AS linked_qty, e.linked_from,
                  e.collection_status, e.collection_matches, c.name, c.type_line, c.price_eur, c.set_code,
                  c.collector_number, COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END) AS name_fr
           FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id
           LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
           WHERE e.source_id = ? AND e.board != 'maybeboard' ORDER BY c.name""", (source_id,)).fetchall()


def _status_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    decks: dict[int, dict[str, Any]] = {}
    for r in conn.execute(
            """SELECT s.id, s.name, s.last_synced_at, e.collection_status AS status, SUM(e.quantity) AS copies
               FROM sources s JOIN entries e ON e.source_id = s.id
               WHERE s.kind = 'deck' AND e.board != 'maybeboard'
               GROUP BY s.id, e.collection_status ORDER BY s.name"""):
        d = decks.setdefault(r["id"], {"id": r["id"], "deck": r["name"], "synced_at": r["last_synced_at"],
                                       "summary": {}})
        d["summary"][r["status"] or "unknown"] = r["copies"]
    return {"decks": list(decks.values()), "legend": STATUS_LABELS,
            "note": "Copies par marqueur de collection Mythic (réserve exclue). Indique `deck` pour le détail "
                    "carte par carte. « unknown » = synchro faite sans la session Mythic."}


def deck_todo(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """What is left to do for each deck, from Mythic's markers (same counts as the deck page, maybeboard aside):
    copies to take from the boxes/binders (same or other printing), copies only in other decks, copies to buy.
    Decks with unknown markers (synced without the Mythic session) are left out."""
    out: dict[int, dict[str, Any]] = {}
    for d in _status_overview(conn)["decks"]:
        s = d["summary"]
        if s.get("unknown"):  # some markers unknown: nothing reliable to say
            continue
        todo = {"take": s.get("exact_match", 0) + s.get("alt_version", 0), "elsewhere": s.get("in_deck_only", 0),
                "buy": s.get("none", 0)}
        todo["complete"] = not any(todo.values())
        out[d["id"]] = todo
    return out


def deck_collection_status(conn: sqlite3.Connection, ref: str | int | None = None,
                           statuses: list[str] | None = None) -> dict[str, Any] | None:
    """Mythic's collection markers for the cards of a deck: which are taken from the collection (owned, and from
    which box/binder), proxies, which could be taken from a binder (same or other printing), which only sit in
    other decks (named), and which are not owned. Without `ref`: copies per marker for every deck."""
    if ref is None or str(ref).strip() == "":
        return _status_overview(conn)
    src = _resolve_source(conn, ref)
    if not src or src["kind"] != "deck":
        return None
    rows = _status_rows(conn, src["id"])
    head = {"deck": src["name"], "url": src["url"], "synced_at": src["last_synced_at"]}
    if rows and all(r["collection_status"] is None for r in rows):
        return {**head, "known": False,
                "message": "Marqueurs de collection inconnus pour ce deck : la dernière synchro n'a pas été faite "
                           "avec la session Mythic (voir mythic_status), relance trigger_sync une fois connecté."}
    wanted = [s for s in statuses or [] if s in STATUSES]
    groups: dict[str, list[dict[str, Any]]] = {s: [] for s in (*STATUSES, "unknown")}
    summary: dict[str, int] = {}
    for r in rows:
        status = r["collection_status"] or "unknown"
        summary[status] = summary.get(status, 0) + r["quantity"]
        if wanted and status not in wanted:
            continue
        matches = json.loads(r["collection_matches"]) if r["collection_matches"] else {}
        item: dict[str, Any] = {"name": r["name"], "name_fr": r["name_fr"] if r["name_fr"] != r["name"] else None,
                                "quantity": r["quantity"], "board": r["board"] if r["board"] != "main" else None}
        if status in ("owned", "proxy"):
            item["from"] = r["linked_from"]
            if r["linked_qty"] and r["linked_qty"] < r["quantity"]:
                item["linked"] = r["linked_qty"]
        else:
            item["free_same_printing"] = matches.get("exact")
            item["free_other_printing"] = matches.get("alt")
            item["in_other_decks"] = matches.get("decks")
            if status == "none":
                item["price_eur"] = r["price_eur"]
        groups[status].append({k: v for k, v in item.items() if v not in (None, [], {})})
    cards = {s: items for s, items in groups.items() if items}
    to_buy = sum((x.get("price_eur") or 0) * x["quantity"] for x in groups["none"])
    return {**head, "known": True, "summary": summary, "cards": cards,
            "to_buy_eur": round(to_buy, 2) if groups["none"] else None,
            "actions": {s: a for s, a in _STATUS_ACTIONS.items() if s in cards},
            "legend": {s: STATUS_LABELS[s] for s in cards if s in STATUS_LABELS}}


def status_moves(conn: sqlite3.Connection, source_id: int, cards: list[str] | None = None) -> dict[str, Any] | None:
    """What "Take from another deck" can do for a deck, from Mythic's own markers: only cards marked
    in_deck_only offer it, from the decks Mythic names. None when the markers are unknown (anonymous sync)."""
    rows = _status_rows(conn, source_id)
    if not rows or all(r["collection_status"] is None for r in rows):
        return None
    keep = {c.strip().casefold() for c in cards or [] if c.strip()}
    moves, not_takeable, unlinked = [], [], 0
    for r in rows:
        status = r["collection_status"]
        names = {r["name"].casefold(), r["name"].split(" // ")[0].casefold(), (r["name_fr"] or "").casefold()}
        if status in (None, "owned", "proxy") or "Basic" in (r["type_line"] or "") or (keep and not names & keep):
            continue
        missing = r["quantity"] - min(r["quantity"], r["linked_qty"])
        unlinked += missing
        if status == "in_deck_only":
            matches = json.loads(r["collection_matches"]) if r["collection_matches"] else {}
            for d in matches.get("decks") or []:
                take = min(missing, d.get("copies") or 0)
                if take > 0:
                    moves.append({"name": r["name"], "quantity": take, "from_deck": d["deck"]})
                    missing -= take
            if missing > 0:
                not_takeable.append({"name": r["name"], "reason": "Mythic ne nomme pas le deck qui a la carte"})
        elif status in ("exact_match", "alt_version"):
            not_takeable.append({"name": r["name"], "reason": "un exemplaire est libre dans ta collection : "
                                                              "mythic_link_collection le prend sans toucher aux decks"})
        else:
            not_takeable.append({"name": r["name"], "reason": "aucun exemplaire dans tes autres decks (à acheter)"})
    return {"moves": moves, "decks_affected": sorted({m["from_deck"] for m in moves}),
            "not_takeable": not_takeable, "unlinked_cards": unlinked, "based_on": "marqueurs de collection Mythic"}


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

    Ownership is Mythic's: free copies (in boxes/binders) count as available, and for a synced deck the copies
    Mythic links to it. A copy sitting in another deck is to buy, so no card ever has to move between decks; an
    unlinked deck card (proxy, planned) is not owned either.
    """
    own_source = (deck.source or {}).get("id")
    lines, total, owned_here = [], 0.0, 0
    for e in deck.playable:
        card = e.card or {}
        if not include_basics and "Basic" in (card.get("type_line") or ""):
            continue
        info = availability(conn, [e.name], for_source=own_source)[0]
        in_this_deck = 0
        if own_source:
            row = conn.execute(
                "SELECT SUM(COALESCE(en.copies_here, 0)) FROM entries en "
                "JOIN cards c ON c.scryfall_id = en.scryfall_id "
                "WHERE en.source_id = ? AND (c.name = ? COLLATE NOCASE OR c.name LIKE ? COLLATE NOCASE)",
                (own_source, e.name, f"{e.name} // %")).fetchone()
            in_this_deck = row[0] or 0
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
        "text": text,
        "note": "Possession selon Mythic Tools (cartes reliées à ta collection). Une carte présente dans un autre "
                "deck est comptée à acheter (aucune carte ne passe d'un deck à l'autre). "
                + ("" if include_basics else "Terrains de base exclus. ")
                + "Prix : tendance Cardmarket de l'impression la moins chère. Le texte est importable dans les "
                  "listes d'achat Cardmarket (Wants → import).",
    }
