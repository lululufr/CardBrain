"""Read-side queries over the synced library, shaped for the MCP tools."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import OrderedDict
from typing import Any

from .query import RARITY_SQL, SORTS, QueryError, compile_query

COLORS = "WUBRG"
TYPE_ORDER = ("Creature", "Planeswalker", "Battle", "Instant", "Sorcery", "Artifact", "Enchantment", "Land")
BOARD_ORDER = ("commander", "main", "sideboard", "maybeboard", "binder")
# Mythic's collection markers on deck cards (cardbrain.mythic.parser.collection_status), explained in French.
STATUS_LABELS = {
    "owned": "possédée : reliée à un exemplaire de ta collection (from = boîte/classeur d'origine)",
    "proxy": "proxy (marquée comme telle dans Mythic)",
    "exact_match": "pas encore prise dans ta collection, mais un exemplaire de la même impression y est libre",
    "alt_version": "pas encore prise dans ta collection, mais une autre impression y est libre",
    "in_deck_only": "tes exemplaires sont tous dans d'autres decks",
    "none": "non possédée : à acheter",
}
_DECKLIST_LINE = re.compile(r"^\s*(?:(?P<qty>\d+)\s*x?\s+)?(?P<name>.+?)(?:\s+\([A-Za-z0-9]{2,6}\).*)?\s*$")


def _compact(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def type_category(type_line: str | None) -> str:
    front = (type_line or "").split("//")[0]
    for t in TYPE_ORDER:
        if t in front:
            return t
    return "Other"


def normalize_colors(value: str | None) -> str | None:
    if value is None:
        return None
    letters = {c for c in value.upper() if c in COLORS + "C"}
    return "".join(c for c in COLORS if c in letters)


def _fts_query(text: str) -> str | None:
    words = re.findall(r"\w+", text, flags=re.UNICODE)
    return " ".join(f'"{w}"*' for w in words) or None


def _locations(conn: sqlite3.Connection, scryfall_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Where the user's copies of these printings are, as Mythic Tools knows them (store.recompute_ownership):
    free copies in boxes/binders, and copies a deck took from the collection (`from` = their box/binder).
    A deck card not linked to the collection is not owned: see _planned."""
    if not scryfall_ids:
        return {}
    rows = conn.execute(
        f"""SELECT e.scryfall_id, e.board, e.finish, SUM(e.copies_here) AS qty, s.id AS source_id,
                   COALESCE(s.name, s.url) AS source_name, s.kind, MAX(e.linked_from) AS origin
            FROM entries e JOIN sources s ON s.id = e.source_id
            WHERE e.scryfall_id IN ({', '.join('?' * len(scryfall_ids))}) AND e.copies_here > 0
            GROUP BY e.scryfall_id, s.id, e.board, e.finish""",
        scryfall_ids,
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["scryfall_id"], []).append(
            _compact({"source_id": r["source_id"], "source": r["source_name"], "kind": r["kind"],
                      "board": r["board"], "quantity": r["qty"],
                      "finish": r["finish"] if r["finish"] not in (None, "nonfoil") else None,
                      "from": r["origin"] if r["kind"] == "deck" else None})
        )
    return out


