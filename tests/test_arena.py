from starlette.testclient import TestClient

from cardbrain import arena, drafts
from cardbrain.admin import build_admin_app

DECK = "Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n1 Armageddon\n10 Island\nSideboard\n1 Goblin Guide\nMaybeboard\n1 Swords to Plowshares"


def test_arena_names_use_front_faces():
    dfc = {"name": "Delver of Secrets // Insectile Aberration", "layout": "transform",
           "card_faces": [{"name": "Delver of Secrets"}, {"name": "Insectile Aberration"}]}
    split = {"name": "Fire // Ice", "layout": "split", "card_faces": [{"name": "Fire"}, {"name": "Ice"}]}
    assert arena.arena_name(dfc) == "Delver of Secrets" and arena.arena_name(split) == "Fire // Ice"


async def test_arena_export_sets_aside_missing_cards(svc):
    deck = await svc.analyzer.from_text(DECK)
    out = await arena.export(svc.scryfall, deck)
    assert out["text"] == "Commander\n1 Jace, Test\n\nDeck\n1 Armageddon\n10 Island\n\nSideboard\n1 Goblin Guide"
    assert [m["name"] for m in out["missing"]] == ["Sol Ring"] and out["count"] == 13
    assert out["warnings"] == ["Armageddon : bannie en Brawl"] and out["format"] == "Brawl historique"
    kept = await arena.export(svc.scryfall, deck, include_missing=True)
    assert "1 Sol Ring" in kept["text"]


async def test_arena_page(svc, db):
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck", decklist=DECK)
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        assert "/arena/draft/" in client.get(f"/drafts/{d['id']}").text
        page = client.get(f"/arena/draft/{d['id']}").text
    assert "Copier pour MTG Arena" in page and "Pas sur Arena" in page and "Sol Ring" in page


async def test_arena_lookup_batches_long_decks(svc):
    # 100 cards -> several Scryfall queries, each under its length limit
    ids = [f"o-{i:034d}" for i in range(100)] + ["o-goblin"]
    found = await svc.scryfall.arena_cards(ids)
    assert list(found) == ["o-goblin"]
