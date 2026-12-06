"""Wishlist, price alerts, in-app notifications and Web Push to the installed app."""

from __future__ import annotations

import base64
import json
import logging
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .db import Database, utcnow

log = logging.getLogger(__name__)

DEFAULT_SETTINGS = {
    "alert_card_pct": 15.0,      # owned card moved by at least this % in a day…
    "alert_card_min_eur": 2.0,   # …and is worth at least this much
    "alert_value_pct": 3.0,      # whole collection moved by at least this % in a day
}


# --- settings ----------------------------------------------------------------------------------------

def get_settings(conn: sqlite3.Connection) -> dict[str, float]:
    values = dict(DEFAULT_SETTINGS)
    for r in conn.execute("SELECT key, value FROM app_settings"):
        if r["key"] in values:
            values[r["key"]] = float(r["value"])
    return values


def set_settings(conn: sqlite3.Connection, **values: float) -> dict[str, float]:
    for key, value in values.items():
        if key in DEFAULT_SETTINGS and value is not None:
            conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, str(float(value))))
    return get_settings(conn)


# --- wishlist --------------------------------------------------------------------------------------

def wishlist_add(conn: sqlite3.Connection, card: dict[str, Any], target_eur: float | None, note: str | None) -> dict:
    conn.execute(
        "INSERT INTO wishlist (oracle_id, name, target_eur, note, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (oracle_id) DO UPDATE SET target_eur = excluded.target_eur, note = COALESCE(excluded.note, note), "
        "notified_at = NULL",
        (card["oracle_id"], card["name"], target_eur, note, utcnow()),
    )
    return next(w for w in wishlist(conn) if w["oracle_id"] == card["oracle_id"])


