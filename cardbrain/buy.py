"""Purchase watch ("Achat"): Magic cards listed on Vinted, checked against Cardmarket prices and the user's needs.

A scan spends a small budget of anonymous Vinted searches (a few requests, every few hours):
- general searches ("magic", "mtg"...): the newest single cards, a second page only when the first one was all new;
- targeted searches for the cards the user needs (missing from their decks or drafts, wishlist), the least recently
  searched first, so every card comes round in turn without ever raising the request count.
Each listing title is matched to a card name, then valued with Scryfall's Cardmarket prices (the printing the title
names, else the cheapest one: never an optimistic guess) and kept when:
- it is profitable: Cardmarket value - (price + Vinted buyer fee + estimated shipping) meets the user's margins;
- or it completes a deck / the wishlist at a fair price.
Listings are stored: changing the criteria re-evaluates them locally, without any Vinted request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database, utcnow
from .external.http import ExternalError
from .external.scryfall import Scryfall, upsert_oracle_cards
from .external.vinted import Listing, Vinted, VintedBlocked

log = logging.getLogger(__name__)

LANGS = {"fr": "Français", "en": "Anglais", "it": "Italien", "de": "Allemand", "es": "Espagnol", "pt": "Portugais",
         "ja": "Japonais", "zh": "Chinois", "ko": "Coréen", "ru": "Russe"}
LANG_SHORT = {"fr": "FR", "en": "EN", "it": "IT", "de": "DE", "es": "ES", "pt": "PT", "ja": "JP", "zh": "CN",
              "ko": "KR", "ru": "RU"}
# Words sellers use to give the language (normalized: lowercase, no accents). "en" and "de" are left out on
# purpose: they are ordinary French words ("en très bon état", "lot de 4").
LANG_WORDS = {
    "fr": {"fr", "vf", "fra", "francais", "francaise", "french", "france"},
    "en": {"eng", "english", "anglais", "anglaise", "vo", "inglese", "ingles", "englisch"},
    "it": {"ita", "italien", "italienne", "italiano", "italiana", "italian"},
    "de": {"ger", "deu", "deutsch", "deutsche", "german", "allemand", "allemande", "tedesco"},
    "es": {"esp", "spa", "espagnol", "espagnole", "espanol", "spanish", "castellano"},
    "pt": {"por", "portugais", "portugues", "portuguese"},
    "ja": {"jap", "jpn", "jp", "japonais", "japonaise", "japanese", "japones"},
    "zh": {"chinois", "chinoise", "chinese", "chs", "cht"},
    "ko": {"kor", "coreen", "coreenne", "korean"},
    "ru": {"rus", "russe", "russian"},
}
# Vinted conditions (French labels of vinted.fr), best first.
CONDITIONS = [("neuf avec etiquette", "new_tags", "Neuf avec étiquette"), ("neuf sans etiquette", "new", "Neuf"),
              ("tres bon etat", "very_good", "Très bon état"), ("bon etat", "good", "Bon état"),
              ("satisfaisant", "satisfactory", "Satisfaisant")]
CONDITION_RANK = {"new_tags": 5, "new": 4, "very_good": 3, "good": 2, "satisfactory": 1, "any": 0}
MIN_CONDITIONS = [("any", "Peu importe"), ("satisfactory", "Satisfaisant ou mieux"), ("good", "Bon état ou mieux"),
                  ("very_good", "Très bon état ou mieux"), ("new", "Neuf")]
INTERVALS = (2, 4, 6, 12, 24)

DEFAULT_CRITERIA: dict[str, Any] = {
    "enabled": False,             # automatic scans (manual ones are always possible)
    "interval_hours": 6,
    "requests_per_scan": 8,       # Vinted requests per scan, general + targeted searches
    "languages": ["fr", "en"],
    "allow_unknown_lang": True,   # most titles do not say the language
    "min_price": 2.0,             # listing price, before fees
    "max_price": 60.0,
    "min_condition": "good",
    "shipping_eur": 3.0,          # estimated shipping paid by the buyer (not in Vinted's price)
    "min_margin_eur": 5.0,
    "min_margin_pct": 30.0,
    "watch_decks": True,          # cards missing from decks and drafts
    "watch_wishlist": True,
    "need_tolerance_pct": 10.0,   # a card for a deck is worth buying up to Cardmarket + this %
    "broad_queries": ["magic", "mtg"],
    "notify": True,
}

# A listing that is one of these is not a single card that can be valued from its title.
FLAG_LABELS = {
    "lot": "lot ou plusieurs cartes", "deck": "deck complet", "sealed": "produit scellé",
    "proxy": "proxy ou reproduction", "graded": "carte gradée", "art": "carte d'art", "oversized": "format géant",
    "token": "jeton", "accessory": "accessoire", "other_game": "autre jeu de cartes",
    "several": "plusieurs cartes différentes",
}
SKIP_PHRASES: list[tuple[str, tuple[str, ...]]] = [
    ("other_game", ("pokemon", "yugioh", "yu gi oh", "lorcana", "one piece", "digimon", "dragon ball",
                    "flesh and blood", "star wars unlimited", "weiss schwarz", "vanguard")),
    ("proxy", ("proxy", "proxies", "custom", "fanmade", "fan made", "replica", "replique", "fake", "faux",
               "reproduction", "playtest", "non officiel", "unofficial")),
    ("graded", ("psa", "bgs", "cgc", "pca", "graded", "gradee", "grade", "slab", "slabbed")),
    ("art", ("art card", "art cards", "art series", "carte d art", "artcard", "artcards")),
    ("oversized", ("oversized", "oversize", "jumbo", "geante", "xxl")),
    ("token", ("token", "tokens", "jeton", "jetons", "emblem", "embleme")),
    ("accessory", ("playmat", "tapis", "sleeve", "sleeves", "protege carte", "protege cartes", "deckbox",
                   "deck box", "figurine", "dice", "porte cartes")),
    ("sealed", ("booster", "boosters", "display", "booster box", "coffret", "scelle", "sealed", "blister",
                "bundle", "starter kit")),
    ("deck", ("deck", "decks", "mazzo", "mazo", "precon", "preconstruit", "preconstruite", "precostruito",
              "decklist", "commander deck")),
    ("lot", ("lot", "lots", "lote", "lotes", "lotto", "bulk", "vrac", "collection", "classeur", "binder",
             "cartes", "cards", "karten", "carte magic x", "cartas")),
]
# Set codes that are also common words: never read as "the printing is from this set".
SET_STOP = {"one", "all", "war", "con", "ice", "eve", "dis", "mor", "tor", "fut", "the", "and", "for", "pro", "sum",
            "new", "art", "dom", "ita", "eng", "fra", "jpn", "por", "spa", "ger", "deu", "kor", "rus", "lot", "box"}
BASICS = {"plains", "island", "swamp", "mountain", "forest", "wastes"}
# Card names that are also ordinary words of listing titles ("Secret Lair" is an Un-card).
STOP_NAMES = {"secret lair"}

LISTING_MAX_DAYS = 7         # results older than this are hidden (listings sell fast)
PURGE_DAYS = 30
REF_TTL_SECONDS = 3 * 86400  # Cardmarket prices of a card's printings, kept 3 days
MAX_REF_LOOKUPS = 80         # Scryfall lookups per scan; the rest waits for the next scan
MANUAL_COOLDOWN = timedelta(minutes=10)
BLOCK_PAUSE = timedelta(hours=6)


# --- criteria ----------------------------------------------------------------------------------------

def _num(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(str(value).replace(",", ".")) if value not in (None, "") else default
    except ValueError:
        v = default
    return min(max(v, lo), hi) if math.isfinite(v) else default


def sanitize(values: dict[str, Any]) -> dict[str, Any]:
    d = DEFAULT_CRITERIA
    out = dict(d)
    out["enabled"] = bool(values.get("enabled", d["enabled"]))
    interval = int(_num(values.get("interval_hours"), d["interval_hours"], 1, 48))
    out["interval_hours"] = interval if interval in INTERVALS else d["interval_hours"]
    out["requests_per_scan"] = int(_num(values.get("requests_per_scan"), d["requests_per_scan"], 1, 20))
    langs = values.get("languages", d["languages"])
    out["languages"] = [x for x in LANGS if x in (langs or [])]
    out["allow_unknown_lang"] = bool(values.get("allow_unknown_lang", d["allow_unknown_lang"]))
    out["min_price"] = _num(values.get("min_price"), d["min_price"], 0, 10000)
    out["max_price"] = max(_num(values.get("max_price"), d["max_price"], 0.5, 10000), out["min_price"])
    cond = values.get("min_condition", d["min_condition"])
    out["min_condition"] = cond if cond in CONDITION_RANK and cond != "new_tags" else d["min_condition"]
    out["shipping_eur"] = _num(values.get("shipping_eur"), d["shipping_eur"], 0, 50)
    out["min_margin_eur"] = _num(values.get("min_margin_eur"), d["min_margin_eur"], 0, 10000)
    out["min_margin_pct"] = _num(values.get("min_margin_pct"), d["min_margin_pct"], 0, 1000)
    out["watch_decks"] = bool(values.get("watch_decks", d["watch_decks"]))
    out["watch_wishlist"] = bool(values.get("watch_wishlist", d["watch_wishlist"]))
    out["need_tolerance_pct"] = _num(values.get("need_tolerance_pct"), d["need_tolerance_pct"], 0, 200)
    queries = values.get("broad_queries", d["broad_queries"])
    if isinstance(queries, str):
        queries = queries.splitlines()
    seen: list[str] = []
    for q in queries or []:
        q = " ".join(str(q).split())[:60]
        if q and q.lower() not in (s.lower() for s in seen):
            seen.append(q)
    out["broad_queries"] = seen[:5]
    out["notify"] = bool(values.get("notify", d["notify"]))
    return out


def get_criteria(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'buy_criteria'").fetchone()
    try:
        stored = json.loads(row["value"]) if row else {}
    except ValueError:
        stored = {}
    return sanitize({**DEFAULT_CRITERIA, **stored})


def set_criteria(conn: sqlite3.Connection, values: dict[str, Any]) -> dict[str, Any]:
    criteria = sanitize({**get_criteria(conn), **values})
    _put(conn, "buy_criteria", criteria)
    return criteria


def _put(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value, ensure_ascii=False)))


def _get(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except ValueError:
        return None


# --- listing titles ----------------------------------------------------------------------------------

def normalize_text(text: str) -> str:
    """'Thassa's Oracle — FOIL (VF)' -> 'thassas oracle foil vf'."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[’'`´]", "", text)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


@dataclass
class TitleInfo:
    norm: str
    tokens: list[str]
    quantity: int = 1
    foil: bool = False
    langs: set[str] = field(default_factory=set)
    flag: str | None = None


_QTY = [re.compile(p) for p in (
    r"^(\d{1,2}) ?x\b", r"\b(\d{1,2}) ?x\b(?! ?\d)", r"\bx ?(\d{1,2})\b",
    r"\b(\d{1,2}) (?:exemplaires|exemplaire|copies|copie|ex)\b",
)]


def parse_title(title: str) -> TitleInfo:
    norm = normalize_text(title)
    tokens = norm.split()
    info = TitleInfo(norm=norm, tokens=tokens)
    padded = f" {norm} "
    for flag, phrases in SKIP_PHRASES:
        if any(f" {p} " in padded for p in phrases):
            info.flag = flag
            break
    if "playset" in tokens:
        info.quantity = 4
    else:
        for rx in _QTY:
            m = rx.search(norm)
            if m:
                info.quantity = min(max(int(m.group(1)), 1), 20)
                break
    info.foil = bool({"foil", "foils", "etched"} & set(tokens)) and not any(
        p in padded for p in (" non foil ", " nonfoil ", " no foil ", " pas foil ", " not foil "))
    words = set(tokens)
    info.langs = {lang for lang, ws in LANG_WORDS.items() if words & ws}
    return info


def condition_key(label: str | None) -> str | None:
    norm = normalize_text(label or "")
    for needle, key, _ in CONDITIONS:
        if needle in norm:
            return key
    return None


def condition_label(key: str | None) -> str | None:
    return next((lbl for _, k, lbl in CONDITIONS if k == key), None)


# --- which card is it? ------------------------------------------------------------------------------------

SEVERAL = "\x00several"


class CardIndex:
    """Normalized card names (English, plus the French names CardBrain knows) -> English card name."""

    MAX_WORDS = 8

    def __init__(self, names: Iterable[str], french: dict[str, str] | None = None):
        self.names: dict[str, str] = {}
        self.french: set[str] = set()
        for name in names:
            self._add(name, name)
        for fr, en in (french or {}).items():
            key = self._add(fr, en)
            if key and normalize_text(en) != key:
                self.french.add(key)

    def _add(self, alias: str, name: str) -> str | None:
        key = None
        parts = alias.split(" // ")
        variants = [alias] + ([parts[0]] if len(parts) > 1 and len(parts[0].split()) > 1 else [])
        if "_" in alias:  # Un-cards with a blank ("_____ Goblin") would match the word around the blank
            return None
        for variant in variants:
            k = normalize_text(variant)
            words = k.split()
            # Short one-word names ("Opt", "Fear") read too easily as ordinary words of a title.
            if not words or k in BASICS or k in STOP_NAMES or (len(words) == 1 and len(k) < 5):
                continue
            self.names.setdefault(k, name)
            key = key or k
        return key

    def __len__(self) -> int:
        return len(self.names)

    def find(self, norm_title: str) -> tuple[str, str] | str | None:
        """(English name, matched words) of the card a title is about; SEVERAL; or None."""
        tokens = norm_title.split()
        used = [False] * len(tokens)
        found: list[tuple[str, str, int]] = []
        for n in range(min(self.MAX_WORDS, len(tokens)), 0, -1):
            for i in range(len(tokens) - n + 1):
                if any(used[i:i + n]):
                    continue
                key = " ".join(tokens[i:i + n])
                name = self.names.get(key)
                if name:
                    found.append((name, key, n))
                    used[i:i + n] = [True] * n
        distinct = {name for name, _, _ in found}
        if not distinct:
            return None
        if len(distinct) > 1:
            # A one-word name next to a longer one is most likely an ordinary word of the title.
            longer = {name for name, _, n in found if n > 1}
            if len(longer) != 1:
                return SEVERAL
            distinct = longer
        name = distinct.pop()
        key = next(k for nm, k, _ in found if nm == name)
        return name, key


# --- valuation ---------------------------------------------------------------------------------------

def _unit_price(p: dict[str, Any], foil: bool) -> float | None:
    return (p.get("eur_foil") or p.get("eur")) if foil else (p.get("eur") or p.get("eur_foil"))


def reference(printings: list[dict[str, Any]], info: TitleInfo) -> dict[str, Any] | None:
    """Cardmarket value of one copy: the printing the title names (set code, collector number), else the cheapest.

    Returns {"eur", "label", "set", "cheapest"} (cheapest = any printing, any finish: what completing a deck costs)."""
    priced = [p for p in printings if _unit_price(p, info.foil)]
    if not priced:
        return None
    cheapest = min(min(x for x in (p.get("eur"), p.get("eur_foil")) if x) for p in priced)
    tokens = set(info.tokens)
    same_set = [p for p in priced if (p.get("set") or "").lower() in tokens and (p.get("set") or "").lower() not in SET_STOP]
    if not same_set:
        # A collector number alone ("borderless foil 703") names a printing when only one printing has it.
        # Short numbers and years are left out: they are quantities, grades or dates far too often.
        numbers = {t for t in tokens if len(t) >= 3 and not (t.isdigit() and 1990 <= int(t) <= 2039)}
        by_number = [p for p in priced if str(p.get("number") or "").lower() in numbers]
        if len(by_number) == 1:
            same_set = by_number
    if same_set:
        numbered = [p for p in same_set if str(p.get("number") or "").lower() in tokens]
        candidates = numbered or same_set
        unit = min(_unit_price(p, info.foil) for p in candidates)
        code = candidates[0]["set"].upper()
        label = f"{code}{' n°' + candidates[0]['number'] if numbered and len(numbered) == 1 else ''}"
        return {"eur": unit, "label": label + (" foil" if info.foil else ""), "set": code, "cheapest": cheapest}
    unit = min(_unit_price(p, info.foil) for p in priced)
    return {"eur": unit, "label": "la moins chère" + (", foil" if info.foil else ""), "set": None,
            "cheapest": cheapest}


def evaluate(row: dict[str, Any], criteria: dict[str, Any], printings: list[dict[str, Any]] | None,
             need: dict[str, Any] | None) -> dict[str, Any]:
    """Verdict on one stored listing. Pure function: everything it needs is given."""
    info = parse_title(row["title"])
    out: dict[str, Any] = {"quantity": info.quantity, "foil": int(info.foil), "ref_eur": None, "ref_label": None,
                           "set_code": None, "margin_eur": None, "margin_pct": None, "is_deal": 0, "is_need": 0,
                           "need": None}
    langs = set(info.langs)
    if not langs and row.get("name_lang"):
        langs = {row["name_lang"]}
    out["lang"] = ",".join(sorted(langs)) or None

    def skip(reason: str) -> dict[str, Any]:
        return {**out, "status": "skip", "reason": reason}

    if info.flag:
        return skip(FLAG_LABELS[info.flag])
    if (row.get("currency") or "EUR") != "EUR":
        return skip(f"prix en {row['currency']}")
    if langs:
        refused = sorted(langs - set(criteria["languages"]))
        if refused:
            return skip("langue : " + ", ".join(LANGS[x].lower() for x in refused))
    elif not criteria["allow_unknown_lang"]:
        return skip("langue non précisée")
    if row["price_eur"] < criteria["min_price"] or row["price_eur"] > criteria["max_price"]:
        return skip("prix hors de tes critères")
    cond = condition_key(row.get("condition"))
    if cond and CONDITION_RANK[cond] < CONDITION_RANK[criteria["min_condition"]]:
        return skip(f"état : {condition_label(cond).lower()}")
    if printings is None:
        return {**out, "status": "pending", "reason": "cote Cardmarket à chercher"}
    ref = reference(printings, info)
    if not ref:
        return skip("pas de cote Cardmarket")
    cost = row["total_eur"] + criteria["shipping_eur"]
    value = ref["eur"] * info.quantity
    margin = round(value - cost, 2)
    pct = round(margin / cost * 100, 1) if cost > 0 else None
    out.update(ref_eur=ref["eur"], ref_label=ref["label"], set_code=ref["set"], margin_eur=margin, margin_pct=pct)
    out["is_deal"] = int(margin >= criteria["min_margin_eur"] and (pct or 0) >= criteria["min_margin_pct"])
    if need:
        # Shipping left out: buying the card elsewhere would cost shipping too.
        limit = need.get("target_eur")
        if limit is None:
            limit = round(ref["cheapest"] * (1 + criteria["need_tolerance_pct"] / 100), 2)
        unit_cost = row["total_eur"] / info.quantity
        out["need"] = json.dumps({"for": need["for"], "limit_eur": limit,
                                  "missing": need.get("quantity", 1)}, ensure_ascii=False)
        out["is_need"] = int(unit_cost <= limit)
    if out["is_deal"] or out["is_need"]:
        return {**out, "status": "match", "reason": None}
    return skip("trop cher pour tes decks" if need else "marge insuffisante")


# --- the service ---------------------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class Query:
    text: str
    kind: str  # broad | wanted
    oracle_id: str | None = None


class BuyService:
    def __init__(self, db: Database, vinted: Vinted, scryfall: Scryfall, analyzer, push=None,
                 timezone: str = "Europe/Paris"):
        self.db = db
        self.tz = ZoneInfo(timezone)
        self.vinted = vinted
        self.scryfall = scryfall
        self.analyzer = analyzer
        self.push = push
        self.running = False
        self._tasks: set[asyncio.Task] = set()

    # --- state ---------------------------------------------------------------------------------

    def criteria(self) -> dict[str, Any]:
        with self.db.tx() as conn:
            return get_criteria(conn)

    def blocked_until(self) -> datetime | None:
        with self.db.tx() as conn:
            until = _parse(_get(conn, "buy_blocked_until"))
        return until if until and until > _now() else None

    def last_scan(self) -> dict[str, Any] | None:
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM buy_scans ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def next_scan(self) -> datetime | None:
        crit = self.criteria()
        if not crit["enabled"]:
            return None
        last = self.last_scan()
        due = (_parse(last["started_at"]) + timedelta(hours=crit["interval_hours"])) if last else _now()
        blocked = self.blocked_until()
        return max(due, blocked) if blocked else due

    def status(self) -> dict[str, Any]:
        with self.db.tx() as conn:
            watch = _get(conn, "buy_watch") or {}
            today = conn.execute("SELECT COALESCE(SUM(requests), 0) FROM buy_scans WHERE started_at >= ?",
                                 (_iso(_now() - timedelta(days=1)),)).fetchone()[0]
        nxt = self.next_scan()
        blocked = self.blocked_until()
        return {"running": self.running, "last_scan": self.last_scan(), "next_scan": _iso(nxt) if nxt else None,
                "blocked_until": _iso(blocked) if blocked else None, "requests_24h": today, "watch": watch}

    # --- scheduling ------------------------------------------------------------------------------

    async def tick(self) -> None:
        """Called every few minutes by the scheduler: scan when automatic scans are on and one is due."""
        nxt = self.next_scan()
        if self.running or nxt is None or nxt > _now():
            return
        await self.scan(trigger="schedule")

    def start_background(self, trigger: str = "manual") -> tuple[bool, str]:
        if self.running:
            return False, "Une recherche Vinted est déjà en cours."
        blocked = self.blocked_until()
        if blocked:
            return False, f"Vinted a limité les requêtes : pause jusqu'à {blocked.astimezone(self.tz).strftime('%H:%M')}."
        last = self.last_scan()
        if last and (_parse(last["started_at"]) or _now()) > _now() - MANUAL_COOLDOWN:
            return False, "Dernière recherche il y a moins de 10 minutes : attends un peu pour ménager Vinted."
        self.running = True  # now, so that the page shown right after already says "en cours"
        self._spawn(self.scan(trigger=trigger, claimed=True))
        return True, "Recherche Vinted lancée (une à deux minutes)."

    def reevaluate_background(self) -> None:
        if not self.running:
            self.running = True
            self._spawn(self.reevaluate(claimed=True))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- what the user needs -----------------------------------------------------------------------

    async def wanted(self, criteria: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """oracle_id -> {name, name_fr, price_eur, for: [deck / wishlist labels], quantity, target_eur}."""
        from . import alerts, collection, drafts

        out: dict[str, dict[str, Any]] = {}

        def add(oid: str | None, name: str, label: str, quantity: int = 1, target: float | None = None) -> None:
            if not oid:
                return
            item = out.setdefault(oid, {"name": name, "for": [], "quantity": 0, "target_eur": None})
            if label not in item["for"]:
                item["for"].append(label)
            item["quantity"] += quantity
            if target is not None:
                item["target_eur"] = target

        if criteria["watch_wishlist"]:
            with self.db.tx() as conn:
                for w in alerts.wishlist(conn):
                    add(w["oracle_id"], w["name"], "liste de souhaits", 1, w.get("target_eur"))
        if criteria["watch_decks"]:
            with self.db.tx() as conn:
                sources = [dict(r) for r in conn.execute("SELECT id, name FROM sources WHERE kind = 'deck' ORDER BY name")]
                draft_list = drafts.list_all(conn)
            decks = []
            for src in sources:
                try:
                    deck = await self.analyzer.from_source(src["id"])
                except Exception as exc:  # one broken deck must not stop the watch
                    log.warning("buy: deck %s skipped: %s", src["id"], exc)
                    continue
                if deck is not None:
                    decks.append((deck, src["name"] or "Deck"))
            for d in draft_list:
                try:
                    full = await asyncio.to_thread(self._draft, d["id"])
                    if full:
                        decks.append((await self.analyzer.from_text(full["decklist"], commander=full["commander"]),
                                       f"brouillon {d['name']}"))
                except Exception as exc:
                    log.warning("buy: draft %s skipped: %s", d["id"], exc)
            for deck, label in decks:
                oids = {e.name.lower(): (e.card or {}).get("oracle_id") for e in deck.playable}
                with self.db.tx() as conn:
                    shop = collection.shopping_list(conn, deck)
                for line in shop["cards"]:
                    add(oids.get(line["name"].lower()), line["name"], label, line["quantity"])
        if out:
            with self.db.tx() as conn:
                marks = ", ".join("?" * len(out))
                for r in conn.execute(f"SELECT oracle_id, name, name_fr, price_eur FROM oracle_cards WHERE oracle_id IN ({marks})",
                                      list(out)):
                    out[r["oracle_id"]].update(name=r["name"], name_fr=r["name_fr"], price_eur=r["price_eur"])
        return out

    def _draft(self, draft_id: int) -> dict[str, Any] | None:
        from . import drafts

        with self.db.tx() as conn:
            return drafts.get(conn, draft_id)

    # --- planning --------------------------------------------------------------------------------------

    def plan_wanted(self, criteria: dict[str, Any], wanted: dict[str, dict[str, Any]]) -> list[Query]:
        """Targeted searches, least recently run first (wishlist before decks on a tie)."""
        queries: list[tuple[Query, int]] = []
        for oid, w in wanted.items():
            if w.get("price_eur") is not None and w["price_eur"] < criteria["min_price"]:
                continue  # Vinted would only show it under the minimum price we filter on
            prio = 0 if "liste de souhaits" in w["for"] else 1
            front = w["name"].split(" // ")[0]
            queries.append((Query(front, "wanted", oid), prio))
            fr = (w.get("name_fr") or "").split(" // ")[0]
            if fr and "fr" in criteria["languages"] and normalize_text(fr) != normalize_text(front):
                queries.append((Query(fr, "wanted", oid), prio))
        with self.db.tx() as conn:
            last = {r["query"]: r["last_run_at"] or "" for r in conn.execute("SELECT query, last_run_at FROM buy_queries")}
        queries.sort(key=lambda qp: (last.get(qp[0].text.lower(), ""), qp[1], qp[0].text))
        return [q for q, _ in queries]

    # --- scanning --------------------------------------------------------------------------------

    async def card_index(self) -> CardIndex:
        names = await self.scryfall.card_names()
        with self.db.tx() as conn:
            french = {r["name_fr"]: r["name"] for r in conn.execute(
                "SELECT name, name_fr FROM oracle_cards WHERE name_fr IS NOT NULL AND name_fr != ''")}
        return CardIndex(names, french)

    async def scan(self, trigger: str = "manual", claimed: bool = False) -> dict[str, Any]:
        """One scan. `claimed`: the caller already set `running` (background start)."""
        if self.running and not claimed:
            return {"started": False}
        self.running = True
        started = time.monotonic()
        try:
            with self.db.tx() as conn:
                scan_id = conn.execute("INSERT INTO buy_scans (trigger, started_at, status) VALUES (?, ?, 'running')",
                                       (trigger, utcnow())).lastrowid
        except BaseException:
            self.running = False
            raise
        stats = {"requests": 0, "listings": 0, "matched": 0, "new": 0}
        status, message = "ok", None
        try:
            criteria = self.criteria()
            wanted = await self.wanted(criteria)
            index = await self.card_index()
            with self.db.tx() as conn:
                _put(conn, "buy_watch", {
                    "cards": len(wanted), "queries": len(self.plan_wanted(criteria, wanted)),
                    "wishlist": sum(1 for w in wanted.values() if "liste de souhaits" in w["for"]),
                    "decks": sum(1 for w in wanted.values() if any(f != "liste de souhaits" for f in w["for"])),
                    "at": utcnow()})
            try:
                await self._search_all(criteria, wanted, index, stats)
            except VintedBlocked as exc:
                pause = max(BLOCK_PAUSE, timedelta(seconds=exc.retry_after or 0))
                with self.db.tx() as conn:
                    _put(conn, "buy_blocked_until", _iso(_now() + pause))
                status, message = "blocked", f"{exc} : pause de {int(pause.total_seconds() // 3600)} h."
                log.warning("buy scan stopped: %s", exc)
            except ExternalError as exc:
                status, message = "error", str(exc)
                log.warning("buy scan stopped: %s", exc)
            await self._resolve_cards()
            evaluated = await self._evaluate_pending(criteria, wanted)
            stats.update(evaluated)
            await self._notify(criteria)
            self._purge()
        except Exception as exc:
            log.exception("buy scan failed")
            status, message = "error", f"Erreur inattendue : {exc}"
        finally:
            self.running = False
            with self.db.tx() as conn:
                conn.execute(
                    "UPDATE buy_scans SET finished_at = ?, status = ?, message = ?, requests = ?, listings = ?, "
                    "matched = ?, new_listings = ?, deals = ?, needs = ?, seconds = ? WHERE id = ?",
                    (utcnow(), status, message, stats["requests"], stats["listings"], stats["matched"], stats["new"],
                     stats.get("deals", 0), stats.get("needs", 0), round(time.monotonic() - started), scan_id))
        return {"status": status, "message": message, **stats}

    async def _search_all(self, criteria: dict[str, Any], wanted: dict[str, dict[str, Any]], index: CardIndex,
                          stats: dict[str, int]) -> None:
        budget = criteria["requests_per_scan"]
        wanted_queries = self.plan_wanted(criteria, wanted)
        broad = criteria["broad_queries"]
        broad_cap = budget if not wanted_queries else max(1, budget // 2)
        price = {"price_from": criteria["min_price"] or None, "price_to": criteria["max_price"] or None}
        with self.db.tx() as conn:
            tops = {r["query"]: r["last_top_id"] for r in conn.execute("SELECT query, last_top_id FROM buy_queries")}

        async def run(query: Query, page: int = 1):
            stats["requests"] += 1  # counted even when refused: it was sent
            page_data = await self.vinted.search(query.text, page=page, **price)
            stats["listings"] += len(page_data.listings)
            self._store(page_data.listings, query, index, stats)
            return page_data

        used = 0
        more: list[Query] = []
        for text in broad:  # first pages
            if used >= broad_cap:
                break
            query = Query(text, "broad")
            page = await run(query)
            used += 1
            top = max((x.id for x in page.listings), default=None)
            previous = tops.get(text.lower())
            all_new = previous is None or all(x.id > previous for x in page.listings)
            if all_new and page.listings and (page.total_pages or 1) > 1:
                more.append(query)
            self._record_query(query, top or previous, page.total_entries)
        for query in more:  # a second page only when the first one was all new
            if used >= broad_cap:
                break
            await run(query, page=2)
            used += 1
        for query in wanted_queries[:max(0, budget - used)]:
            page = await run(query)
            self._record_query(query, max((x.id for x in page.listings), default=None), page.total_entries)

    def _record_query(self, query: Query, top: int | None, total: int | None) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO buy_queries (query, kind, last_run_at, last_top_id, last_total) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (query) DO UPDATE SET kind = excluded.kind, last_run_at = excluded.last_run_at, "
                "last_top_id = COALESCE(excluded.last_top_id, last_top_id), last_total = excluded.last_total",
                (query.text.lower(), query.kind, utcnow(), top, total))

    def _store(self, listings: list[Listing], query: Query, index: CardIndex, stats: dict[str, int]) -> None:
        now = utcnow()
        with self.db.tx() as conn:
            for item in listings:
                row = conn.execute("SELECT price_eur, total_eur FROM buy_listings WHERE id = ?", (item.id,)).fetchone()
                if row:
                    changed = (row["price_eur"], row["total_eur"]) != (item.price_eur, item.total_eur)
                    conn.execute(
                        "UPDATE buy_listings SET last_seen_at = ?, price_eur = ?, total_eur = ?, photo_url = COALESCE(?, photo_url), "
                        "condition = COALESCE(?, condition)" + (", evaluated_at = NULL" if changed else "") + " WHERE id = ?",
                        (now, item.price_eur, item.total_eur, item.photo_url, item.condition, item.id))
                    stats["matched"] += 1
                    continue
                if item.brand and parse_title(item.brand).flag == "other_game":
                    continue
                info = parse_title(item.title)
                found = index.find(info.norm)
                if not found or found == SEVERAL:
                    continue
                name, key = found
                stats["matched"] += 1
                stats["new"] += 1
                conn.execute(
                    "INSERT INTO buy_listings (id, title, url, photo_url, price_eur, total_eur, currency, condition, "
                    "seller_id, card_name, name_lang, query, status, first_seen_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                    (item.id, item.title, item.url, item.photo_url, item.price_eur, item.total_eur, item.currency,
                     item.condition, item.seller_id, name, "fr" if key in index.french else None, query.text, now, now))

    async def _resolve_cards(self) -> None:
        """Oracle id (and default price) of every newly matched card name: local first, then Scryfall."""
        with self.db.tx() as conn:
            names = [r[0] for r in conn.execute("SELECT DISTINCT card_name FROM buy_listings WHERE oracle_id IS NULL")]
        if not names:
            return
        known: dict[str, str] = {}
        with self.db.tx() as conn:
            for name in names:
                r = conn.execute("SELECT oracle_id FROM oracle_cards WHERE name = ? COLLATE NOCASE LIMIT 1", (name,)).fetchone()
                if r:
                    known[name] = r["oracle_id"]
        missing = [n for n in names if n not in known]
        unknown: list[str] = []
        if missing:
            try:
                # Front face only: Scryfall does not find a transforming card by its full "A // B" name.
                cards, _ = await self.scryfall.collection([{"name": n.split(" // ")[0]} for n in missing])
            except ExternalError as exc:  # left for the next scan
                log.warning("buy: card lookup failed: %s", exc)
                cards = None
            if cards is not None:
                with self.db.tx() as conn:
                    upsert_oracle_cards(conn, cards)
                for c in cards:
                    for n in missing:
                        if c["name"].lower().split(" // ")[0] == n.lower().split(" // ")[0]:
                            known[n] = c["oracle_id"]
                unknown = [n for n in missing if n not in known]
        with self.db.tx() as conn:
            for name, oid in known.items():
                conn.execute("UPDATE buy_listings SET oracle_id = ? WHERE card_name = ? AND oracle_id IS NULL", (oid, name))
            for name in unknown:  # should not happen: names come from Scryfall's own catalog
                conn.execute("UPDATE buy_listings SET status = 'skip', reason = 'carte inconnue de Scryfall', "
                             "evaluated_at = ? WHERE card_name = ? AND oracle_id IS NULL", (utcnow(), name))

    async def _printings(self, oracle_ids: list[str], budget: int) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        fresh_after = time.time() - REF_TTL_SECONDS
        with self.db.tx() as conn:
            for oid in oracle_ids:
                r = conn.execute("SELECT printings, checked_at FROM buy_ref_prices WHERE oracle_id = ?", (oid,)).fetchone()
                if r and r["checked_at"] > fresh_after:
                    out[oid] = json.loads(r["printings"])
        for oid in [o for o in oracle_ids if o not in out][:budget]:
            try:
                prints = await self.scryfall.printings(oid)
            except ExternalError as exc:
                log.warning("buy: prices of %s: %s", oid, exc)
                break
            out[oid] = prints
            with self.db.tx() as conn:
                conn.execute("INSERT INTO buy_ref_prices (oracle_id, printings, checked_at) VALUES (?, ?, ?) "
                             "ON CONFLICT (oracle_id) DO UPDATE SET printings = excluded.printings, "
                             "checked_at = excluded.checked_at", (oid, json.dumps(prints), time.time()))
        return out

    async def _evaluate_pending(self, criteria: dict[str, Any], wanted: dict[str, dict[str, Any]]) -> dict[str, int]:
        """Evaluate listings never evaluated (or whose price or the criteria changed)."""
        cutoff = _iso(_now() - timedelta(days=LISTING_MAX_DAYS))
        with self.db.tx() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM buy_listings WHERE oracle_id IS NOT NULL AND (evaluated_at IS NULL OR status = 'pending') "
                "AND first_seen_at >= ? ORDER BY price_eur DESC", (cutoff,))]
        if not rows:
            return {"deals": 0, "needs": 0}
        # Cheap checks first: only listings that pass them need a Cardmarket price.
        candidates = []
        for row in rows:
            verdict = evaluate(row, criteria, None, wanted.get(row["oracle_id"]))
            if verdict["status"] == "pending":
                candidates.append(row)
        # Cards the user needs first, then the priciest listings (where a margin is possible).
        top: dict[str, float] = {}
        for r in candidates:
            top[r["oracle_id"]] = max(top.get(r["oracle_id"], 0.0), r["price_eur"])
        order = sorted(top, key=lambda o: (o not in wanted, -top[o]))
        printings = await self._printings(order, MAX_REF_LOOKUPS)
        now = utcnow()
        counts = {"deals": 0, "needs": 0}
        with self.db.tx() as conn:
            for row in rows:
                verdict = evaluate(row, criteria, printings.get(row["oracle_id"]), wanted.get(row["oracle_id"]))
                fields = ["status", "reason", "quantity", "foil", "lang", "set_code", "ref_eur", "ref_label",
                          "margin_eur", "margin_pct", "is_deal", "is_need", "need"]
                conn.execute(
                    f"UPDATE buy_listings SET {', '.join(f + ' = ?' for f in fields)}, evaluated_at = ? WHERE id = ?",
                    [verdict[f] for f in fields] + [now if verdict["status"] != "pending" else None, row["id"]])
                counts["deals"] += verdict["is_deal"]
                counts["needs"] += verdict["is_need"]
        return counts

    async def reevaluate(self, claimed: bool = False) -> dict[str, int]:
        """Criteria changed: judge the recent listings again (Scryfall at most, never Vinted)."""
        if self.running and not claimed:
            return {}
        self.running = True
        try:
            criteria = self.criteria()
            with self.db.tx() as conn:
                conn.execute("UPDATE buy_listings SET evaluated_at = NULL WHERE first_seen_at >= ?",
                             (_iso(_now() - timedelta(days=LISTING_MAX_DAYS)),))
            wanted = await self.wanted(criteria)
            return await self._evaluate_pending(criteria, wanted)
        finally:
            self.running = False

    async def _notify(self, criteria: dict[str, Any]) -> None:
        from . import alerts

        with self.db.tx() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT l.*, o.name_fr FROM buy_listings l LEFT JOIN oracle_cards o ON o.oracle_id = l.oracle_id "
                "WHERE l.status = 'match' AND l.notified = 0 AND l.dismissed = 0 ORDER BY l.is_deal DESC, l.margin_eur DESC")]
            if not rows:
                return
            conn.execute(f"UPDATE buy_listings SET notified = 1 WHERE id IN ({', '.join('?' * len(rows))})",
                         [r["id"] for r in rows])
            if not criteria["notify"]:
                return
            eur = lambda v: f"{v:,.2f} €".replace(",", " ").replace(".", ",")  # noqa: E731
            if len(rows) == 1:
                r = rows[0]
                name = r["name_fr"] or r["card_name"]
                if r["is_deal"]:
                    body = f"Cote {eur(r['ref_eur'] * r['quantity'])} · marge {eur(r['margin_eur'])}"
                else:
                    body = "Pour " + ", ".join(json.loads(r["need"])["for"][:2])
                note = alerts.notify(conn, "buy", f"🛒 {name} à {eur(r['total_eur'])} sur Vinted", body, "/buy")
            else:
                deals = sum(1 for r in rows if r["is_deal"])
                parts = ([f"{deals} rentable(s)"] if deals else []) + (
                    [f"{len(rows) - deals} pour tes decks"] if len(rows) > deals else [])
                note = alerts.notify(conn, "buy", f"🛒 {len(rows)} annonces Vinted intéressantes",
                                     " · ".join(parts) + " : " + ", ".join((r["name_fr"] or r["card_name"]) for r in rows[:3]),
                                     "/buy")
        if note and self.push:
            await asyncio.to_thread(self.push.send, [note])

    def _purge(self) -> None:
        cutoff = _iso(_now() - timedelta(days=PURGE_DAYS))
        with self.db.tx() as conn:
            conn.execute("DELETE FROM buy_listings WHERE last_seen_at < ?", (cutoff,))
            conn.execute("DELETE FROM buy_scans WHERE id < (SELECT MAX(id) - 200 FROM buy_scans)")
            conn.execute("DELETE FROM buy_ref_prices WHERE checked_at < ?", (time.time() - 30 * 86400,))

    # --- results -------------------------------------------------------------------------------------

    def dismiss(self, listing_id: int) -> bool:
        with self.db.tx() as conn:
            return conn.execute("UPDATE buy_listings SET dismissed = 1 WHERE id = ?", (listing_id,)).rowcount > 0


def results(conn: sqlite3.Connection, kind: str, *, since_hours: float | None = None, limit: int = 50,
            max_age_days: int = LISTING_MAX_DAYS) -> list[dict[str, Any]]:
    """Listings to show: kind 'deal' (profitable, best margin first) or 'need' (for decks/wishlist, newest first)."""
    cutoff = _now() - timedelta(days=max_age_days)
    if since_hours:
        cutoff = max(cutoff, _now() - timedelta(hours=since_hours))
    flag, order = ("l.is_deal", "l.margin_eur DESC") if kind == "deal" else ("l.is_need", "l.first_seen_at DESC")
    rows = conn.execute(
        "SELECT l.*, o.name_fr, o.color_identity, COALESCE(o.image_fr, o.image_url) AS card_image FROM buy_listings l "
        f"LEFT JOIN oracle_cards o ON o.oracle_id = l.oracle_id WHERE l.status = 'match' AND {flag} = 1 "
        f"AND l.dismissed = 0 AND l.first_seen_at >= ? ORDER BY {order} LIMIT ?", (_iso(cutoff), limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["need"] = json.loads(d["need"]) if d.get("need") else None
        d["condition_label"] = condition_label(condition_key(d.get("condition")))
        d["langs"] = [LANG_SHORT[x] for x in (d.get("lang") or "").split(",") if x in LANG_SHORT]
        out.append(d)
    return out


def skipped_summary(conn: sqlite3.Connection, days: int = LISTING_MAX_DAYS) -> list[dict[str, Any]]:
    """Why recent listings were set aside (counts per reason), to tune the criteria."""
    rows = conn.execute("SELECT reason, COUNT(*) AS n FROM buy_listings WHERE status = 'skip' AND first_seen_at >= ? "
                        "GROUP BY reason ORDER BY n DESC", (_iso(_now() - timedelta(days=days)),)).fetchall()
    return [dict(r) for r in rows]


def scans(conn: sqlite3.Connection, limit: int = 15) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM buy_scans ORDER BY id DESC LIMIT ?", (limit,))]


def public_listing(d: dict[str, Any]) -> dict[str, Any]:
    """Compact form of a listing for Claude (MCP)."""
    need = d.get("need") or {}
    return {k: v for k, v in {
        "card": d.get("card_name"), "card_fr": d.get("name_fr"), "vinted_title": d["title"], "url": d["url"],
        "price_eur": d["price_eur"], "price_with_buyer_fee_eur": d["total_eur"], "quantity": d["quantity"],
        "foil": bool(d.get("foil")) or None, "language": ",".join(d["langs"]) or "non précisée",
        "condition": d.get("condition_label"), "cardmarket_unit_eur": d.get("ref_eur"),
        "valued_as": (f"printing {d['ref_label']}" if d.get("set_code") else
                      "cheapest printing" + (" (foil)" if d.get("foil") else "")) if d.get("ref_label") else None,
        "margin_eur": d.get("margin_eur"), "margin_pct": d.get("margin_pct"),
        "completes": need.get("for"), "fair_price_limit_eur": need.get("limit_eur"),
        "first_seen": d["first_seen_at"],
    }.items() if v is not None}
