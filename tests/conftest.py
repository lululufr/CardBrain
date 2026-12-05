"""Shared fixtures. Payloads mirror the shape of real api.mythic.tools responses (trimmed)."""

from __future__ import annotations

from typing import Any

import pytest

from cardbrain.config import Settings
from cardbrain.db import Database
from cardbrain.mythic.fetcher import FetchResult
from cardbrain.mythic.links import MythicLink
from cardbrain.oauth import CardBrainOAuthProvider
from cardbrain.services import build_services
from cardbrain.sync import SyncService

from . import fakes


def card(name: str, *, printed: str | None = None, sid: str, oid: str, type_line: str, mana: str = "",
         cmc: float = 0, ci: list[str] | None = None, text: str = "", qty: int = 1, finish: str = "nonfoil",
         legal: str = "legal", **extra: Any) -> dict[str, Any]:
    return {
        "scryfallid": sid, "oracleid": oid, "name": name, "printed_name": printed or name, "lang": "fr",
        "mana_cost": mana, "cmc": f"{cmc:.1f}", "type_line": type_line, "oracle_text": text,
        "printed_text": None, "colors": ci or [], "color_identity": ci or [], "quantity": qty,
        "finish": finish, "condition": "NM", "rarity": "rare", "set_code": "tst", "set_name": "Test Set",
        "collector_number": "1", "layout": "normal", "legalities": {"commander": legal, "modern": "legal"},
        "current_value_eur": 1.5, "current_value_eur_foil": 3.0, "current_value_usd": 2.0,
        "en_images": [{"normal": f"https://cards.scryfall.io/normal/{sid}.jpg"}], "card_faces": [],
        "list_card_id": abs(hash(sid)) % 10_000_000, "game_changer": False, **extra,
    }


def linked(raw: dict[str, Any], box: str = "Boîte des decks", first_holding: int = 5000) -> dict[str, Any]:
    """A deck card Mythic links to the user's collection (one holding per copy), as a connected read returns it.
    The box is not synced here, so the copies count in the deck."""
    homes = [{"id": 7000001, "name": box, "holding_id": first_holding + i} for i in range(raw["quantity"])]
    return {**raw, "collection": {"in": True, "from": homes[0], "homes": homes}}


SOL_RING = dict(sid="s-solring", oid="o-solring", type_line="Artifact", mana="{1}", cmc=1,
                text="{T}: Add {C}{C}.")
JACE = dict(sid="s-jace", oid="o-jace", type_line="Legendary Creature — Human Wizard", mana="{U}{B}{R}{W}",
            cmc=4, ci=["W", "U", "B", "R"], text="Whenever you draw a card, scry 1.")
ITERATION = dict(sid="s-iter", oid="o-iter", type_line="Sorcery", mana="{U}{R}", cmc=2, ci=["U", "R"],
                 text="Look at the top three cards of your library.")
ISLAND = dict(sid="s-island", oid="o-island", type_line="Basic Land — Island", ci=["U"])
GOBLIN = dict(sid="s-goblin", oid="o-goblin", type_line="Creature — Goblin", mana="{R}", cmc=1, ci=["R"],
              text="Haste")


def deck_payload() -> dict[str, Any]:
    return {
        "deck": {
            "id": 2100690, "name": "Jace", "formatid": 6, "colors": "WUBR", "commander": "s-jace", "commander_card_id": "c-jace",
            "partner": None, "companion": None, "privacy": "unlisted", "description": None,
            "owner": {"id": 439724, "username": "tester"}, "updated_at": "2026-11-28T14:45:57.208Z",
            "bracket": {"auto": 2, "metrics": {"fastManaCount": 1, "fastManaCards": [{"name": "Sol Ring", "images": [{"png": "x"}]}], "gameChangerCards": []}},
        },
        "lists": {
            "main": {"id": 1, "count": 4, "grouped_cards": [
                # Taken from the user's collection in Mythic (owned); the maybeboard card is only planned.
                {"type": "Commander", "cards": [linked(card("Jace, Test", **JACE), first_holding=5000)]},
                {"type": "Artifact", "cards": [linked(card("Sol Ring", **SOL_RING), first_holding=5010)]},
                {"type": "Land", "cards": [linked(card("Island", printed="Île", qty=2, **ISLAND), first_holding=5020)]},
            ]},
            "sideboard": {"id": 2, "count": 0, "grouped_cards": []},
            "maybeboard": {"id": 3, "count": 1, "grouped_cards": [
                {"type": "Sorcery", "cards": [card("Expressive Iteration", printed="Itération expressive", **ITERATION)]},
            ]},
        },
    }


def list_payload() -> dict[str, Any]:
    return {
        "list": {
            "id": 7999877, "name": "Classeur", "owner_userid": 439724, "type": 1, "count": 3,
            "pagination": {"page": 1, "has_next": False},
            "cards": [
                card("Expressive Iteration", printed="Itération expressive", finish="foil", **ITERATION),
                card("Goblin Guide", printed="Guide gobelin", qty=2, **GOBLIN),
            ],
        }
    }


class FakeFetcher:
    def __init__(self, payloads: dict[str, dict[str, Any]] | None = None):
        self.payloads = payloads or {}
        self.calls: list[str] = []

    async def fetch(self, link: MythicLink) -> FetchResult:
        self.calls.append(link.url)
        if link.url not in self.payloads:
            from cardbrain.mythic.fetcher import FetchError

            raise FetchError("lien privé")
        return FetchResult(payload=self.payloads[link.url], formats=None, api_url="https://api.mythic.tools/x")


DECK_URL = "https://mythic.tools/user/5V7gN6/deck/3yHBEL"
LIST_URL = "https://mythic.tools/user/5V7gN6/collection/list/4HgrEA"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path, public_base_url="https://cards.example.com",
        admin_base_url="https://admin.example.internal", secret_key="test-secret",
        public_rate_limit_per_minute=0,
    )


@pytest.fixture
def db(settings) -> Database:
    database = Database(settings.db_path)
    database.init()
    return database


@pytest.fixture
def fetcher() -> FakeFetcher:
    return FakeFetcher({DECK_URL: deck_payload(), LIST_URL: list_payload()})


@pytest.fixture
async def svc(settings, db, fetcher):
    services = build_services(settings, db, fetcher, transport=fakes.transport(), throttle=False)
    yield services
    await services.aclose()


@pytest.fixture
def sync(svc) -> SyncService:
    return svc.sync


@pytest.fixture
def provider(svc) -> CardBrainOAuthProvider:
    return svc.provider
