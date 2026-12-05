import json
import lzma

import pytest
from starlette.testclient import TestClient

from cardbrain import alerts, collection, library, mtgjson, store
from cardbrain.admin import build_admin_app
from cardbrain.mythic.links import parse_link

from . import fakes
from .conftest import DECK_URL, LIST_URL


@pytest.fixture
async def seeded(db, svc, fetcher):
    fetcher.payloads[DECK_URL]["deck"]["stats"] = {"games": 5, "wins": 3, "losses": 2, "rate": 60,
                                                   "by_commander": [{"name": "Jace", "image_uris": {"x": "y"}}]}
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")
    yield
    fakes.PRICES.clear()


async def test_deck_history_and_collection_changes(db, svc, fetcher, seeded):
    with db.tx() as conn:
        assert "Une seule version" in collection.deck_changes(conn, "Jace")["message"]
    main = fetcher.payloads[DECK_URL]["lists"]["main"]["grouped_cards"]
    main[1]["cards"] = []                                   # Sol Ring leaves the deck
    main[2]["cards"][0]["quantity"] = 3                     # one more Island
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        diff = collection.deck_changes(conn, "Jace")
        changes = collection.collection_changes(conn, days=1)
    assert diff["removed"] == [{"board": "main", "name": "Sol Ring", "quantity": 1}]
    assert diff["added"] == [{"board": "main", "name": "Island", "quantity": 1}]
    assert [s["source"] for s in changes["sources"]] == ["Jace"]


async def test_availability_and_build_plan(db, seeded):
    with db.tx() as conn:
        info = {c["name"]: c for c in collection.availability(conn, ["Goblin Guide", "Sol Ring", "Expressive Iteration"])}
        plan = collection.build_plan(conn, [("Goblin Guide", 3), ("Sol Ring", 1), ("Black Lotus", 1)])
    assert info["Goblin Guide"]["free"] == 2 and info["Goblin Guide"]["in_decks"] == []
    assert info["Sol Ring"]["free"] == 0 and info["Sol Ring"]["in_decks"][0]["deck"] == "Jace"
    # the maybeboard copy of Iteration is not considered "committed"
    assert info["Expressive Iteration"]["free"] == 1 and info["Expressive Iteration"]["in_decks"] == []
    assert plan["from_binders"] == [{"name": "Goblin Guide", "quantity": 2}]
    assert plan["from_other_decks"] == [{"name": "Sol Ring", "quantity": 1, "from_deck": "Jace"}]
    assert {(x["name"], x["quantity"]) for x in plan["to_buy"]} == {("Goblin Guide", 1), ("Black Lotus", 1)}


async def test_game_stats_are_kept_without_images(db, seeded):
    with db.tx() as conn:
        stats = collection.deck_stats(conn)
    assert stats[0]["stats"]["wins"] == 3
    assert "image_uris" not in json.dumps(stats)


async def test_wishlist_and_price_alerts(db, svc, seeded, monkeypatch):
    sent = []
    monkeypatch.setattr(svc.push, "send", lambda notes: sent.extend(notes) or len(notes))
    lotus = {"oracle_id": "o-lotus", "name": "Black Lotus"}
    with db.tx() as conn:
        alerts.wishlist_add(conn, lotus, target_eur=25000, note="un jour")
    await svc.enricher.snapshot_prices(day="2099-02-01")
    fakes.PRICES.update({"s-solring": 3.0})               # +100 % on an owned card
    await svc.enricher.snapshot_prices(day="2099-02-02")
    with db.tx() as conn:
        titles = [n["title"] for n in alerts.notifications(conn)]
        wish = alerts.wishlist(conn)
    assert any("Anneau solaire" in t and "+100" in t for t in titles)
    assert any("Black Lotus" in t for t in titles) and wish[0]["below_target"]
    assert sent  # pushed to devices
    # Same alerts are not repeated the same day.
    with db.tx() as conn:
        assert alerts.evaluate(conn) == []


def test_push_subscription_validation(svc):
    with pytest.raises(ValueError):
        svc.push.subscribe({"endpoint": "http://insecure", "keys": {"p256dh": "a", "auth": "b"}})
    svc.push.subscribe({"endpoint": "https://push.example/abc", "keys": {"p256dh": "a", "auth": "b"}})
    assert svc.push.count() == 1
    assert len(svc.push.public_key()) > 80  # base64url uncompressed P-256 point


def test_mtgjson_parsing(tmp_path):
    ids = tmp_path / "ids.csv.xz"
    with lzma.open(ids, "wt", encoding="utf-8") as fh:
        fh.write("uuid,scryfallId\nu1,s-solring\nu2,other\n")
    prices = tmp_path / "prices.json.xz"
    with lzma.open(prices, "wt", encoding="utf-8") as fh:
        json.dump({"meta": {}, "data": {
            "u1": {"paper": {"cardmarket": {"retail": {"normal": {"2026-09-01": 1.1, "2026-09-02": 1.2}}},
                             "tcgplayer": {"retail": {"foil": {"2026-09-01": 5.0}}}}},
            "u2": {"paper": {"cardmarket": {"retail": {"normal": {"2026-09-01": 9.9}}}}},
        }}, fh)
    uuids = mtgjson._uuid_map(ids, {"s-solring"})
    assert uuids == {"u1": "s-solring"}
    rows = sorted(mtgjson._price_rows(prices, uuids))
    assert rows == [("s-solring", "2026-09-01", 1.1, None, None, 5.0), ("s-solring", "2026-09-02", 1.2, None, None, None)]


