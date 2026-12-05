"""Deck analysis: stats, roles, legality, Commander bracket, combos, prices and ownership."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .db import Database
from .external.http import ExternalError
from .external.scryfall import Scryfall, upsert_oracle_cards
from .external.spellbook import SPELLBOOK_BRACKET_TAGS, Spellbook, summarize_combo
from .library import TYPE_ORDER, _locations, type_category

COLORS = "WUBRG"
BOARD_HEADERS = {
    "commander": "commander", "commanders": "commander", "command zone": "commander",
    "deck": "main", "main": "main", "mainboard": "main", "maindeck": "main", "library": "main",
    "sideboard": "sideboard", "side": "sideboard", "sb": "sideboard",
    "maybeboard": "maybeboard", "maybe": "maybeboard", "considering": "maybeboard",
}
_LINE = re.compile(r"^\s*(?:(?P<qty>\d+)\s*x?\s+)?(?P<name>.+?)\s*$")
_TRAILER = re.compile(r"\s+(\([A-Za-z0-9]{2,6}\)(\s+\S+)?|\*[A-Z]+\*|#\S+|\[[^\]]*\])\s*$")

# Roles counted in the analysis, mapped to Scryfall Tagger tags, with a typical Commander target range.
ROLES: dict[str, tuple[tuple[str, ...], tuple[int, int] | None]] = {
    "ramp": (("ramp", "mana-rock", "mana-dork", "land-ramp", "cost-reducer"), (10, 14)),
    "card_draw": (("draw", "card-advantage", "wheel", "loot"), (10, 15)),
    "removal": (("removal", "creature-removal", "artifact-removal", "enchantment-removal",
                 "bounce"), (8, 12)),
    "board_wipes": (("board-wipe",), (2, 4)),
    "counterspells": (("counterspell",), None),
    "tutors": (("tutor",), None),
    "protection": (("protection",), None),
    "recursion": (("recursion", "reanimate"), None),
    "sac_outlets": (("sac-outlet",), None),
    "graveyard_hate": (("graveyard-hate",), (1, 3)),
    "win_conditions": (("alternate-win-condition",), None),
}
LAND_TARGET = (35, 38)
TYPICAL_DECK_SIZE = {"commander": 100, "brawl": 100, "duel": 100, "paupercommander": 100, "oathbreaker": 60}


@dataclass
class DeckEntry:
    name: str
    quantity: int
    board: str
    card: dict[str, Any] | None = None
    owned: int = 0
    locations: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Deck:
    entries: list[DeckEntry]
    format: str = "commander"
    source: dict[str, Any] | None = None
    unresolved: list[str] = field(default_factory=list)

    def board(self, *boards: str) -> list[DeckEntry]:
        return [e for e in self.entries if e.board in boards]

    @property
    def commanders(self) -> list[DeckEntry]:
        return self.board("commander")

    @property
    def playable(self) -> list[DeckEntry]:
        return self.board("commander", "main")


# --- decklist parsing -------------------------------------------------------------------------

def parse_decklist(text: str) -> list[tuple[int, str, str]]:
    """Parse Moxfield/Archidekt/MTGA-style text. Returns (quantity, name, board)."""
    out: list[tuple[int, str, str]] = []
    board = "main"
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = line.strip("/ ").rstrip(":").strip().lower()
        header = re.sub(r"\s*\(\d+\)$", "", header)
        if header in BOARD_HEADERS:
            board = BOARD_HEADERS[header]
            continue
        line_board = board
        if line.upper().startswith("SB:"):
            line, line_board = line[3:].strip(), "sideboard"
        if "*CMDR*" in line.upper():
            line_board = "commander"
        while True:
            stripped = _TRAILER.sub("", line)
            if stripped == line:
                break
            line = stripped
        m = _LINE.match(line)
        if not m or not m["name"]:
            continue
        out.append((int(m["qty"]) if m["qty"] else 1, m["name"].strip(), line_board))
    return out


# --- card resolution ---------------------------------------------------------------------------

_CARD_SQL = """
SELECT COALESCE(o.oracle_id, c.oracle_id) AS oracle_id, COALESCE(o.name, c.name) AS name, c.printed_name,
       COALESCE(o.mana_cost, c.mana_cost) AS mana_cost, COALESCE(o.cmc, c.cmc) AS cmc,
       COALESCE(o.type_line, c.type_line) AS type_line, COALESCE(o.oracle_text, c.oracle_text) AS oracle_text,
       COALESCE(o.colors, c.colors) AS colors, COALESCE(o.color_identity, c.color_identity) AS color_identity,
       COALESCE(o.legalities, c.legalities) AS legalities, COALESCE(o.game_changer, c.game_changer) AS game_changer,
       COALESCE(o.produced_mana, c.produced_mana) AS produced_mana, o.edhrec_rank, o.keywords,
       COALESCE(o.price_eur, c.price_eur) AS price_eur, o.name_fr AS name_fr,
       COALESCE(o.image_fr, c.image_url, o.image_url) AS image_url
