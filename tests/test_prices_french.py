import pytest
from starlette.testclient import TestClient

from cardbrain import library, prices, store
from cardbrain.admin import build_admin_app
from cardbrain.mythic.links import parse_link

from . import fakes
from .conftest import DECK_URL, LIST_URL


@pytest.fixture
async def seeded(db, svc):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")  # enrich + price snapshot + French names
    yield
    fakes.PRICES.clear()


async def test_cards_unknown_by_oracle_id_are_enriched_by_printing_id(db, svc, seeded):
    with db.tx() as conn:
        row = conn.execute("SELECT keywords, edhrec_rank FROM oracle_cards WHERE oracle_id = 'o-goblin'").fetchone()
        assert row["keywords"] == '["Haste"]' and row["edhrec_rank"] == 900
    assert svc.enricher.status()["owned_without_scryfall_data"] == 0


async def test_french_names_are_fetched_and_searchable(db, svc, seeded):
    with db.tx() as conn:
        found = library.search_library(conn, query="anneau")
        by_text = library.search_library(conn, query='o:"ajoutez"')
        card = library.get_card(conn, "Anneau solaire")
    assert [c["name"] for c in found["cards"]] == ["Sol Ring"] and found["cards"][0]["name_fr"] == "Anneau solaire"
    assert [c["name"] for c in by_text["cards"]] == ["Sol Ring"]
    assert card["name"] == "Sol Ring"
    status = svc.enricher.status()
    assert status["french_names"] >= 2  # Sol Ring (Scryfall) + French printings already owned
    assert status["french_pending"] == 0


async def test_price_history_movers_and_report(db, svc, seeded):
    await svc.enricher.snapshot_prices(day="2099-01-01")
    fakes.PRICES.update({"s-solring": 3.0, "s-iter": 2.0})   # Sol Ring 1.5 -> 3.0, Iteration 4.0 -> 2.0
    await svc.enricher.snapshot_prices(day="2099-01-08")
    with db.tx() as conn:
        moves = prices.movers(conn, days=7)
        report = prices.report(conn, days=7)
        history = prices.card_history(conn, "Anneau solaire")
    assert moves["available"] and moves["from"] == "2099-01-01" and moves["to"] == "2099-01-08"
    assert moves["gainers"][0]["name"] == "Sol Ring" and moves["gainers"][0]["change_eur"] == 1.5
    loser = moves["losers"][0]
    assert loser["name"] == "Expressive Iteration" and loser["quantity"] == 1 and loser["change_pct"] == -50.0
    assert report["change_7d"]["change_eur"] < 0 or report["change_7d"]["change_eur"] > 0
    assert report["valuable_in_binders"] and all("image_url" not in c for c in report["most_valuable"])
    assert [p["eur"] for p in history["printings"][0]["history"]][-2:] == [1.5, 3.0]


async def test_movers_need_two_snapshots(db, svc, seeded):
    with db.tx() as conn:
        moves = prices.movers(conn, days=7)
    assert moves["available"] is False and "Un seul relevé" in moves["message"]


async def test_admin_pages_render_in_french_with_thumbnails(svc, seeded):
    await svc.enricher.refresh_tags(force=True)
    await svc.enricher.snapshot_prices(day="2099-01-01")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        home = client.get("/").text
        assert "Decks et classeurs" in home and "/art_crop/" in home
        lib = client.get("/library", params={"q": "anneau"}).text
        assert "Anneau solaire" in lib and "Accélération" in lib and "/art_crop/" in lib
        deck = client.get("/sources/1").text
        assert "Commandant" in deck and "Terrains" in deck
        page = client.get("/prices")
        assert page.status_code == 200 and "Valeur dans les classeurs" in page.text
        assert 'data-chart="value-series"' in page.text and '"day": "2099-01-01"' in page.text
        assert client.get("/prices", params={"days": 30}).status_code == 200


async def test_french_images_are_preferred(db, svc, seeded):
    with db.tx() as conn:
        card = library.search_library(conn, query="anneau", images=True)["cards"][0]
        assert card["image_url"].endswith("solring-fr.jpg")


def test_image_fr_migration_requeues_french_lookup(tmp_path):
    from cardbrain.db import Database

    db = Database(tmp_path / "old.db")
    db.init()
    with db.tx() as conn:  # simulate a database created before image_fr existed
        conn.execute("INSERT INTO oracle_cards (oracle_id, name, updated_at, fr_checked_at) VALUES ('x', 'X', 'now', 'done')")
        conn.execute("ALTER TABLE oracle_cards DROP COLUMN image_fr")
    db.init()
    with db.tx() as conn:
        assert conn.execute("SELECT fr_checked_at FROM oracle_cards WHERE oracle_id = 'x'").fetchone()[0] is None


def test_removed_purchase_watch_is_cleaned_from_old_databases(tmp_path):
    from cardbrain.db import Database

    db = Database(tmp_path / "old.db")
    db.init()
    with db.tx() as conn:  # what the removed Vinted purchase watch left behind
        conn.execute("CREATE TABLE buy_listings (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("CREATE INDEX buy_listings_title ON buy_listings (title)")
        conn.execute("CREATE TABLE buy_scans (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('buy_criteria', '{}'), ('buy_watch', '{}')")
        conn.execute("INSERT INTO notifications (created_at, kind, title, body, url) "
                     "VALUES ('now', 'buy', '🛒 Sol Ring', '', '/buy'), ('now', 'price', 'Hausse', '', NULL)")
    db.init()
    with db.tx() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert not {t for t in tables if t.startswith("buy_")}
        assert not conn.execute("SELECT 1 FROM app_settings WHERE key LIKE 'buy%'").fetchone()
        assert [r[0] for r in conn.execute("SELECT kind FROM notifications")] == ["price"]