def _planned(conn: sqlite3.Connection, scryfall_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Deck slots of these printings that Mythic does not link to the collection: planned, not owned, with the
    Mythic marker saying why (proxy, free in a binder, in another deck, to buy)."""
    if not scryfall_ids:
        return {}
    rows = conn.execute(
        f"""SELECT e.scryfall_id, e.board, COALESCE(s.name, s.url) AS deck, MAX(e.collection_status) AS status,
                   SUM(e.quantity - MIN(e.quantity, COALESCE(e.copies_here, 0))) AS qty
            FROM entries e JOIN sources s ON s.id = e.source_id
            WHERE s.kind = 'deck' AND e.scryfall_id IN ({', '.join('?' * len(scryfall_ids))})
            GROUP BY e.scryfall_id, s.id, e.board HAVING qty > 0""",
        scryfall_ids,
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["scryfall_id"], []).append(
            _compact({"deck": r["deck"], "board": r["board"], "quantity": r["qty"], "collection": r["status"]}))
    return out


def search_library(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    text: str | None = None,
    name: str | None = None,
    type_contains: str | None = None,
    color_identity_within: str | None = None,
    colors_include: str | None = None,
    cmc_min: float | None = None,
    cmc_max: float | None = None,
    legal_in: str | None = None,
    rarity: str | None = None,
    source_id: int | None = None,
    exclude_decks: bool = False,
    oracle_id: str | None = None,
    owned_only: bool | None = None,
    sort: str | None = None,
    verbose: bool = True,
    images: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    where: list[str] = []
    params: list[Any] = []

    compiled = compile_query(query) if query else None
    if compiled:
        where.append(compiled.where)
        params += compiled.params
    if text:
        q = _fts_query(text)
        if q:
            where.append("c.rowid IN (SELECT rowid FROM cards_fts WHERE cards_fts MATCH ?)")
            params.append(q)
    if name:
        where.append("(c.name LIKE ? OR c.printed_name LIKE ?)")
        params += [f"%{name}%", f"%{name}%"]
    if type_contains:
        where.append("(c.type_line LIKE ? OR c.printed_type_line LIKE ?)")
        params += [f"%{type_contains}%", f"%{type_contains}%"]
    allowed = normalize_colors(color_identity_within)
    if allowed is not None:
        for letter in COLORS:
            if letter not in allowed:
                where.append(f"instr(c.color_identity, '{letter}') = 0")
    required = normalize_colors(colors_include)
    if required:
        for letter in required:
            where.append(f"instr(c.colors, '{letter}') > 0")
    if cmc_min is not None:
        where.append("c.cmc >= ?")
        params.append(cmc_min)
    if cmc_max is not None:
        where.append("c.cmc <= ?")
        params.append(cmc_max)
    if legal_in:
        where.append("json_extract(COALESCE(c.legalities, o.legalities), '$.' || ?) IN ('legal', 'restricted')")
        params.append(legal_in.lower())
    if rarity:
        where.append("c.rarity = ?")
        params.append(rarity.lower())
    if oracle_id:
        where.append("c.oracle_id = ?")
        params.append(oracle_id)

    entry_filter = []
    if source_id is not None:
        entry_filter.append("e.source_id = ?")
        params.append(source_id)
    if exclude_decks:  # free copies only: in a box/binder and not taken by a deck
        entry_filter.append("s.kind = 'list' AND e.copies_here > 0")
    entry_sql = (" AND " + " AND ".join(entry_filter)) if entry_filter else ""
    # Owned = what Mythic counts in the collection. A search scoped to a deck also lists its planned cards.
    if owned_only is None:
        owned_only = not (source_id is not None or (compiled and compiled.scoped))

    sort_key = (sort or (compiled.order if compiled else None) or "name").lower()
    if sort_key not in SORTS:
        raise QueryError(f"Tri inconnu : {sort_key}. Valeurs : {', '.join(sorted(SORTS))}")
    descending = compiled.descending if compiled and compiled.descending is not None else sort_key in (
        "qty", "quantity", "power", "pow", "toughness", "rarity", "eur", "price", "usd")
    order_sql = ", ".join(f"{part} DESC" if descending and "IS NULL" not in part else part
                          for part in SORTS[sort_key].split(", "))

    sql = f"""
        WITH owned AS (
            SELECT COALESCE(c2.oracle_id, c2.name) AS k, SUM(COALESCE(e2.copies_here, 0)) AS n
            FROM entries e2 JOIN cards c2 ON c2.scryfall_id = e2.scryfall_id GROUP BY k
        )
        SELECT * FROM (
            SELECT COALESCE(c.oracle_id, c.name) AS key, MIN(c.name) AS name, MAX(c.printed_name) AS printed_name,
                   MAX(COALESCE(c.mana_cost, o.mana_cost)) AS mana_cost, MAX(COALESCE(c.cmc, o.cmc)) AS cmc,
                   MAX(COALESCE(c.type_line, o.type_line)) AS type_line,
                   MAX(COALESCE(c.oracle_text, o.oracle_text)) AS oracle_text,
                   MAX(c.color_identity) AS color_identity, MAX(COALESCE(c.power, o.power)) AS power,
                   MAX(COALESCE(c.toughness, o.toughness)) AS toughness,
                   MAX(COALESCE(o.game_changer, c.game_changer)) AS game_changer,
                   MAX(o.edhrec_rank) AS edhrec_rank, MAX(o.keywords) AS keywords,
                   MIN(COALESCE(c.price_eur, o.price_eur)) AS price_eur, MIN(o.price_usd) AS price_usd,
                   MAX({RARITY_SQL}) AS rarity_num,
                   MAX({_num_expr('COALESCE(c.power, o.power)')}) AS power_num,
                   MAX({_num_expr('COALESCE(c.toughness, o.toughness)')}) AS toughness_num,
                   COALESCE(MAX(ow.n), 0) AS quantity, MAX(c.oracle_id) AS oracle_id,
                   MAX(COALESCE(o.image_fr, c.image_url, o.image_url)) AS image_url,
                   MAX(COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END)) AS name_fr,
                   MAX(COALESCE(o.type_line_fr, CASE WHEN c.lang = 'fr' THEN c.printed_type_line END)) AS type_line_fr,
                   MAX(COALESCE(o.text_fr, CASE WHEN c.lang = 'fr' THEN c.printed_text END)) AS text_fr,
                   GROUP_CONCAT(DISTINCT c.scryfall_id) AS printings
            FROM cards c
            LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
            JOIN entries e ON e.scryfall_id = c.scryfall_id
            JOIN sources s ON s.id = e.source_id
            LEFT JOIN owned ow ON ow.k = COALESCE(c.oracle_id, c.name)
            WHERE {' AND '.join(where) if where else '1'}{entry_sql}
            GROUP BY key
        ){" WHERE quantity > 0" if owned_only else ""}
        ORDER BY {order_sql}, name COLLATE NOCASE
    """
    rows = conn.execute(sql, params).fetchall()
    total = len(rows)
    page = rows[offset: offset + max(1, min(limit, 500))]
    printings = [p for r in page for p in r["printings"].split(",")]
    locs = _locations(conn, printings)
    planned = _planned(conn, printings)
    tags = _tags_for(conn, [r["oracle_id"] for r in page if r["oracle_id"]])
    cards = []
    for r in page:
        locations = [loc for p in r["printings"].split(",") for loc in locs.get(p, [])]
        planned_in = [x for p in r["printings"].split(",") for x in planned.get(p, [])]
        if not verbose:
            cards.append(_compact({"name": r["name"], "mana_cost": r["mana_cost"], "type_line": r["type_line"],
                                   "quantity": r["quantity"],
                                   "image_url": r["image_url"] if images else None}))
            continue
        cards.append(_compact({
            "name": r["name"],
            "name_fr": r["name_fr"] if r["name_fr"] and r["name_fr"] != r["name"] else None,
            "mana_cost": r["mana_cost"],
            "cmc": r["cmc"],
            "type_line": r["type_line"],
            "oracle_text": r["oracle_text"],
            "power": r["power"], "toughness": r["toughness"],
            "color_identity": r["color_identity"] or "C",
            "keywords": json.loads(r["keywords"]) if r["keywords"] else None,
            "tags": tags.get(r["oracle_id"]),
            "edhrec_rank": r["edhrec_rank"],
            "price_eur": r["price_eur"],
            "game_changer": bool(r["game_changer"]) or None,
            "quantity": r["quantity"],
            "locations": locations,
            "planned_in": planned_in,
            "image_url": r["image_url"] if images else None,
            "type_line_fr": r["type_line_fr"] if images else None,
            "oracle_id": r["oracle_id"] if images else None,
            "text_fr": r["text_fr"] if images else None,
        }))
    return {"total": total, "offset": offset, "returned": len(cards), "cards": cards}


def _num_expr(col: str) -> str:
    return f"(CASE WHEN {col} GLOB '[0-9]*' OR {col} GLOB '-[0-9]*' THEN CAST({col} AS REAL) END)"


def _tags_for(conn: sqlite3.Connection, oracle_ids: list[str]) -> dict[str, list[str]]:
    if not oracle_ids:
        return {}
    out: dict[str, list[str]] = {}
    for i in range(0, len(oracle_ids), 500):
        batch = oracle_ids[i:i + 500]
        for r in conn.execute(
            f"SELECT oracle_id, tag FROM card_tags WHERE oracle_id IN ({', '.join('?' * len(batch))}) ORDER BY tag",
            batch,
        ):
            out.setdefault(r["oracle_id"], []).append(r["tag"])
    return out


def _find_printings(conn: sqlite3.Connection, ref: str) -> list[sqlite3.Row]:
    ref = ref.strip()
    rows = conn.execute(
        "SELECT * FROM cards WHERE scryfall_id = ? OR oracle_id = ? OR name = ? COLLATE NOCASE "
        "OR printed_name = ? COLLATE NOCASE OR oracle_id IN (SELECT o.oracle_id FROM oracle_cards o WHERE o.name_fr = ? COLLATE NOCASE)",
        (ref, ref, ref, ref, ref),
    ).fetchall()
    if rows:
        oracle = rows[0]["oracle_id"]
        if oracle:
            return conn.execute("SELECT * FROM cards WHERE oracle_id = ?", (oracle,)).fetchall()
        return rows
    # Split cards / faces: "Fire // Ice" or a face name.
    return conn.execute(
        "SELECT * FROM cards WHERE name LIKE ? OR printed_name LIKE ? LIMIT 20", (f"%{ref}%", f"%{ref}%")
    ).fetchall()


def get_card(conn: sqlite3.Connection, ref: str) -> dict[str, Any] | None:
    rows = _find_printings(conn, ref)
    if not rows:
        return None
    names = {r["name"] for r in rows}
    if len(names) > 1:
        return {"ambiguous": True, "matches": sorted(names)[:20]}
    first = rows[0]
    locs = _locations(conn, [r["scryfall_id"] for r in rows])
    planned = _planned(conn, [r["scryfall_id"] for r in rows])
    return _compact({
        "name": first["name"],
        "printed_name": first["printed_name"],
        "mana_cost": first["mana_cost"],
        "cmc": first["cmc"],
        "type_line": first["type_line"],
        "printed_type_line": first["printed_type_line"],
        "oracle_text": first["oracle_text"],
        "printed_text": first["printed_text"],
        "power": first["power"],
        "toughness": first["toughness"],
        "loyalty": first["loyalty"],
        "colors": first["colors"],
        "color_identity": first["color_identity"] or "C",
        "produced_mana": first["produced_mana"],
        "game_changer": bool(first["game_changer"]) or None,
        "card_faces": json.loads(first["card_faces"]) if first["card_faces"] else None,
        "legalities": json.loads(first["legalities"]) if first["legalities"] else None,
        "oracle_id": first["oracle_id"],
        "printings": [
            _compact({
                "scryfall_id": r["scryfall_id"], "set": r["set_code"], "set_name": r["set_name"],
                "collector_number": r["collector_number"], "lang": r["lang"], "rarity": r["rarity"],
                "price_eur": r["price_eur"], "image_url": r["image_url"],
                "locations": locs.get(r["scryfall_id"], []),
            })
            for r in rows
        ],
        "total_quantity": sum(loc["quantity"] for r in rows for loc in locs.get(r["scryfall_id"], [])),
        "planned_in": [x for r in rows for x in planned.get(r["scryfall_id"], [])],
    })


def card_detail(conn: sqlite3.Connection, oracle_id: str) -> dict[str, Any] | None:
    """One card for the admin card sheet: owned copies (same shape as a search result) or Scryfall data only."""
    owned = search_library(conn, oracle_id=oracle_id, images=True, limit=1, owned_only=False)["cards"]
    if owned:
        return owned[0]
    o = conn.execute("SELECT * FROM oracle_cards WHERE oracle_id = ?", (oracle_id,)).fetchone()
    if not o:
        return None
    return _compact({
        "name": o["name"], "name_fr": o["name_fr"] if o["name_fr"] and o["name_fr"] != o["name"] else None,
        "mana_cost": o["mana_cost"], "cmc": o["cmc"], "type_line": o["type_line"], "type_line_fr": o["type_line_fr"],
        "oracle_text": o["oracle_text"], "text_fr": o["text_fr"], "power": o["power"], "toughness": o["toughness"],
        "color_identity": o["color_identity"] or "C", "tags": _tags_for(conn, [oracle_id]).get(oracle_id),
        "edhrec_rank": o["edhrec_rank"], "price_eur": o["price_eur"], "game_changer": bool(o["game_changer"]) or None,
        "quantity": 0, "locations": [], "image_url": o["image_fr"] or o["image_url"], "oracle_id": oracle_id,
    })


def list_sources(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT s.*, d.format_name, d.colors, d.commander_oracle_id, d.partner_oracle_id,
                  (SELECT name FROM cards WHERE oracle_id = d.commander_oracle_id OR scryfall_id = d.commander_oracle_id LIMIT 1) AS commander,
                  (SELECT name FROM cards WHERE oracle_id = d.partner_oracle_id OR scryfall_id = d.partner_oracle_id LIMIT 1) AS partner
           FROM sources s LEFT JOIN decks d ON d.source_id = s.id ORDER BY s.kind, s.name"""
    ).fetchall()
    return [
        _compact({
            "id": r["id"], "kind": r["kind"], "name": r["name"], "url": r["url"],
            "format": r["format_name"], "colors": r["colors"], "commander": r["commander"],
            "partner": r["partner"], "card_count": r["card_count"], "status": r["status"],
            "last_error": r["last_error"], "last_synced_at": r["last_synced_at"],
        })
        for r in rows
    ]


