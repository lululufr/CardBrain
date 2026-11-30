"""Scryfall: global card search, card lookups, and oracle-tag (functional role) data."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..db import utcnow
from .http import HttpClient, NotFoundError

API = "https://api.scryfall.com"

# Functional tags from Scryfall Tagger (otag:...), refreshed weekly into the local DB so the library
# can be searched by *what cards do*. Names verified against the live API.
TAGS: dict[str, str] = {
    "ramp": "accélération de mana (tous types)",
    "mana-rock": "artefact qui produit du mana",
    "mana-dork": "créature qui produit du mana",
    "land-ramp": "met des terrains en jeu",
    "cost-reducer": "réduit le coût des sorts",
    "mana-doubler": "double le mana",
    "draw": "pioche",
    "card-advantage": "avantage de cartes",
    "cantrip": "remplace la carte (pioche 1)",
    "loot": "pioche puis défausse",
    "wheel": "tout le monde défausse/repioche",
    "tutor": "cherche une carte dans la bibliothèque",
    "removal": "retire une menace (tous types)",
    "creature-removal": "retire une créature",
    "artifact-removal": "retire un artefact",
    "enchantment-removal": "retire un enchantement",
    "board-wipe": "destruction de masse",
    "counterspell": "contresort",
    "bounce": "renvoie en main",
    "graveyard-hate": "anti-cimetière",
    "protection": "protège ses permanents",
    "recursion": "récupère depuis le cimetière",
    "reanimate": "remet en jeu depuis le cimetière",
    "sac-outlet": "permet de sacrifier",
    "blink": "exile puis remet en jeu",
    "clone": "copie une créature",
    "copy": "copie un sort ou un permanent",
    "anthem": "bonus global aux créatures",
    "lord": "bonus à un type de créature",
    "gives-haste": "donne la célérité",
    "untapper": "dégage des permanents",
    "discard": "fait défausser",
    "mill": "meule l'adversaire",
    "self-mill": "se meule soi-même",
    "burn": "inflige des blessures directes",
    "lifegain": "gain de vie",
    "fog": "empêche les blessures de combat",
    "extra-turn": "tour supplémentaire",
    "mass-land-denial": "destruction massive de terrains",
    "alternate-win-condition": "condition de victoire alternative",
}

# Short French labels for the admin UI.
TAG_LABELS: dict[str, str] = {
    "ramp": "Accélération", "mana-rock": "Pierre de mana", "mana-dork": "Créature de mana",
    "land-ramp": "Terrains en plus", "cost-reducer": "Réduction de coût", "mana-doubler": "Doubleur de mana",
    "draw": "Pioche", "card-advantage": "Avantage de cartes", "cantrip": "Cantrip", "loot": "Pioche-défausse",
    "wheel": "Roue", "tutor": "Tuteur", "removal": "Retrait", "creature-removal": "Retrait de créature",
    "artifact-removal": "Retrait d'artefact", "enchantment-removal": "Retrait d'enchantement",
    "board-wipe": "Destruction de masse", "counterspell": "Contresort", "bounce": "Renvoi en main",
    "graveyard-hate": "Anti-cimetière", "protection": "Protection", "recursion": "Récursion",
    "reanimate": "Réanimation", "sac-outlet": "Sacrifice", "blink": "Clignotement", "clone": "Clone",
    "copy": "Copie", "anthem": "Bonus global", "lord": "Seigneur", "gives-haste": "Célérité",
    "untapper": "Dégagement", "discard": "Défausse", "mill": "Meule", "self-mill": "Auto-meule",
    "burn": "Blessures directes", "lifegain": "Gain de vie", "fog": "Brouillard", "extra-turn": "Tour supplémentaire",
    "mass-land-denial": "Destruction de terrains", "alternate-win-condition": "Victoire alternative",
}

COLOR_ORDER = "WUBRG"


def _colors(values: Any) -> str:
    letters = {str(v).upper() for v in values or []}
    return "".join(c for c in COLOR_ORDER if c in letters)


def _float(v: Any) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def normalize(card: dict[str, Any]) -> dict[str, Any]:
    """Scryfall card object -> one oracle-level row (front face data merged for multi-face cards)."""
    faces = card.get("card_faces") or []
    front = faces[0] if faces else {}
    oracle_id = card.get("oracle_id") or front.get("oracle_id")
    text = card.get("oracle_text")
    if text is None and faces:
        text = "\n//\n".join(f.get("oracle_text", "") for f in faces)
    mana_cost = card.get("mana_cost")
    if mana_cost is None and faces:
        mana_cost = " // ".join(f.get("mana_cost", "") for f in faces if f.get("mana_cost"))
    colors = card.get("colors")
    if colors is None and faces:
        colors = sorted({c for f in faces for c in f.get("colors", [])})
    images = card.get("image_uris") or front.get("image_uris") or {}
    prices = card.get("prices") or {}
    return {
        "oracle_id": oracle_id,
        "name": card.get("name"),
        "mana_cost": mana_cost,
        "cmc": _float(card.get("cmc")),
        "type_line": card.get("type_line") or front.get("type_line"),
        "oracle_text": text,
        "colors": _colors(colors),
        "color_identity": _colors(card.get("color_identity")),
        "keywords": card.get("keywords") or [],
        "legalities": card.get("legalities") or {},
        "game_changer": bool(card.get("game_changer")),
        "edhrec_rank": card.get("edhrec_rank"),
        "price_eur": _float(prices.get("eur")) or _float(prices.get("eur_foil")),
        "price_usd": _float(prices.get("usd")) or _float(prices.get("usd_foil")),
        "produced_mana": _colors(card.get("produced_mana")) or None,
        "power": card.get("power", front.get("power")),
        "toughness": card.get("toughness", front.get("toughness")),
        "loyalty": card.get("loyalty", front.get("loyalty")),
        "layout": card.get("layout"),
        "rarity": card.get("rarity"),
        "image_url": images.get("normal"),
        "scryfall_uri": card.get("scryfall_uri"),
    }


_ORACLE_COLUMNS = (
    "oracle_id", "name", "mana_cost", "cmc", "type_line", "oracle_text", "colors", "color_identity",
    "keywords", "legalities", "game_changer", "edhrec_rank", "price_eur", "price_usd", "produced_mana",
    "power", "toughness", "loyalty", "layout", "rarity", "image_url", "scryfall_uri", "updated_at",
)


def upsert_oracle_cards(conn: sqlite3.Connection, cards: list[dict[str, Any]]) -> None:
    now = utcnow()
    rows = []
    for c in cards:
        if not c.get("oracle_id") or not c.get("name"):
            continue
        values = {**c, "keywords": json.dumps(c["keywords"]), "legalities": json.dumps(c["legalities"]),
                  "game_changer": int(c["game_changer"]), "updated_at": now}
        rows.append(tuple(values.get(col) for col in _ORACLE_COLUMNS))
    conn.executemany(
        f"INSERT INTO oracle_cards ({', '.join(_ORACLE_COLUMNS)}) VALUES ({', '.join('?' * len(_ORACLE_COLUMNS))}) "
        "ON CONFLICT (oracle_id) DO UPDATE SET "
        + ", ".join(f"{c} = excluded.{c}" for c in _ORACLE_COLUMNS if c != "oracle_id"),
        rows,
    )


class Scryfall:
    def __init__(self, http: HttpClient):
        self.http = http

    async def search(self, query: str, *, page: int = 1, order: str | None = None, direction: str | None = None,
                     unique: str = "cards") -> dict[str, Any]:
        params: dict[str, Any] = {"q": query, "page": page, "unique": unique}
        if order:
            params["order"] = order
        if direction:
            params["dir"] = direction
        try:
            data = await self.http.get_json(f"{API}/cards/search", params=params, ttl=6 * 3600)
        except NotFoundError:
            return {"total": 0, "has_more": False, "cards": []}
        return {
            "total": data.get("total_cards", 0),
            "has_more": bool(data.get("has_more")),
            "warnings": data.get("warnings"),
            "cards": [normalize(c) for c in data.get("data", [])],
        }

    async def oracle_ids_for_query(self, query: str, max_pages: int = 60) -> set[str]:
        ids: set[str] = set()
        url: str | None = f"{API}/cards/search"
        params: dict[str, Any] | None = {"q": query, "unique": "cards", "order": "name"}
        pages = 0
        while url and pages < max_pages:
            try:
                data = await self.http.get_json(url, params=params)
            except NotFoundError:
                break
            for card in data.get("data", []):
                oid = card.get("oracle_id") or ((card.get("card_faces") or [{}])[0].get("oracle_id"))
                if oid:
                    ids.add(oid)
            url = data.get("next_page") if data.get("has_more") else None
            params = None  # next_page already carries the query string
            pages += 1
        return ids

    async def arena_cards(self, oracle_ids: list[str]) -> dict[str, dict[str, Any]]:
        """oracle_id -> {"name": name on Arena, "brawl": Historic Brawl legality} for cards that exist on Arena."""
        from ..arena import arena_name

        out: dict[str, dict[str, Any]] = {}
        ids = sorted({o for o in oracle_ids if o})
        # Scryfall truncates queries past ~1000 characters (then reports "unclosed parentheses"): batch by length.
        chunks: list[list[str]] = [[]]
        for oid in ids:
            if chunks[-1] and len("game:arena ()") + sum(len(o) + 13 for o in chunks[-1] + [oid]) > 900:
                chunks.append([])
            chunks[-1].append(oid)
        for chunk in (c for c in chunks if c):
            url: str | None = f"{API}/cards/search"
            params: dict[str, Any] | None = {
                "q": "game:arena (" + " or ".join(f"oracleid:{o}" for o in chunk) + ")", "unique": "cards"}
            while url:
                try:
                    data = await self.http.get_json(url, params=params, ttl=24 * 3600)
                except NotFoundError:
                    break
                for card in data.get("data", []):
                    oid = card.get("oracle_id") or ((card.get("card_faces") or [{}])[0].get("oracle_id"))
                    if oid:
                        out[oid] = {"name": arena_name(card), "brawl": (card.get("legalities") or {}).get("brawl")}
                url = data.get("next_page") if data.get("has_more") else None
                params = None
        return out

    async def collection(self, identifiers: list[dict[str, str]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Fetch up to any number of cards (batched by 75). Returns (normalized cards, not_found identifiers)."""
        found: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        for i in range(0, len(identifiers), 75):
            batch = identifiers[i:i + 75]
            data = await self.http.post_json(f"{API}/cards/collection", {"identifiers": batch}, ttl=24 * 3600)
            found.extend(normalize(c) for c in data.get("data", []))
            missing.extend(data.get("not_found", []))
        return found, missing

    async def collection_raw(self, identifiers: list[dict[str, str]], ttl: int | None = 6 * 3600) -> list[dict[str, Any]]:
        """Raw Scryfall card objects (used for per-printing prices)."""
        found: list[dict[str, Any]] = []
        for i in range(0, len(identifiers), 75):
            data = await self.http.post_json(f"{API}/cards/collection", {"identifiers": identifiers[i:i + 75]}, ttl=ttl)
            found.extend(data.get("data", []))
        return found

    async def french(self, oracle_id: str) -> dict[str, str | None] | None:
        """Most recent French printing of a card: printed name, type line and rules text."""
        try:
            data = await self.http.get_json(f"{API}/cards/search", params={
                "q": f"oracleid:{oracle_id} lang:fr", "unique": "prints", "order": "released", "dir": "desc",
            }, ttl=30 * 24 * 3600)
        except NotFoundError:
            return None
        cards = data.get("data") or []
        if not cards:
            return None
        best = next((c for c in cards if c.get("printed_type_line")), cards[0])

        def face(card: dict[str, Any], key: str) -> str | None:
            if card.get(key):
                return card[key]
            faces = [f.get(key) for f in card.get("card_faces") or [] if f.get(key)]
            return " // ".join(faces) if faces else None

        images = best.get("image_uris") or ((best.get("card_faces") or [{}])[0].get("image_uris")) or {}
        return {"name_fr": face(best, "printed_name"), "type_line_fr": face(best, "printed_type_line"),
                "text_fr": face(best, "printed_text"), "image_fr": images.get("normal")}

    async def card_names(self) -> list[str]:
        """Every card name of Magic (Scryfall catalog, ~35 000 names), cached for a week."""
        data = await self.http.get_json(f"{API}/catalog/card-names", ttl=7 * 24 * 3600)
        return [n for n in data.get("data", []) if isinstance(n, str)]

    async def printings(self, oracle_id: str) -> list[dict[str, Any]]:
        """Paper printings of a card with their Cardmarket prices (EUR, EUR foil), cheapest first."""
        try:
            data = await self.http.get_json(f"{API}/cards/search", params={
                "q": f"oracleid:{oracle_id} game:paper", "unique": "prints", "order": "eur", "dir": "asc"})
        except NotFoundError:
            return []
        out = []
        for card in data.get("data", []):
            prices = card.get("prices") or {}
            out.append({"set": card.get("set"), "number": card.get("collector_number"),
                        "eur": _float(prices.get("eur")), "eur_foil": _float(prices.get("eur_foil"))})
        return out

    async def named(self, name: str) -> dict[str, Any] | None:
        try:
            card = await self.http.get_json(f"{API}/cards/named", params={"fuzzy": name}, ttl=7 * 24 * 3600)
        except NotFoundError:
            return None
        return normalize(card)
