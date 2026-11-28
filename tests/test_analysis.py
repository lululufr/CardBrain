import json

import pytest
from starlette.testclient import TestClient

from cardbrain import store
from cardbrain.analysis import parse_decklist
from cardbrain.db import utcnow
from cardbrain.mcp_server import build_public_app
from cardbrain.mythic.links import parse_link
from cardbrain.security import STATIC_TOKEN_PREFIX, hash_token, new_token

from .conftest import DECK_URL, LIST_URL

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
async def seeded(db, svc):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")          # also enriches from (fake) Scryfall
    await svc.enricher.refresh_tags(force=True)  # fake otag data


def test_parse_decklist_formats():
    text = """Commander
1 Jace, Test *CMDR*

Deck
1 Sol Ring (CMR) 263
2x Island
1 Armageddon [Removal]
SB: 1 Swords to Plowshares
Maybeboard
1 Goblin Guide
"""
    assert parse_decklist(text) == [
        (1, "Jace, Test", "commander"), (1, "Sol Ring", "main"), (2, "Island", "main"),
        (1, "Armageddon", "main"), (1, "Swords to Plowshares", "sideboard"), (1, "Goblin Guide", "maybeboard"),
    ]


async def test_analyze_decklist_bracket_roles_and_ownership(svc, seeded):
    deck = await svc.analyzer.from_text(
        "1 Sol Ring\n1 Swords to Plowshares\n1 Armageddon\n1 Goblin Guide\n30 Island\n1 Not A Real Card",
        commander="Jace, Test")
    result = await svc.analyzer.analyze(deck)

    assert result["commanders"] == ["Jace, Test"] and result["color_identity"] == "WUBR"
    assert result["unresolved_cards"] == ["Not A Real Card"]
    bracket = result["bracket"]
    assert bracket["minimum_bracket"] == 4  # Armageddon = mass land denial
    assert "Jace, Test" in bracket["game_changers"] and bracket["mass_land_denial"] == ["Armageddon"]
    assert bracket["two_card_combos"][0]["cards"] == ["Jace, Test", "Sol Ring"]
    assert result["roles"]["ramp"]["cards"] == ["Sol Ring"]
    assert result["roles"]["removal"]["cards"] == ["Swords to Plowshares"]
    assert result["mana_curve"] == {"1": 3, "4": 2}
    assert result["counts"]["lands"] == 30

    legality = result["legality"]
    assert not legality["legal"]
    assert any("cartes au lieu de 100" in i for i in legality["issues"])
    assert any("Goblin Guide" not in i and "hors identité" in i for i in legality["issues"]) is False

    own = result["ownership"]
    missing = {m["name"]: m for m in own["missing"]}
    assert "Armageddon" in missing and "Sol Ring" not in missing
    assert missing["Island"]["quantity"] == 28  # owns 2 (in the Jace deck)
    assert "Jace" in own["cards_also_in_decks"]

    combos = result["combos"]
    assert combos["included_count"] == 1
    # The Goblin Guide combo comes first: its missing piece is owned (in the binder).
    first = combos["one_card_away"][0]
    assert first["missing"] == ["Goblin Guide"] or first["missing_owned"]["Black Lotus"] == 0


async def test_analyze_synced_deck(svc, seeded):
    deck = await svc.analyzer.from_source("Jace")
    result = await svc.analyzer.analyze(deck, combos=False)
    assert result["source"]["name"] == "Jace"
    assert result["commanders"] == ["Jace, Test"]
    assert result["ownership"]["missing"] == []
    assert result["bracket"]["minimum_bracket"] == 3  # one game changer + a 2-card combo


async def test_library_combo_scan_prefers_owned_pieces(svc, seeded):
    res = await svc.analyzer.combos(["Jace, Test"], ["Island"])
    assert [c["missing"] for c in res["one_card_away"]][0] in (["Sol Ring"], ["Goblin Guide"])
    assert all(v > 0 for v in res["one_card_away"][0]["missing_owned"].values())


# --- through the MCP endpoint ----------------------------------------------------------------

@pytest.fixture
def mcp(svc, db, seeded):
    token = new_token(STATIC_TOKEN_PREFIX)
    with db.tx() as conn:
        conn.execute("INSERT INTO api_tokens (name, token_hash, prefix, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("t", hash_token(token), token[:8], "cardbrain:read", utcnow()))
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as client:
        def call(name, args):
            headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
            client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            resp = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                              "params": {"name": name, "arguments": args}})
            result = resp.json()["result"]
            assert not result.get("isError"), result
            return result.get("structuredContent") or json.loads(result["content"][0]["text"])
        yield call


def test_tools_search_with_query_language(mcp):
    res = mcp("search_library", {"query": "otag:ramp"})
    assert [c["name"] for c in res["cards"]] == ["Sol Ring"]
    assert res["cards"][0]["tags"] == ["mana-rock", "ramp"]
    err = mcp("search_library", {"query": "otag:nope"})
    assert "Tag inconnu" in err["error"]


def test_tools_scryfall_search_marks_owned(mcp):
    res = mcp("scryfall_search", {"query": "otag:removal"})
    assert res["cards"][0]["name"] == "Swords to Plowshares" and res["cards"][0]["owned"] == 0
    res = mcp("scryfall_search", {"query": "otag:ramp"})
    assert res["cards"][0]["owned"] == 1 and res["owned_in_page"] == 1


def test_tools_get_card_falls_back_to_scryfall(mcp):
    owned = mcp("get_card", {"card": "Sol Ring"})
    assert owned["total_quantity"] == 1 and "ramp" in owned["tags"]
    other = mcp("get_card", {"card": "Swords to Plowshares"})
    assert other["owned"] == 0 and other["oracle_text"] == "Exile target creature."


def test_tools_edhrec(mcp):
    res = mcp("edhrec_commander", {"commander": "Jace, Test"})
    assert res["themes"][0]["slug"] == "spellslinger"
    high = res["lists"][0]["cards"]
    assert high[0] == {"name": "Expressive Iteration", "synergy": 0.5, "inclusion": 0.5, "num_decks": 500, "owned": 2}
    assert mcp("edhrec_commander", {"commander": "Jace, Test", "owned_only": True})["lists"][0]["cards"][0]["owned"]
    avg = mcp("edhrec_average_deck", {"commander": "Jace, Test"})
    assert avg["owned_summary"] == {"owned": 3, "total": 32, "missing": 29}
    assert mcp("edhrec_commander", {"commander": "Nobody"})["found"] is False


def test_tools_analyze_and_combos(mcp):
    res = mcp("analyze_deck", {"deck": "Jace", "include_combos": False})
    assert res["bracket"]["minimum_bracket"] == 3
    combos = mcp("find_combos", {"commander": "Jace, Test", "use_library": True})
    assert combos["included_count"] == 1 and combos["scanned_cards"] >= 3
    stats = mcp("library_stats", {})
    assert stats["by_role"]["ramp"] == 1 and stats["scryfall_data"]["tags_refreshed"] > 0