def _resolve_source(conn: sqlite3.Connection, ref: str | int) -> sqlite3.Row | None:
    text = str(ref).strip()
    if text.isdigit():
        row = conn.execute("SELECT * FROM sources WHERE id = ? OR remote_id = ?", (int(text), int(text))).fetchone()
        if row:
            return row
    row = conn.execute("SELECT * FROM sources WHERE name = ? COLLATE NOCASE", (text,)).fetchone()
    if row:
        return row
    rows = conn.execute("SELECT * FROM sources WHERE name LIKE ?", (f"%{text}%",)).fetchall()
    return rows[0] if len(rows) == 1 else None


def get_source_contents(conn: sqlite3.Connection, ref: str | int, images: bool = False) -> dict[str, Any] | None:
    src = _resolve_source(conn, ref)
    if not src:
        return None
    deck = conn.execute("SELECT * FROM decks WHERE source_id = ?", (src["id"],)).fetchone()
    rows = conn.execute(
        """SELECT e.board, e.quantity, e.finish, e.collection_status, c.name, c.oracle_id, c.mana_cost, c.cmc,
                  c.type_line, COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END) AS name_fr,
                  c.color_identity, c.set_code, c.collector_number, c.price_eur,
                  COALESCE(o.image_fr, c.image_url, o.image_url) AS image_url
           FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id
           LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
           WHERE e.source_id = ? ORDER BY c.cmc, c.name""",
        (src["id"],),
    ).fetchall()

    boards: dict[str, OrderedDict[str, list[dict[str, Any]]]] = {}
    for r in rows:
        groups = boards.setdefault(r["board"], OrderedDict((t, []) for t in (*TYPE_ORDER, "Other")))
        groups[type_category(r["type_line"])].append(_compact({
            "quantity": r["quantity"], "name": r["name"],
            "name_fr": r["name_fr"] if r["name_fr"] and r["name_fr"] != r["name"] else None,
            "mana_cost": r["mana_cost"], "type_line": r["type_line"],
            "set": r["set_code"], "number": r["collector_number"],
            "foil": True if r["finish"] in ("foil", "etched") else None,
            "collection": r["collection_status"],
            "image_url": r["image_url"] if images else None,
            # Admin UI only: card sheet link and colored placeholder when there is no picture.
            "oracle_id": r["oracle_id"] if images else None,
            "colors": r["color_identity"] if images else None,
        }))
    ordered_boards = {
        b: {t: cards for t, cards in boards[b].items() if cards}
        for b in sorted(boards, key=lambda b: BOARD_ORDER.index(b) if b in BOARD_ORDER else 99)
    }
    counts = {b: sum(r["quantity"] for r in rows if r["board"] == b) for b in boards}
    value = round(sum((r["price_eur"] or 0) * r["quantity"] for r in rows), 2)
    result = {
        "id": src["id"], "kind": src["kind"], "name": src["name"], "url": src["url"],
        "last_synced_at": src["last_synced_at"], "counts": counts, "value_eur": value,
        "boards": ordered_boards,
    }
    if deck:
        result["deck"] = _compact({
            "format": deck["format_name"], "colors": deck["colors"],
            "commander": _name_for_oracle(conn, deck["commander_oracle_id"]),
            "partner": _name_for_oracle(conn, deck["partner_oracle_id"]),
            "companion": _name_for_oracle(conn, deck["companion_oracle_id"]),
            "description": deck["description"],
            "bracket": json.loads(deck["bracket"]) if deck["bracket"] else None,
        })
        result["collection_status"] = _status_summary(rows)
    return _compact(result)


