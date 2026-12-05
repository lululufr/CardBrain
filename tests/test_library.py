from cardbrain import library, store
from cardbrain.mythic.links import parse_link

from .conftest import DECK_URL, LIST_URL


async def _seed(db, sync):
    with db.tx() as conn:
        deck_id, _ = store.add_source(conn, parse_link(DECK_URL))
        list_id, _ = store.add_source(conn, parse_link(LIST_URL))
    run_id = await sync.run(trigger="test")
    return deck_id, list_id, run_id


async def test_sync_stores_sources_and_runs(db, sync):
    deck_id, list_id, run_id = await _seed(db, sync)
    with db.tx() as conn:
        run = conn.execute("SELECT * FROM sync_runs WHERE id = ?", (run_id,)).fetchone()
        sources = {s["id"]: s for s in library.list_sources(conn)}
    assert run["status"] == "ok" and run["sources_ok"] == 2
    assert sources[deck_id]["name"] == "Jace" and sources[deck_id]["commander"] == "Jace, Test"
    assert sources[list_id]["card_count"] == 3


async def test_sync_error_is_recorded_per_source(db, sync):
    with db.tx() as conn:
        bad_id, _ = store.add_source(conn, parse_link("https://mythic.tools/user/x/deck/private"))
        store.add_source(conn, parse_link(DECK_URL))
    run_id = await sync.run(trigger="test")
    with db.tx() as conn:
        run = conn.execute("SELECT * FROM sync_runs WHERE id = ?", (run_id,)).fetchone()
        bad = conn.execute("SELECT * FROM sources WHERE id = ?", (bad_id,)).fetchone()
    assert run["status"] == "partial" and run["sources_failed"] == 1
    assert bad["status"] == "error" and "privé" in bad["last_error"]


async def test_search_aggregates_across_sources(db, sync):
    await _seed(db, sync)
    with db.tx() as conn:
        res = library.search_library(conn, name="Iteration")
    assert res["total"] == 1
    card = res["cards"][0]
    assert card["quantity"] == 1  # the binder copy; the deck's maybeboard slot is not linked: planned, not owned
    assert card["planned_in"] == [{"deck": "Jace", "board": "maybeboard", "quantity": 1}]
    assert {loc["board"] for loc in card["locations"]} == {"binder"}


async def test_search_full_text_french_and_filters(db, sync):
    await _seed(db, sync)
    with db.tx() as conn:
        fr = library.search_library(conn, text="iteration expressive")  # accents removed by the tokenizer
        identity = library.search_library(conn, color_identity_within="R")
        creatures = library.search_library(conn, type_contains="Creature", cmc_max=1)
        binders_only = library.search_library(conn, name="Sol Ring", exclude_decks=True)
    assert [c["name"] for c in fr["cards"]] == ["Expressive Iteration"]
    assert {c["name"] for c in identity["cards"]} == {"Goblin Guide", "Sol Ring"}  # colorless fits anywhere
    assert [c["name"] for c in creatures["cards"]] == ["Goblin Guide"]
    assert binders_only["total"] == 0


async def test_get_card_and_deck_contents(db, sync):
    deck_id, _, _ = await _seed(db, sync)
    with db.tx() as conn:
        card = library.get_card(conn, "Île")
        deck = library.get_source_contents(conn, "jace")
    assert card["name"] == "Island" and card["total_quantity"] == 2
    assert deck["id"] == deck_id
    assert deck["deck"]["commander"] == "Jace, Test"
    assert deck["counts"] == {"commander": 1, "main": 3, "maybeboard": 1}
    assert list(deck["boards"]) == ["commander", "main", "maybeboard"]


async def test_check_cards_decklist(db, sync):
    await _seed(db, sync)
    with db.tx() as conn:
        res = library.check_cards(conn, ["1 Sol Ring", "3x Goblin Guide", "Île", "1 Black Lotus (LEA) 232", "# comment"])
    assert [c["name"] for c in res["owned"]] == ["Sol Ring", "Island"]
    assert {c["name"] for c in res["missing"]} == {"Goblin Guide", "Black Lotus"}


async def test_delete_source_drops_orphan_cards(db, sync):
    deck_id, _, _ = await _seed(db, sync)
    with db.tx() as conn:
        store.delete_source(conn, deck_id)
        names = {r["name"] for r in conn.execute("SELECT name FROM cards")}
    assert names == {"Expressive Iteration", "Goblin Guide"}


async def test_resync_replaces_entries(db, sync, fetcher):
    await _seed(db, sync)
    fetcher.payloads[LIST_URL]["list"]["cards"] = fetcher.payloads[LIST_URL]["list"]["cards"][:1]
    await sync.run(trigger="test")
    with db.tx() as conn:
        res = library.search_library(conn, name="Goblin")
    assert res["total"] == 0


class FakeReader:
    def __init__(self, payloads, fail=None):
        self.payloads, self.fail, self.configured, self.calls = payloads, fail, True, []

    async def fetch_many(self, links):
        from cardbrain.mythic.fetcher import FetchResult

        self.calls.append([link.url for link in links])
        if self.fail:
            raise self.fail
        return {link.url: FetchResult(payload=self.payloads[link.url], formats=None, api_url="x")
                for link in links if link.url in self.payloads}


async def test_private_source_is_read_with_the_mythic_session(db, sync):
    from .conftest import deck_payload

    private = "https://mythic.tools/user/5V7gN6/deck/PrivateDeck"
    sync.reader = FakeReader({private: deck_payload()})
    with db.tx() as conn:
        source_id, _ = store.add_source(conn, parse_link(private))
    run_id = await sync.run(trigger="test")
    with db.tx() as conn:
        src = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        run = conn.execute("SELECT * FROM sync_runs WHERE id = ?", (run_id,)).fetchone()
    assert src["status"] == "ok" and src["card_count"] == 5  # the anonymous fetcher has no copy of it
    assert run["status"] == "ok" and run["message"] is None


async def test_expired_session_falls_back_to_shared_links(db, sync):
    from cardbrain.mythic.writer import NotLoggedIn

    sync.reader = FakeReader({}, fail=NotLoggedIn("Session Mythic Tools expirée"))
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    run_id = await sync.run(trigger="test")
    with db.tx() as conn:
        run = conn.execute("SELECT * FROM sync_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["status"] == "ok" and run["sources_ok"] == 1
    assert "Lecture connectée impossible" in run["message"]