def wishlist(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("""
        SELECT w.*, o.name_fr, o.price_eur, COALESCE(o.image_fr, o.image_url) AS image_url, o.mana_cost, o.color_identity,
               (SELECT SUM(e.copies_here) FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id
                WHERE c.oracle_id = w.oracle_id) AS owned
        FROM wishlist w LEFT JOIN oracle_cards o ON o.oracle_id = w.oracle_id ORDER BY w.created_at DESC
    """).fetchall()
    out = []
    for r in rows:
        item = {k: r[k] for k in ("id", "oracle_id", "name", "name_fr", "target_eur", "note", "price_eur",
                                  "image_url", "mana_cost", "color_identity", "created_at")}
        item["owned"] = r["owned"] or 0
        item["below_target"] = bool(r["target_eur"] is not None and r["price_eur"] is not None
                                    and r["price_eur"] <= r["target_eur"])
        out.append({k: v for k, v in item.items() if v is not None})
    return out


def wishlist_remove(conn: sqlite3.Connection, ref: str) -> bool:
    cur = conn.execute("DELETE FROM wishlist WHERE oracle_id = ? OR name = ? COLLATE NOCASE OR id = ?",
                       (ref, ref, int(ref) if str(ref).isdigit() else -1))
    return cur.rowcount > 0


# --- notifications -------------------------------------------------------------------------------

def notify(conn: sqlite3.Connection, kind: str, title: str, body: str, url: str | None = None) -> dict[str, Any] | None:
    """Create a notification unless the same one was already sent today."""
    today = date.today().isoformat()
    if conn.execute("SELECT 1 FROM notifications WHERE title = ? AND created_at >= ?", (title, today)).fetchone():
        return None
    nid = conn.execute("INSERT INTO notifications (created_at, kind, title, body, url) VALUES (?, ?, ?, ?, ?)",
                       (utcnow(), kind, title, body, url)).lastrowid
    return {"id": nid, "kind": kind, "title": title, "body": body, "url": url}


def notifications(conn: sqlite3.Connection, limit: int = 30, unread_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM notifications" + (" WHERE read = 0" if unread_only else "") + " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in conn.execute(sql, (limit,))]


def mark_read(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE notifications SET read = 1 WHERE read = 0")


def evaluate(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Run all alert rules on the latest price snapshot. Returns the new notifications."""
    from .prices import movers

    cfg = get_settings(conn)
    created: list[dict[str, Any]] = []
    eur = lambda v: f"{v:,.2f} €".replace(",", " ").replace(".", ",")  # noqa: E731

    moves = movers(conn, days=1, limit=50, min_price=cfg["alert_card_min_eur"])
    if moves.get("available"):
        for c in moves["gainers"] + moves["losers"]:
            if abs(c.get("change_pct") or 0) < cfg["alert_card_pct"]:
                continue
            name = c.get("name_fr") or c["name"]
            arrow = "↗" if c["change_eur"] > 0 else "↘"
            n = notify(conn, "card", f"{arrow} {name} {c['change_pct']:+.0f} %",
                       f"{eur(c['old_eur'])} → {eur(c['new_eur'])}" + (f" · ×{c['quantity']}" if c["quantity"] > 1 else ""),
                       "/prices?days=1#movers")
            if n:
                created.append(n)

    for w in wishlist(conn):
        if not w["below_target"]:
            continue
        row = conn.execute("SELECT notified_at FROM wishlist WHERE id = ?", (w["id"],)).fetchone()
        if row["notified_at"] and row["notified_at"] >= (date.today() - timedelta(days=7)).isoformat():
            continue
        n = notify(conn, "wishlist", f"🎯 {w.get('name_fr') or w['name']} à {eur(w['price_eur'])}",
                   f"Sous ton prix cible de {eur(w['target_eur'])}.", "/prices#wishlist")
        if n:
            conn.execute("UPDATE wishlist SET notified_at = ? WHERE id = ?", (utcnow(), w["id"]))
            created.append(n)

    series = conn.execute("SELECT day, value_eur FROM value_history ORDER BY day DESC LIMIT 2").fetchall()
    if len(series) == 2 and series[1]["value_eur"]:
        pct = (series[0]["value_eur"] - series[1]["value_eur"]) / series[1]["value_eur"] * 100
        if abs(pct) >= cfg["alert_value_pct"]:
            n = notify(conn, "value", f"Collection {pct:+.1f} %",
                       f"{eur(series[1]['value_eur'])} → {eur(series[0]['value_eur'])}", "/prices")
            if n:
                created.append(n)
    return created


# --- cards that become free for a deck or a draft ----------------------------------------------------

def free_copies(conn: sqlite3.Connection, sources: set[int] | None = None) -> dict[str, int]:
    """oracle_id -> copies sitting free in boxes/binders (no deck took them), only in `sources` when given."""
    out: dict[str, int] = {}
    for r in conn.execute(
            "SELECT c.oracle_id, e.source_id, SUM(e.copies_here) AS n FROM entries e "
            "JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id "
            "WHERE s.kind = 'list' AND e.copies_here > 0 AND c.oracle_id IS NOT NULL "
            "GROUP BY c.oracle_id, e.source_id"):
        if sources is None or r["source_id"] in sources:
            out[r["oracle_id"]] = out.get(r["oracle_id"], 0) + r["n"]
    return out


def _card_list(names: list[str], limit: int = 4) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" et {len(names) - limit} autre(s)" if len(names) > limit else "")


def newly_free_for_decks(conn: sqlite3.Connection, free_before: dict[str, int],
                         known_sources: set[int]) -> list[dict[str, Any]]:
    """After a sync: a card had no free copy in the boxes/binders and now has one (bought, or taken out of another
    deck), and a deck still misses it (slot not taken from the collection) or a draft lists it. One notification
    per deck/draft. Only the sources synced before this run count: a binder just added or discovered brings its
    whole content at once, which is no news."""
    from .analysis import parse_decklist

    if not known_sources:
        return []
    now_free = free_copies(conn, known_sources)
    new = sorted(o for o, n in now_free.items() if n > 0 and not free_before.get(o))
    if not new:
        return []
    cards: dict[str, dict[str, Any]] = {}
    for i in range(0, len(new), 400):
        batch = new[i:i + 400]
        for r in conn.execute(
                "SELECT c.oracle_id, c.name, o.name_fr, COALESCE(s.name, 'classeur') AS binder FROM entries e "
                "JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id "
                "LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
                "WHERE s.kind = 'list' AND e.copies_here > 0 AND c.type_line NOT LIKE '%Basic%' "
                f"AND c.oracle_id IN ({', '.join('?' * len(batch))}) ORDER BY s.name", batch):
            card = cards.setdefault(r["oracle_id"], {"name": r["name"], "label": r["name_fr"] or r["name"],
                                                     "binders": []})
            if r["binder"] not in card["binders"]:
                card["binders"].append(r["binder"])
    if not cards:
        return []

    wanted: dict[tuple[str, int], dict[str, Any]] = {}  # (kind, id) -> {"name", "url", "cards": [oracle_id]}
    ids = sorted(cards)
    for r in conn.execute(
            "SELECT s.id, COALESCE(s.name, s.url) AS name, c.oracle_id FROM entries e "
            "JOIN cards c ON c.scryfall_id = e.scryfall_id JOIN sources s ON s.id = e.source_id "
            f"WHERE s.kind = 'deck' AND e.board != 'maybeboard' AND c.oracle_id IN ({', '.join('?' * len(ids))}) "
            "GROUP BY s.id, c.oracle_id HAVING SUM(e.quantity - MIN(e.quantity, COALESCE(e.copies_here, 0))) > 0",
            ids):
        target = wanted.setdefault(("deck", r["id"]), {"name": r["name"], "url": f"/sources/{r['id']}", "cards": []})
        target["cards"].append(r["oracle_id"])

    by_name: dict[str, str] = {}
    for oid, card in cards.items():
        for name in (card["name"], card["name"].split(" // ")[0], card["label"]):
            by_name[name.casefold()] = oid
    synced = {r["url"] for r in conn.execute("SELECT url FROM sources")}
    for d in conn.execute("SELECT id, name, commander, decklist, mythic_url FROM drafts"):
        if d["mythic_url"] and d["mythic_url"].rstrip("/") in synced:
            continue  # it is a synced deck now: the deck itself says what it misses
        names = [name for _, name, board in parse_decklist(d["decklist"]) if board != "maybeboard"]
        found = {by_name[n.casefold()] for n in names + [d["commander"] or ""] if n.casefold() in by_name}
        if found:
            wanted[("draft", d["id"])] = {"name": d["name"], "url": f"/drafts/{d['id']}", "cards": sorted(found)}

    created: list[dict[str, Any]] = []
    for (kind, _), target in sorted(wanted.items(), key=lambda kv: kv[1]["name"].casefold()):
        found = sorted(target["cards"], key=lambda o: cards[o]["label"].casefold())
        labels = [cards[o]["label"] for o in found]
        if len(found) == 1:
            title = f"{labels[0]} est libre pour {target['name']}"
        else:
            title = f"{target['name']} : {len(found)} cartes manquantes sont libres"
        where = _card_list([f"{cards[o]['label']} ({', '.join(cards[o]['binders'])})" for o in found])
        hint = ("Sur la page du deck : « Prendre les cartes dans mes classeurs »." if kind == "deck"
                else "Elles sont dans ta collection, prêtes pour ce brouillon.")
        n = notify(conn, "deck", title, f"Dans tes classeurs : {where}. {hint}", target["url"])
        if n:
            created.append(n)
    return created


# --- Web Push ------------------------------------------------------------------------------------

class Push:
    """Web Push (VAPID) to the devices where the app was installed and notifications allowed."""

    def __init__(self, db: Database, data_dir: Path, contact: str):
        self.db = db
        self.key_path = data_dir / "vapid_private.pem"
        self.contact = contact

    def _vapid(self):
        from py_vapid import Vapid02

        if not self.key_path.exists():
            v = Vapid02()
            v.generate_keys()
            v.save_key(str(self.key_path))
        return Vapid02.from_file(str(self.key_path))

    def public_key(self) -> str:
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        raw = self._vapid().public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    def subscribe(self, subscription: dict[str, Any]) -> None:
        endpoint = subscription.get("endpoint")
        keys = subscription.get("keys") or {}
        if not endpoint or not str(endpoint).startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
            raise ValueError("abonnement push invalide")
        with self.db.tx() as conn:
            conn.execute("INSERT INTO push_subscriptions (endpoint, keys, created_at) VALUES (?, ?, ?) "
                         "ON CONFLICT (endpoint) DO UPDATE SET keys = excluded.keys",
                         (endpoint, json.dumps(keys), utcnow()))

    def count(self) -> int:
        with self.db.tx() as conn:
            return conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]

    def send(self, notes: list[dict[str, Any]]) -> int:
        """Blocking (run in a thread). Returns the number of messages delivered."""
        if not notes:
            return 0
        from pywebpush import WebPushException, webpush

        with self.db.tx() as conn:
            subs = [dict(r) for r in conn.execute("SELECT * FROM push_subscriptions")]
        if not subs:
            return 0
        vapid = self._vapid()
        payload = json.dumps(notes[0] if len(notes) == 1 else {
            "title": f"CardBrain : {len(notes)} alertes", "body": " · ".join(n["title"] for n in notes[:4]),
            "url": "/prices"}, ensure_ascii=False)
        sent = 0
        for sub in subs:
            try:
                webpush({"endpoint": sub["endpoint"], "keys": json.loads(sub["keys"])}, payload,
                        vapid_private_key=vapid, vapid_claims={"sub": self.contact}, ttl=86400, timeout=10)
                sent += 1
            except WebPushException as exc:
                status = getattr(exc.response, "status_code", None)
                if status in (404, 410):  # subscription expired or revoked by the user
                    with self.db.tx() as conn:
                        conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (sub["endpoint"],))
                else:
                    log.warning("push failed (%s): %s", status, exc)
            except Exception as exc:  # network errors must not break the daily job
                log.warning("push failed: %s", exc)
        return sent