def _status_summary(rows: list[sqlite3.Row]) -> dict[str, Any]:
    """Copies of the deck (maybeboard aside) per Mythic collection marker."""
    summary: dict[str, int] = {}
    for r in rows:
        if r["board"] != "maybeboard":
            key = r["collection_status"] or "unknown"
            summary[key] = summary.get(key, 0) + r["quantity"]
    if set(summary) == {"unknown"}:
        return {"unknown": "Marqueurs de collection inconnus : la dernière synchro n'a pas été faite avec la "
                           "session Mythic (mythic_status), relance trigger_sync une fois connecté."}
    return {"summary": summary, "legend": STATUS_LABELS,
            "detail": "deck_collection_status donne, carte par carte, où sont tes exemplaires."}


def _name_for_oracle(conn: sqlite3.Connection, oracle_id: str | None) -> str | None:
    if not oracle_id:
        return None
    row = conn.execute(
        "SELECT name FROM cards WHERE oracle_id = ? OR scryfall_id = ? LIMIT 1", (oracle_id, oracle_id)
    ).fetchone()
    return row["name"] if row else oracle_id


def check_cards(conn: sqlite3.Connection, lines: list[str]) -> dict[str, Any]:
    """Check a decklist (or plain card names) against the library."""
    owned, missing, ambiguous = [], [], []
    for raw in lines:
        raw = raw.strip()
        if not raw or raw.startswith(("#", "//")) or raw.endswith(":"):
            continue
        m = _DECKLIST_LINE.match(raw)
        wanted = int(m["qty"]) if m and m["qty"] else 1
        name = (m["name"] if m else raw).strip()
        rows = conn.execute(
            "SELECT scryfall_id, name, oracle_id FROM cards WHERE name = ? COLLATE NOCASE "
            "OR printed_name = ? COLLATE NOCASE OR name LIKE ? COLLATE NOCASE OR oracle_id IN (SELECT o.oracle_id FROM oracle_cards o WHERE o.name_fr = ? COLLATE NOCASE)",
            (name, name, f"{name} // %", name),
        ).fetchall()
        names = {r["name"] for r in rows}
        if len(names) > 1:
            ambiguous.append({"input": raw, "matches": sorted(names)})
            continue
        if not rows:
            missing.append({"name": name, "wanted": wanted})
            continue
        locs = _locations(conn, [r["scryfall_id"] for r in rows])
        have = sum(loc["quantity"] for r in rows for loc in locs.get(r["scryfall_id"], []))
        item = {"name": rows[0]["name"], "wanted": wanted, "owned": have,
                "locations": [loc for r in rows for loc in locs.get(r["scryfall_id"], [])]}
        (owned if have >= wanted else missing).append(item)
    return {"owned": owned, "missing": missing, "ambiguous": ambiguous,
            "summary": {"owned": len(owned), "missing": len(missing), "ambiguous": len(ambiguous)}}


