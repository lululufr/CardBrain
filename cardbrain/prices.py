"""Price history of the owned library: value over time, movers, valuable cards, per-card history.

Prices come from the daily Scryfall snapshot (`price_history`, Cardmarket EUR). A copy is valued with
its finish (foil/etched -> foil price), falling back to the other finish, then to the Mythic price.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

# Unit price of an entry `e` (joined with `cards c` and `price_history ph` for the wanted day).
UNIT_PRICE_SQL = (
    "CASE WHEN e.finish IN ('foil', 'etched') THEN COALESCE(ph.eur_foil, ph.eur, c.price_eur) "
    "ELSE COALESCE(ph.eur, ph.eur_foil, c.price_eur) END"
)


def _latest_day(conn: sqlite3.Connection) -> str | None:
    return conn.execute("SELECT MAX(day) FROM price_history").fetchone()[0]


def _reference_day(conn: sqlite3.Connection, latest: str, days: int) -> str | None:
    """Snapshot closest to `days` ago (the oldest one if history is shorter)."""
    target = (date.fromisoformat(latest) - timedelta(days=days)).isoformat()
    row = conn.execute("SELECT MAX(day) FROM price_history WHERE day <= ?", (target,)).fetchone()
    if row[0]:
        return row[0]
    oldest = conn.execute("SELECT MIN(day) FROM price_history").fetchone()[0]
    return oldest if oldest and oldest < latest else None


def _fr_day(day: str) -> str:
    y, m, d = day.split("-")
    return f"{d}/{m}/{y}"


def value_series(conn: sqlite3.Connection, days: int = 90) -> list[dict[str, Any]]:
    since = (date.today() - timedelta(days=days)).isoformat()
    return [dict(r) for r in conn.execute(
        "SELECT day, value_eur, copies, unique_cards FROM value_history WHERE day >= ? ORDER BY day", (since,))]


def _owned_prices(conn: sqlite3.Connection, day: str) -> list[sqlite3.Row]:
    return conn.execute(f"""
        SELECT c.scryfall_id, c.oracle_id, c.color_identity, c.name, COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END) AS name_fr,
               c.set_code, c.collector_number, COALESCE(o.image_fr, c.image_url, o.image_url) AS image_url, e.finish,
               SUM(e.copies_here) AS quantity, {UNIT_PRICE_SQL} AS price,
               GROUP_CONCAT(DISTINCT COALESCE(s.name, s.url)) AS sources,
               MAX(s.kind = 'deck') AS in_deck, MAX(s.kind = 'list') AS in_binder
        FROM entries e
        JOIN cards c ON c.scryfall_id = e.scryfall_id
        JOIN sources s ON s.id = e.source_id
        LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
        LEFT JOIN price_history ph ON ph.scryfall_id = e.scryfall_id AND ph.day = ?
        WHERE e.copies_here > 0
        GROUP BY c.scryfall_id, CASE WHEN e.finish IN ('foil', 'etched') THEN 1 ELSE 0 END
    """, (day,)).fetchall()


def _card(r: sqlite3.Row, **extra: Any) -> dict[str, Any]:
    out = {
        "name": r["name"], "name_fr": r["name_fr"] if r["name_fr"] and r["name_fr"] != r["name"] else None,
        "set": r["set_code"], "number": r["collector_number"],
        "foil": True if r["finish"] in ("foil", "etched") else None, "quantity": r["quantity"],
        "where": r["sources"], "image_url": r["image_url"],
        # Admin UI only (card sheet link, colored placeholder): dropped by _without_ui for the MCP tools.
        "oracle_id": r["oracle_id"], "colors": r["color_identity"], **extra,
    }
    return {k: v for k, v in out.items() if v is not None}


def _without_ui(card: dict[str, Any]) -> dict[str, Any]:
    for key in ("image_url", "oracle_id", "colors"):
        card.pop(key, None)
    return card


def _series_for(conn: sqlite3.Connection, scryfall_id: str, foil: bool, since: str) -> list[float]:
    col = "COALESCE(eur_foil, eur)" if foil else "COALESCE(eur, eur_foil)"
    return [r[0] for r in conn.execute(
        f"SELECT {col} FROM price_history WHERE scryfall_id = ? AND day >= ? AND {col} IS NOT NULL ORDER BY day",
        (scryfall_id, since))]


def movers(conn: sqlite3.Connection, days: int = 7, limit: int = 10, min_price: float = 0.5,
           images: bool = False) -> dict[str, Any]:
    latest = _latest_day(conn)
    if not latest:
        return {"available": False, "message": "Aucun relevé de prix pour l'instant."}
    ref = _reference_day(conn, latest, days)
    if not ref:
        return {"available": False, "since": latest,
                "message": f"Un seul relevé de prix ({_fr_day(latest)}) : les variations apparaîtront dès demain."}
    now = {(r["scryfall_id"], r["finish"] in ("foil", "etched")): r for r in _owned_prices(conn, latest)}
    before = {(r["scryfall_id"], r["finish"] in ("foil", "etched")): r["price"] for r in _owned_prices(conn, ref)}
    changes = []
    for key, r in now.items():
        old, new = before.get(key), r["price"]
        if old is None or new is None or max(old, new) < min_price or old == new:
            continue
        delta = new - old
        changes.append((delta * r["quantity"], r, old, new, delta))
    def fmt(item):
        impact, r, old, new, delta = item
        card = _card(r, old_eur=round(old, 2), new_eur=round(new, 2), change_eur=round(delta, 2),
                     change_pct=round(delta / old * 100, 1) if old else None, impact_eur=round(impact, 2))
        if images:
            card["series"] = _series_for(conn, r["scryfall_id"], bool(card.get("foil")), ref)
        else:
            _without_ui(card)
        return card
    gainers = sorted((c for c in changes if c[0] > 0), key=lambda c: -c[0])[:limit]
    losers = sorted((c for c in changes if c[0] < 0), key=lambda c: c[0])[:limit]
    return {
        "available": True, "from": ref, "to": latest, "days": (date.fromisoformat(latest) - date.fromisoformat(ref)).days,
        "gainers": [fmt(c) for c in gainers], "losers": [fmt(c) for c in losers],
        "net_change_eur": round(sum(c[0] for c in changes), 2),
    }


def most_valuable(conn: sqlite3.Connection, limit: int = 15, binder_only: bool = False,
                  images: bool = False) -> list[dict[str, Any]]:
    latest = _latest_day(conn) or date.today().isoformat()
    rows = [r for r in _owned_prices(conn, latest) if r["price"] and (not binder_only or r["in_binder"])]
    rows.sort(key=lambda r: -(r["price"] * r["quantity"]))
    out = []
    for r in rows[:limit]:
        card = _card(r, unit_eur=round(r["price"], 2), total_eur=round(r["price"] * r["quantity"], 2),
                     in_deck=bool(r["in_deck"]) or None)
        if not images:
            _without_ui(card)
        out.append(card)
    return out


def card_history(conn: sqlite3.Connection, ref: str) -> dict[str, Any] | None:
    rows = conn.execute(
        "SELECT DISTINCT c.scryfall_id, c.name, c.set_code, c.collector_number, c.oracle_id FROM cards c "
        "LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
        "WHERE c.name = ? COLLATE NOCASE OR c.printed_name = ? COLLATE NOCASE OR o.name_fr = ? COLLATE NOCASE "
        "OR c.name LIKE ? COLLATE NOCASE", (ref, ref, ref, f"{ref} // %"),
    ).fetchall()
    if not rows:
        return None
    printings = []
    for r in rows:
        series = [dict(p) for p in conn.execute(
            "SELECT day, eur, eur_foil, usd FROM price_history WHERE scryfall_id = ? ORDER BY day", (r["scryfall_id"],))]
        qty = conn.execute(
            "SELECT SUM(copies_here), GROUP_CONCAT(DISTINCT finish) FROM entries WHERE scryfall_id = ? "
            "AND copies_here > 0",
            (r["scryfall_id"],)).fetchone()
        printings.append({"set": r["set_code"], "number": r["collector_number"], "owned": qty[0],
                          "finishes": qty[1], "history": series})
    return {"name": rows[0]["name"], "printings": printings,
            "note": "Prix Cardmarket (EUR) relevés chaque jour via Scryfall depuis le début du suivi."}


def report(conn: sqlite3.Connection, days: int = 7, limit: int = 10) -> dict[str, Any]:
    series = value_series(conn, days=max(days, 30) * 3)
    current = series[-1] if series else None
    first = conn.execute("SELECT MIN(day) FROM value_history").fetchone()[0]

    def change_over(n: int) -> dict[str, Any] | None:
        if not current:
            return None
        target = (date.fromisoformat(current["day"]) - timedelta(days=n)).isoformat()
        past = [s for s in series if s["day"] <= target] or [series[0]]
        ref = past[-1]
        if ref["day"] == current["day"]:
            return None
        delta = current["value_eur"] - ref["value_eur"]
        return {"since": ref["day"], "change_eur": round(delta, 2),
                "change_pct": round(delta / ref["value_eur"] * 100, 1) if ref["value_eur"] else None}

    return {
        "value_eur": current["value_eur"] if current else None,
        "as_of": current["day"] if current else None,
        "tracking_since": first,
        "change_7d": change_over(7),
        "change_30d": change_over(30),
        "movers": movers(conn, days=days, limit=limit),
        "most_valuable": most_valuable(conn, limit=limit),
        "valuable_in_binders": most_valuable(conn, limit=limit, binder_only=True),
        "value_by_source": value_by_source(conn),
        "value_series": [{"day": s["day"], "value_eur": s["value_eur"]} for s in series[-60:]],
        "note": ("Prix Cardmarket (tendance, EUR) via Scryfall, un relevé par jour. Les variations ne sont "
                 "disponibles qu'à partir du deuxième jour de suivi."),
    }


def value_by_source(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    latest = _latest_day(conn) or date.today().isoformat()
    rows = conn.execute(f"""
        SELECT s.id, COALESCE(s.name, s.url) AS name, s.kind, SUM(e.copies_here) AS copies,
               ROUND(SUM(e.copies_here * COALESCE({UNIT_PRICE_SQL}, 0)), 2) AS value
        FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id
        LEFT JOIN price_history ph ON ph.scryfall_id = e.scryfall_id AND ph.day = ?
        WHERE e.copies_here > 0
        GROUP BY s.id ORDER BY value DESC
    """, (latest,)).fetchall()
    return [dict(r) for r in rows]


def oracle_history(conn: sqlite3.Connection, oracle_id: str) -> list[dict[str, Any]]:
    """Per owned printing of a card: label + daily EUR series (foil price for foil copies)."""
    out = []
    rows = conn.execute(
        "SELECT DISTINCT c.scryfall_id, c.set_code, c.collector_number, "
        "MAX(e.finish IN ('foil', 'etched')) AS foil FROM cards c JOIN entries e ON e.scryfall_id = c.scryfall_id "
        "WHERE c.oracle_id = ? AND e.copies_here > 0 GROUP BY c.scryfall_id", (oracle_id,)).fetchall()
    for r in rows:
        col = "COALESCE(eur_foil, eur)" if r["foil"] else "COALESCE(eur, eur_foil)"
        series = [{"day": p[0], "value": p[1]} for p in conn.execute(
            f"SELECT day, {col} FROM price_history WHERE scryfall_id = ? AND {col} IS NOT NULL ORDER BY day",
            (r["scryfall_id"],))]
        label = f"{(r['set_code'] or '').upper()} {r['collector_number'] or ''}".strip() + (" foil" if r["foil"] else "")
        out.append({"label": label, "series": series})
    return out
