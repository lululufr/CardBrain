import json

import pytest
from starlette.testclient import TestClient

from cardbrain import deckservices, drafts, store
from cardbrain.admin import build_admin_app
from cardbrain.mythic.links import parse_link

from .conftest import DECK_URL, LIST_URL

DECKLIST = """Commander
1 Jace, Test

Deck
1 Sol Ring
1 Expressive Iteration
1 Goblin Guide
33 Island
"""


@pytest.fixture
async def seeded(db, svc):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")
    await svc.enricher.refresh_tags(force=True)


async def test_simulation_and_mana_advice(svc, seeded):
    deck = await svc.analyzer.from_text(DECKLIST)
    tags = svc.decks.tags_for(deck)
    sim = deckservices.simulate(deck, tags, iterations=2000, seed=1)
    assert sim["deck_lands"] == 33 and sim["cheap_ramp_cards"] == 1
    assert sim["hit_every_land_drop_pct"]["turn_1"] > 90
    assert sim["commander_mana_value"] == 4 and 0 < sim["commander_on_curve_pct"] <= 100
    assert sum(sim["opening_hand_lands_pct"].values()) == pytest.approx(100, abs=0.5)
    advice = deckservices.mana_advice(deck, tags)
    assert advice["lands"] == 33 and advice["recommended_lands"] >= 30
    assert advice["colored_sources"]["U"]["sources"] == 33
    assert advice["colored_sources"]["R"]["status"] == "insuffisant"  # no red source at all


async def test_sample_hands_are_reproducible(svc, seeded):
    deck = await svc.analyzer.from_text(DECKLIST)
    tags = svc.decks.tags_for(deck)
    a = deckservices.sample_hands(deck, tags, hands=2, seed=42)
    b = deckservices.sample_hands(deck, tags, hands=2, seed=42)
    assert a == b and len(a["hands"][0]["hand"]) == 7 and len(a["hands"][0]["next_draws"]) == 3
    assert a["commander"] == ["Jace, Test"]


async def test_edhrec_compare_upgrades_and_commanders(svc, seeded):
    deck = await svc.analyzer.from_text("Commander\n1 Jace, Test\nDeck\n1 Goblin Guide\n30 Island")
    cmp = await svc.decks.compare_with_edhrec(deck)
    owned = {s["name"] for s in cmp["suggestions_owned"]}
    to_buy = {s["name"] for s in cmp["suggestions_to_buy"]}
    assert {"Expressive Iteration", "Sol Ring"} <= owned and "Black Lotus" in to_buy
    assert cmp["unusual_picks"] == ["Goblin Guide"]
    up = await svc.decks.suggest_upgrades(deck, budget_eur=5)
    assert [s["name"] for s in up["add_from_collection"]][:1] == ["Expressive Iteration"]
    assert up["buy"] == [] and up["spent_eur"] == 0  # the Lotus is way over budget
    assert up["cut_candidates"][0] == "Goblin Guide"
    cmds = await svc.decks.suggest_commanders()
    assert cmds["commanders"][0]["commander"] == "Jace, Test"
    assert cmds["commanders"][0]["owned_of_average_deck"] == "1/2"


async def test_drafts_crud_and_versions(db):
    with db.tx() as conn:
        d = drafts.save(conn, name="Test", decklist=DECKLIST, commander="Jace, Test")
        assert d["card_count"] == 37
        d2 = drafts.save(conn, name="Test v2", decklist=DECKLIST + "1 Sol Ring\n", draft_id=d["id"])
        assert d2["previous_versions"] == 1 and d2["name"] == "Test v2"
        assert [x["id"] for x in drafts.list_all(conn)] == [d["id"]]
        assert drafts.delete(conn, d["id"]) and drafts.get(conn, d["id"]) is None


async def test_web_pages_drafts_practice_and_api(svc, db, seeded):
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck </script>", decklist=DECKLIST + "1 Black Lotus" + chr(10), commander="Jace, Test")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        assert "Decks préparés par Claude" in client.get("/").text
        page = client.get(f"/drafts/{d['id']}").text
        assert "Copier pour Mythic Tools" in page and "Commander\n1 Jace, Test" in page and "à acheter" in page
        practice = client.get(f"/practice/draft/{d['id']}").text
        raw = practice.split('id="deck-data">')[1].split("</script>")[0]
        data = json.loads(raw)
        assert data["title"] == "Mon deck </script>" and len(data["library"]) == 5
        assert client.get("/practice/source/1").status_code == 200
        partial = client.get("/library", params={"q": "t:creature", "partial": "results"}).text
        assert partial.lstrip().startswith("<p") and "<html" not in partial
        status = client.get("/api/status").json()
        assert status["sync_running"] is False and "enrich" in status
        assert client.get("/manifest.webmanifest").json()["lang"] == "fr"
        sw = client.get("/sw.js")
        assert sw.headers["service-worker-allowed"] == "/" and "cardbrain-dev" in sw.text
        with db.tx() as conn:
            oid = conn.execute("SELECT oracle_id FROM cards WHERE name = 'Sol Ring'").fetchone()[0]
        assert client.get(f"/api/prices/card/{oid}").json()[0]["series"]


async def test_admin_new_draft_form(svc, db):
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        client.get("/")
        resp = client.post("/drafts", data={"csrf": client.cookies["cb_csrf"], "name": "Test manuel",
                                            "commander": "Jace, Test", "decklist": "1 Sol Ring\n2 Island"})
        assert resp.status_code == 200 and "Brouillon enregistré" in resp.text and "Test manuel" in resp.text
        assert "Supprimer dans Mythic" not in resp.text