"""


def _row_card(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["legalities"] = json.loads(d["legalities"]) if d.get("legalities") else {}
    d["keywords"] = json.loads(d["keywords"]) if d.get("keywords") else []
    return d


def _lookup_local(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    row = conn.execute(
        _CARD_SQL + " FROM cards c LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
        "WHERE c.name = ? COLLATE NOCASE OR c.printed_name = ? COLLATE NOCASE OR c.name LIKE ? COLLATE NOCASE "
        "LIMIT 1", (name, name, f"{name} // %"),
    ).fetchone()
    if row:
        return _row_card(row)
    row = conn.execute(
        _CARD_SQL.replace("c.printed_name", "NULL AS printed_name").replace("c.", "o.")
        + " FROM oracle_cards o WHERE o.name = ? COLLATE NOCASE OR o.name LIKE ? COLLATE NOCASE LIMIT 1",
        (name, f"{name} // %"),
    ).fetchone()
    return _row_card(row) if row else None


def ownership(conn: sqlite3.Connection, oracle_ids: list[str]) -> dict[str, tuple[int, list[dict[str, Any]]]]:
    """oracle_id -> (owned copies, locations)."""
    ids = [i for i in set(oracle_ids) if i]
    out: dict[str, tuple[int, list[dict[str, Any]]]] = {}
    for i in range(0, len(ids), 400):
        batch = ids[i:i + 400]
        rows = conn.execute(
            f"SELECT oracle_id, scryfall_id FROM cards WHERE oracle_id IN ({', '.join('?' * len(batch))})", batch
        ).fetchall()
        by_oracle: dict[str, list[str]] = {}
        for r in rows:
            by_oracle.setdefault(r["oracle_id"], []).append(r["scryfall_id"])
        locs = _locations(conn, [r["scryfall_id"] for r in rows])
        for oid, printings in by_oracle.items():
            loc_list = [loc for p in printings for loc in locs.get(p, [])]
            out[oid] = (sum(loc["quantity"] for loc in loc_list), loc_list)
    return out


def tags_by_oracle(conn: sqlite3.Connection, oracle_ids: list[str]) -> dict[str, set[str]]:
    ids = [i for i in set(oracle_ids) if i]
    out: dict[str, set[str]] = {}
    for i in range(0, len(ids), 500):
        batch = ids[i:i + 500]
        for r in conn.execute(
            f"SELECT oracle_id, tag FROM card_tags WHERE oracle_id IN ({', '.join('?' * len(batch))})", batch
        ):
            out.setdefault(r["oracle_id"], set()).add(r["tag"])
    return out


class DeckAnalyzer:
    def __init__(self, db: Database, scryfall: Scryfall, spellbook: Spellbook):
        self.db = db
        self.scryfall = scryfall
        self.spellbook = spellbook

    # --- loading ---------------------------------------------------------------------------------

    async def from_source(self, ref: str | int) -> Deck | None:
        from .library import _resolve_source

        with self.db.tx() as conn:
            src = _resolve_source(conn, ref)
            if not src:
                return None
            fmt_row = conn.execute("SELECT format_name FROM decks WHERE source_id = ?", (src["id"],)).fetchone()
            rows = conn.execute(
                "SELECT e.board, SUM(e.quantity) AS qty, c.oracle_id, c.name FROM entries e "
                "JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.source_id = ? "
                "GROUP BY e.board, COALESCE(c.oracle_id, c.name)", (src["id"],),
            ).fetchall()
        fmt = _format_key(fmt_row["format_name"]) if fmt_row and fmt_row["format_name"] else "commander"
        board_map = {"binder": "main"}
        entries = [DeckEntry(r["name"], r["qty"], board_map.get(r["board"], r["board"])) for r in rows]
        deck = Deck(entries, format=fmt, source={"id": src["id"], "name": src["name"], "url": src["url"]})
        await self._resolve(deck)
        return deck

    async def from_text(self, decklist: str, commander: str | None = None, fmt: str = "commander") -> Deck:
        parsed = parse_decklist(decklist)
        entries: list[DeckEntry] = []
        seen: dict[tuple[str, str], DeckEntry] = {}
        for qty, name, board in parsed:
            key = (name.lower(), board)
            if key in seen:
                seen[key].quantity += qty
                continue
            entry = DeckEntry(name, qty, board)
            seen[key] = entry
            entries.append(entry)
        if commander:
            for cmd_name in [c.strip() for c in commander.split("+") if c.strip()]:
                existing = next((e for e in entries if e.name.lower() == cmd_name.lower()), None)
                if existing:
                    existing.board = "commander"
                    existing.quantity = 1
                else:
                    entries.insert(0, DeckEntry(cmd_name, 1, "commander"))
        deck = Deck(entries, format=_format_key(fmt))
        await self._resolve(deck)
        return deck

    async def _resolve(self, deck: Deck) -> None:
        pending: list[DeckEntry] = []
        with self.db.tx() as conn:
            for e in deck.entries:
                e.card = _lookup_local(conn, e.name)
                if e.card is None or e.card.get("oracle_id") is None:
                    pending.append(e)
        if pending:
            try:
                found, _missing = await self.scryfall.collection([{"name": e.name} for e in pending])
            except ExternalError:
                found = []
            with self.db.tx() as conn:
                upsert_oracle_cards(conn, found)
            by_name: dict[str, dict[str, Any]] = {}
            for card in found:
                full = card["name"].lower()
                by_name[full] = card
                by_name[full.split(" // ")[0]] = card
            for e in pending:
                card = by_name.get(e.name.lower())
                if card:
                    e.card = card
                elif e.card is None:
                    deck.unresolved.append(e.name)
        for e in deck.entries:
            if e.card:
                e.name = e.card["name"]
        with self.db.tx() as conn:
            owned = ownership(conn, [e.card["oracle_id"] for e in deck.entries if e.card])
        for e in deck.entries:
            if e.card and e.card.get("oracle_id") in owned:
                e.owned, e.locations = owned[e.card["oracle_id"]]

    # --- analysis -------------------------------------------------------------------------------

    async def analyze(self, deck: Deck, *, combos: bool = True, bracket: bool = True) -> dict[str, Any]:
        playable = [e for e in deck.playable if e.card]
        nonland = [e for e in playable if "Land" not in (e.card.get("type_line") or "").split("//")[0]]
        lands = [e for e in playable if e not in nonland]
        identity = _identity(deck)
        with self.db.tx() as conn:
            tags = tags_by_oracle(conn, [e.card["oracle_id"] for e in playable])
            tags_loaded = conn.execute("SELECT COUNT(*) FROM tag_refresh").fetchone()[0] > 0

        result: dict[str, Any] = {
            "source": deck.source,
            "format": deck.format,
            "commanders": [e.name for e in deck.commanders],
            "color_identity": identity or "C",
            "counts": {
                "total": sum(e.quantity for e in deck.playable),
                "lands": sum(e.quantity for e in lands),
                "nonland": sum(e.quantity for e in nonland),
                "sideboard": sum(e.quantity for e in deck.board("sideboard")),
                "maybeboard": sum(e.quantity for e in deck.board("maybeboard")),
            },
            "types": _type_counts(playable),
            "mana_curve": _curve(nonland),
            "average_mana_value": _avg_mv(nonland),
            "color_pips": _pips(nonland),
            "mana_sources": _sources(playable, tags),
            "roles": _roles(playable, tags, tags_loaded),
            "legality": _legality(deck, identity),
            "ownership": _ownership_summary(deck),
        }
        if deck.unresolved:
            result["unresolved_cards"] = deck.unresolved

        cmd_names = [e.name for e in deck.commanders]
        main_names = [e.name for e in deck.board("main") if e.card]
        if bracket:
            result["bracket"] = await self._bracket(deck, cmd_names, main_names, tags)
        if combos:
            result["combos"] = await self.combos(cmd_names, main_names)
        return result

    async def _bracket(self, deck: Deck, cmd: list[str], main: list[str], tags: dict[str, set[str]]) -> dict[str, Any]:
        playable = [e for e in deck.playable if e.card]
        game_changers = [e.name for e in playable if e.card.get("game_changer")]
        mld = [e.name for e in playable if "mass-land-denial" in tags.get(e.card["oracle_id"], set())]
        extra_turns = [e.name for e in playable if "extra-turn" in tags.get(e.card["oracle_id"], set())]
        tutors = [e.name for e in playable if "tutor" in tags.get(e.card["oracle_id"], set())]
        two_card: list[dict[str, Any]] = []
        spellbook_tag = None
        source = "local"
        try:
            est = await self.spellbook.estimate_bracket(cmd, main)
            source = "commander-spellbook"
            spellbook_tag = SPELLBOOK_BRACKET_TAGS.get(est.get("bracketTag", ""), est.get("bracketTag"))
            cards = est.get("cards") or []
            game_changers = sorted({c["card"]["name"] for c in cards if c.get("gameChanger")} | set(game_changers))
            mld = sorted({c["card"]["name"] for c in cards if c.get("massLandDenial")} | set(mld))
            extra_turns = sorted({c["card"]["name"] for c in cards if c.get("extraTurn")} | set(extra_turns))
            for cv in est.get("combos") or []:
                if cv.get("definitelyTwoCard") or cv.get("arguablyTwoCard"):
                    combo = summarize_combo(cv.get("combo") or {})
                    two_card.append({"cards": combo.get("cards"), "produces": combo.get("produces", [])[:3],
                                     "url": combo.get("url")})
        except ExternalError as exc:
            spellbook_tag = f"indisponible ({exc})"

        reasons: list[str] = []
        level = 2
        if game_changers:
            if len(game_changers) > 3:
                level = max(level, 4)
                reasons.append(f"{len(game_changers)} game changers (plus de 3 → bracket 4+)")
            else:
                level = max(level, 3)
                reasons.append(f"{len(game_changers)} game changer(s) (1 à 3 → bracket 3)")
        if mld:
            level = max(level, 4)
            reasons.append("destruction massive de terrains → bracket 4+")
        if len(extra_turns) >= 2:
            level = max(level, 4)
            reasons.append("plusieurs tours supplémentaires (risque d'enchaînement) → bracket 4+")
        if two_card:
            level = max(level, 3)
            reasons.append("combo(s) infini(s) à 2 cartes → bracket 3 minimum, 4 si assemblables tôt")
        if level == 2:
            reasons.append("aucun game changer, MLD, enchaînement de tours ni combo à 2 cartes → bracket 1-2 "
                           "(1 si le deck est volontairement thématique/faible)")
        return {
            "minimum_bracket": level,
            "label": {2: "Core (1-2)", 3: "Upgraded (3)", 4: "Optimized (4+)"}[level],
            "reasons": reasons,
            "game_changers": game_changers,
            "mass_land_denial": mld,
            "extra_turns": extra_turns,
            "two_card_combos": two_card,
            "tutors": tutors,
            "spellbook_estimate": spellbook_tag,
            "source": source,
            "note": "Brackets Commander officiels (Wizards). Le minimum ne tient compte que des règles strictes ; "
                    "l'intention et la vitesse du deck comptent aussi.",
        }

    async def combos(self, commanders: list[str], main: list[str], limit: int = 12) -> dict[str, Any]:
        try:
            res = await self.spellbook.find_combos(commanders, main)
        except ExternalError as exc:
            return {"error": str(exc)}
        present = {n.lower() for n in commanders + main}
        included = [summarize_combo(v) for v in res.get("included") or []]
        almost_raw = [summarize_combo(v, missing_from={n for n in commanders + main}) for v in
                      (res.get("almostIncluded") or [])]
        # Ownership of the missing piece makes "one card away" combos actionable.
        missing_names = sorted({m for c in almost_raw for m in c.get("missing", [])})
        owned_missing = self._owned_by_name(missing_names)
        almost = []
        for c in almost_raw:
            c["missing"] = [m for m in c.get("missing", []) if m.lower() not in present]
            if not c["missing"]:
                continue
            c["missing_owned"] = {m: owned_missing.get(m.lower(), 0) for m in c["missing"]}
            almost.append(c)
        almost.sort(key=lambda c: (-int(all(v > 0 for v in c["missing_owned"].values())), -(c.get("popularity") or 0)))
        return {
            "identity": res.get("identity"),
            "included_count": len(included),
            "included": included[:limit],
            "one_card_away_count": len(almost),
            "one_card_away": almost[:limit],
            "note": "one_card_away est trié : d'abord les combos dont la carte manquante est dans ta bibliothèque.",
        }

    def _owned_by_name(self, names: list[str]) -> dict[str, int]:
        if not names:
            return {}
        out: dict[str, int] = {}
        with self.db.tx() as conn:
            for i in range(0, len(names), 400):
                batch = names[i:i + 400]
                for r in conn.execute(
                    f"SELECT lower(c.name) AS n, SUM(e.copies_here) AS q FROM cards c JOIN entries e "
                    f"ON e.scryfall_id = c.scryfall_id WHERE lower(c.name) IN ({', '.join('?' * len(batch))}) "
                    "AND e.copies_here > 0 GROUP BY lower(c.name)", [n.lower() for n in batch],
                ):
                    out[r["n"]] = r["q"]
        return out


# --- helpers ----------------------------------------------------------------------------------

def _format_key(name: str) -> str:
    n = (name or "").lower()
    if "commander" in n or "edh" in n:
        return "paupercommander" if "pauper" in n else ("duel" if "duel" in n else "commander")
    return re.sub(r"[^a-z]", "", n) or "commander"


def _identity(deck: Deck) -> str:
    source = deck.commanders or deck.playable
    letters = {ch for e in source if e.card for ch in (e.card.get("color_identity") or "")}
    return "".join(c for c in COLORS if c in letters)


def _type_counts(entries: list[DeckEntry]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for e in entries:
        counts[type_category(e.card.get("type_line"))] += e.quantity
    return {t: counts[t] for t in (*TYPE_ORDER, "Other") if counts[t]}


def _curve(nonland: list[DeckEntry]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for e in nonland:
        mv = int(e.card.get("cmc") or 0)
        counts["7+" if mv >= 7 else str(mv)] += e.quantity
    return {k: counts[k] for k in ("0", "1", "2", "3", "4", "5", "6", "7+") if counts[k]}


def _avg_mv(nonland: list[DeckEntry]) -> float | None:
    total = sum(e.quantity for e in nonland)
    return round(sum((e.card.get("cmc") or 0) * e.quantity for e in nonland) / total, 2) if total else None


def _pips(nonland: list[DeckEntry]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for e in nonland:
        for sym in re.findall(r"\{([^}]+)\}", e.card.get("mana_cost") or ""):
            for part in sym.split("/"):
                if part in COLORS:
                    counts[part] += e.quantity
    return {c: counts[c] for c in COLORS if counts[c]}


def _sources(entries: list[DeckEntry], tags: dict[str, set[str]]) -> dict[str, Any]:
    by_color: Counter[str] = Counter()
    lands_by_color: Counter[str] = Counter()
    for e in entries:
        produced = e.card.get("produced_mana") or ""
        is_land = "Land" in (e.card.get("type_line") or "").split("//")[0]
        is_ramp = bool(tags.get(e.card.get("oracle_id"), set()) & {"mana-rock", "mana-dork", "ramp"})
        if not (is_land or is_ramp):
            continue
        for ch in produced:
            if ch in COLORS:
                by_color[ch] += e.quantity
                if is_land:
                    lands_by_color[ch] += e.quantity
    return {"lands_by_color": dict(lands_by_color), "all_sources_by_color": dict(by_color)}


def _roles(entries: list[DeckEntry], tags: dict[str, set[str]], tags_loaded: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for role, (role_tags, target) in ROLES.items():
        cards = [e.name for e in entries if tags.get(e.card.get("oracle_id"), set()) & set(role_tags)]
        item: dict[str, Any] = {"count": len(cards), "cards": cards}
        if target:
            lo, hi = target
            item["typical_commander_range"] = f"{lo}-{hi}"
            if len(cards) < lo:
                item["assessment"] = "bas"
            elif len(cards) > hi:
                item["assessment"] = "élevé"
        out[role] = item
    if not tags_loaded:
        out["warning"] = "Les tags Scryfall ne sont pas encore chargés : les rôles sont incomplets."
    return out


def _legality(deck: Deck, identity: str) -> dict[str, Any]:
    fmt = deck.format
    issues: list[str] = []
    playable = [e for e in deck.playable if e.card]
    expected = TYPICAL_DECK_SIZE.get(fmt)
    total = sum(e.quantity for e in deck.playable)
    if expected and total != expected:
        issues.append(f"{total} cartes au lieu de {expected}")
    if fmt in TYPICAL_DECK_SIZE and fmt != "oathbreaker":
        if not deck.commanders:
            issues.append("aucun commandant indiqué")
        for e in playable:
            type_line = e.card.get("type_line") or ""
            unlimited = "any number of cards named" in (e.card.get("oracle_text") or "")
            if e.quantity > 1 and "Basic" not in type_line and not unlimited:
                issues.append(f"{e.name} ×{e.quantity} (singleton)")
        if deck.commanders:
            outside = [e.name for e in playable if set(e.card.get("color_identity") or "") - set(identity)]
            if outside:
                issues.append("hors identité couleur : " + ", ".join(outside))
    not_legal = [f"{e.name} ({e.card['legalities'].get(fmt)})" for e in playable
                 if e.card.get("legalities") and e.card["legalities"].get(fmt) not in (None, "legal", "restricted")]
    if not_legal:
        issues.append("non légal en " + fmt + " : " + ", ".join(not_legal))
    return {"legal": not issues, "issues": issues}


def _ownership_summary(deck: Deck) -> dict[str, Any]:
    playable = deck.playable
    missing = []
    for e in playable:
        lacking = e.quantity - e.owned
        if lacking > 0:
            price = (e.card or {}).get("price_eur")
            missing.append({"name": e.name, "quantity": lacking, "price_eur": price})
    total_value = sum(((e.card or {}).get("price_eur") or 0) * e.quantity for e in playable)
    missing_value = sum((m["price_eur"] or 0) * m["quantity"] for m in missing)
    owned = sum(min(e.owned, e.quantity) for e in playable)
    in_other_decks = sorted({loc["source"] for e in playable for loc in e.locations
                             if loc.get("kind") == "deck" and (not deck.source or loc.get("source_id") != deck.source["id"])})
    return {
        "owned_cards": owned,
        "total_cards": sum(e.quantity for e in playable),
        "missing": sorted(missing, key=lambda m: -(m["price_eur"] or 0)),
        "missing_cost_eur": round(missing_value, 2),
        "deck_value_eur": round(total_value, 2),
        "cards_also_in_decks": in_other_decks,
    }