async def test_mtgjson_backfill_fills_history_without_overwriting(db, settings, seeded, monkeypatch):
    await_day = "2026-09-02"
    with db.tx() as conn:
        conn.execute("INSERT INTO price_history (scryfall_id, day, eur) VALUES ('s-solring', ?, 7.0)", (await_day,))

    def fake_download(client, url, dest):
        if url.endswith("cardIdentifiers.csv.xz"):
            with lzma.open(dest, "wt", encoding="utf-8") as fh:
                fh.write("uuid,scryfallId\nu1,s-solring\n")
        else:
            with lzma.open(dest, "wt", encoding="utf-8") as fh:
                json.dump({"data": {"u1": {"paper": {"cardmarket": {"retail": {"normal": {
                    "2026-09-01": 1.1, "2026-09-02": 1.2}}}}}}}, fh)

    monkeypatch.setattr(mtgjson, "_download", fake_download)
    result = mtgjson.backfill(db, settings.data_dir)
    with db.tx() as conn:
        days = {r["day"]: r["eur"] for r in conn.execute("SELECT day, eur FROM price_history WHERE scryfall_id = 's-solring'")}
        values = [r[0] for r in conn.execute("SELECT day FROM value_history ORDER BY day")]
    assert result["rows"] == 1 and days["2026-09-01"] == 1.1 and days["2026-09-02"] == 7.0
    assert "2026-09-01" in values


async def test_admin_wishlist_alerts_and_push_endpoints(svc, db, seeded):
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        client.get("/")
        csrf = client.cookies["cb_csrf"]
        resp = client.post("/wishlist", data={"csrf": csrf, "card": "Anneau solaire", "target": "1,20"})
        assert resp.status_code == 200 and "ajoutée à la liste de souhaits" in resp.text
        page = client.get("/prices").text
        assert "Liste de souhaits" in page and "cible 1,20 €" in page
        assert "Activer les notifications" in client.get("/settings/alerts").text  # moved to Réglages
        assert client.get("/sources/1").status_code == 200
        assert "Victoires" in client.get("/sources/1").text
        key = client.get("/api/push/key").json()["key"]
        assert key
        sub = {"endpoint": "https://push.example/x", "keys": {"p256dh": "a", "auth": "b"}}
        assert client.post("/api/push/subscribe", json=sub).status_code == 403
        ok = client.post("/api/push/subscribe", json=sub, headers={"X-CSRF-Token": csrf})
        assert ok.json()["devices"] == 1


async def test_shopping_list_counts_other_decks_as_to_buy(db, svc, seeded):
    deck = await svc.analyzer.from_text(
        "Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n3 Goblin Guide\n1 Expressive Iteration\n5 Island\n1 Black Lotus")
    with db.tx() as conn:
        shop = collection.shopping_list(conn, deck)
    to_buy = {c["name"]: c for c in shop["cards"]}
    # Jace and Sol Ring are only in the Jace deck: to buy. Goblin Guide: 2 free in the binder, 1 to buy.
    assert to_buy["Jace, Test"]["in_other_decks"] == ["Jace"] and to_buy["Sol Ring"]["quantity"] == 1
    assert to_buy["Goblin Guide"]["quantity"] == 1
    assert "Expressive Iteration" not in to_buy        # free copy in the binder
    assert "Island" not in to_buy                       # basic lands excluded by default
    assert shop["cards"][0]["name"] == "Black Lotus"   # most expensive first
    assert "1 Black Lotus" in shop["text"] and shop["total_eur"] >= 20000


async def test_shopping_list_of_a_synced_deck_is_empty(db, svc, seeded):
    deck = await svc.analyzer.from_source("Jace")
    with db.tx() as conn:
        assert collection.shopping_list(conn, deck)["count"] == 0


async def test_binder_copy_linked_to_a_deck_counts_once(db, svc, fetcher, seeded):
    from .conftest import GOBLIN, LIST_URL, card

    goblins = fetcher.payloads[LIST_URL]["list"]["cards"][1]
    goblins["list_card_ids"] = [101, 102]
    linked = card("Goblin Guide", **GOBLIN)
    linked["collection"] = {"in": True, "from": {"id": 7999877, "name": "Classeur", "holding_id": 101},
                            "homes": [{"id": 7999877, "name": "Classeur", "holding_id": 101}]}
    fetcher.payloads[DECK_URL]["lists"]["main"]["grouped_cards"].append({"type": "Creature", "cards": [linked]})
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        info = collection.availability(conn, ["Goblin Guide"])[0]
        row = conn.execute("SELECT linked, linked_qty, linked_from FROM entries WHERE linked = '[101]'").fetchone()
        stats = library.library_stats(conn)
        found = library.search_library(conn, query="Goblin")["cards"][0]
    assert (row["linked"], row["linked_qty"], row["linked_from"]) == ("[101]", 1, "Classeur")
    # 2 copies in the binder, one of them sleeved in the Jace deck: 1 free, 2 owned in total
    assert info["free"] == 1 and info["total"] == 2
    assert info["in_decks"] == [{"deck": "Jace", "board": "main", "quantity": 1}]
    assert found["quantity"] == 2 and sorted((loc["source"], loc["quantity"]) for loc in found["locations"]) == [
        ("Classeur", 1), ("Jace", 1)]
    assert next(loc for loc in found["locations"] if loc["source"] == "Jace")["from"] == "Classeur"
    assert stats["copies"] == 7  # deck 4 linked + binder 3 (the Goblin in Jace counted once), maybeboard planned
    deck = await svc.analyzer.from_text("Commander\n1 Jace, Test\nDeck\n3 Goblin Guide")
    with db.tx() as conn:
        shop = {c["name"]: c for c in collection.shopping_list(conn, deck)["cards"]}
    assert shop["Goblin Guide"]["quantity"] == 2