def library_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    totals = conn.execute(
        "SELECT COUNT(DISTINCT COALESCE(c.oracle_id, c.name)) AS unique_cards, SUM(e.copies_here) AS copies, "
        "ROUND(SUM(COALESCE(c.price_eur, 0) * e.copies_here), 2) AS value_eur "
        "FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.copies_here > 0"
    ).fetchone()
    by_identity = conn.execute(
        "SELECT CASE WHEN c.color_identity = '' THEN 'C' ELSE c.color_identity END AS ci, SUM(e.copies_here) AS n "
        "FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.copies_here > 0 "
        "GROUP BY ci ORDER BY n DESC"
    ).fetchall()
    type_counts: dict[str, int] = {}
    for r in conn.execute(
        "SELECT c.type_line, SUM(e.copies_here) AS n FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id "
        "WHERE e.copies_here > 0 GROUP BY c.type_line"
    ):
        cat = type_category(r["type_line"])
        type_counts[cat] = type_counts.get(cat, 0) + r["n"]
    last_run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    return _compact({
        "unique_cards": totals["unique_cards"] or 0,
        "copies": totals["copies"] or 0,
        "value_eur": totals["value_eur"] or 0,
        "by_color_identity": {r["ci"]: r["n"] for r in by_identity},
        "by_type": dict(sorted(type_counts.items(), key=lambda kv: -kv[1])),
        "sources": conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
        "last_sync": dict(last_run) if last_run else None,
    })


def role_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Owned copies per functional tag (Scryfall Tagger), most common first."""
    rows = conn.execute(
        "SELECT ct.tag, SUM(e.copies_here) AS n FROM card_tags ct "
        "JOIN cards c ON c.oracle_id = ct.oracle_id JOIN entries e ON e.scryfall_id = c.scryfall_id "
        "WHERE e.copies_here > 0 GROUP BY ct.tag ORDER BY n DESC"
    ).fetchall()
    return {r["tag"]: r["n"] for r in rows}
