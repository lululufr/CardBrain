"""Mythic collection markers on deck cards (owned, proxy, free in a binder, in another deck, not owned).

The payload shapes follow the Mythic web app's own code (deck page status, CollectionTrackerModal), read
2026-12-05: a deck card's `collection` holds `in` (linked to a collection copy), `from`/`homes` (where it came
from) and `matches` {exact, all, in_deck, has_in_deck}; each match names its list (binder) or deck.
"""

from __future__ import annotations

from typing import Any

from cardbrain import collection, library, store
from cardbrain.mythic.links import parse_link
from cardbrain.mythic.parser import collection_matches, collection_status, parse_deck_payload
from cardbrain.mythic_ops import MythicOps

from .conftest import DECK_URL, GOBLIN, ISLAND, JACE, SOL_RING, card, deck_payload
from .test_library import FakeReader
from .test_mythic_writer import FakeWriter

STP = dict(sid="s-stp", oid="o-stp", type_line="Instant", mana="{W}", cmc=1, ci=["W"], text="Exile target creature.")
GEDDON = dict(sid="s-geddon", oid="o-geddon", type_line="Sorcery", mana="{3}{W}", cmc=4, ci=["W"],
              text="Destroy all lands.")


def _copy(list_name: str, lcid: int, set_code: str = "tst", number: str = "1") -> dict[str, Any]:
    return {"list": {"id": 7000 + lcid, "name": list_name},
            "card": {"list_card_id": lcid, "cardid": f"c-{lcid}", "set_code": set_code, "collector_number": number,
                     "finish": "nonfoil"}}


def _in_deck(deck: str, lcid: int) -> dict[str, Any]:
    return {"source": "holding", "deck": {"id": 90 + lcid, "name": deck}, "card": {"list_card_id": lcid}}


def _matches(exact=(), alt=(), in_deck=()) -> dict[str, Any]:
    return {"in": False, "matches": {"exact": list(exact), "all": [*exact, *alt], "in_deck": list(in_deck),
                                     "has_in_deck": bool(in_deck)}}


def marked_payload() -> dict[str, Any]:
    payload = deck_payload()
    jace = card("Jace, Test", **JACE)
    jace["collection"] = {"in": True, "from": {"id": 7999877, "name": "Classeur", "holding_id": 11},
                          "homes": [{"id": 7999877, "name": "Classeur", "holding_id": 11}]}
    sol = card("Sol Ring", **SOL_RING)
    sol["collection"] = _matches(exact=[_copy("bulk", 501)], alt=[_copy("Classeur", 502, "c21", "263")],
                                 in_deck=[_in_deck("Valgavoth", 700)])
    island = card("Island", printed="Île", qty=2, **ISLAND)
    island["proxy"] = True
    island["collection"] = {"in": True, "homes": []}
    goblin = card("Goblin Guide", printed="Guide gobelin", **GOBLIN)
    # The same copy listed twice (several decks' views): counted once.
    goblin["collection"] = _matches(in_deck=[_in_deck("Lyra", 801), _in_deck("Lyra", 801)])
    stp = card("Swords to Plowshares", **STP)
    stp["collection"] = _matches()
    geddon = card("Armageddon", **GEDDON)
    geddon["collection"] = _matches(alt=[_copy("bulk", 601, "4ed", "2"), _copy("bulk", 602, "lea", "5")])
    payload["lists"]["main"]["grouped_cards"] = [
        {"type": "Commander", "cards": [jace]},
        {"type": "Artifact", "cards": [sol]},
        {"type": "Creature", "cards": [goblin]},
        {"type": "Instant", "cards": [stp]},
        {"type": "Sorcery", "cards": [geddon]},
        {"type": "Land", "cards": [island]},
    ]
    return payload


def test_status_follows_mythic_rule():
    snap = parse_deck_payload(marked_payload())
    by_name = {e.card.name: e for e in snap.entries}
    assert {n: e.status for n, e in by_name.items()} == {
        "Jace, Test": "owned", "Sol Ring": "exact_match", "Goblin Guide": "in_deck_only",
        "Swords to Plowshares": "none", "Armageddon": "alt_version", "Island": "proxy",
        "Expressive Iteration": None,  # maybeboard card without collection data: unknown, not "not owned"
    }
    assert by_name["Sol Ring"].matches == {
        "exact": [{"list": "bulk", "copies": 1}],
        "alt": [{"list": "Classeur", "copies": 1, "printings": ["C21 263"]}],
        "decks": [{"deck": "Valgavoth", "copies": 1}],
    }
    assert by_name["Goblin Guide"].matches == {"decks": [{"deck": "Lyra", "copies": 1}]}
    assert by_name["Armageddon"].matches == {"alt": [{"list": "bulk", "copies": 2, "printings": ["4ED 2", "LEA 5"]}]}
    assert by_name["Jace, Test"].matches is None and by_name["Jace, Test"].linked_from == "Classeur"
    assert by_name["Island"].linked_qty == 0  # a proxy is not a collection copy


def test_status_without_collection_data_is_unknown():
    assert collection_status({"name": "x"}) is None
    assert collection_status({"collection": {"in": False}}) is None  # no matches: cannot tell missing from elsewhere
    assert collection_status({"collection": {"in": False, "matches": {"exact": [], "all": []}}}) == "none"
    assert collection_matches({"collection": {"matches": {"exact": "oops", "in_deck": [None, 3]}}}) is None


async def _sync(db, sync, fetcher, connected: bool) -> None:
    fetcher.payloads[DECK_URL] = marked_payload()
    if connected:
        sync.reader = FakeReader({DECK_URL: marked_payload()})
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await sync.run(trigger="test")


async def test_anonymous_read_keeps_only_links(db, sync, fetcher):
    await _sync(db, sync, fetcher, connected=False)
    with db.tx() as conn:
        rows = dict(conn.execute("SELECT c.name, e.collection_status FROM entries e "
                                 "JOIN cards c ON c.scryfall_id = e.scryfall_id").fetchall())
        detail = collection.deck_collection_status(conn, "Jace")
    assert rows["Jace, Test"] == "owned" and rows["Island"] == "proxy"
    assert rows["Swords to Plowshares"] is None and rows["Sol Ring"] is None
    assert detail["known"] is True and detail["summary"]["unknown"] == 4


async def test_deck_collection_status_detail(db, sync, fetcher):
    await _sync(db, sync, fetcher, connected=True)
    with db.tx() as conn:
        detail = collection.deck_collection_status(conn, "Jace")
        only = collection.deck_collection_status(conn, "Jace", ["in_deck_only", "bogus"])
        overview = collection.deck_collection_status(conn)
        contents = library.get_source_contents(conn, "Jace")
        binder = collection.deck_collection_status(conn, "nope")

    assert detail["summary"] == {"owned": 1, "exact_match": 1, "in_deck_only": 1, "none": 1, "alt_version": 1,
                                 "proxy": 2}
    cards = detail["cards"]
    assert cards["owned"] == [{"name": "Jace, Test", "quantity": 1, "board": "commander", "from": "Classeur"}]
    assert cards["exact_match"][0]["free_same_printing"] == [{"list": "bulk", "copies": 1}]
    assert cards["exact_match"][0]["in_other_decks"] == [{"deck": "Valgavoth", "copies": 1}]
    assert cards["in_deck_only"] == [{"name": "Goblin Guide", "name_fr": "Guide gobelin", "quantity": 1,
                                      "in_other_decks": [{"deck": "Lyra", "copies": 1}]}]
    assert cards["none"][0]["name"] == "Swords to Plowshares" and detail["to_buy_eur"] == cards["none"][0]["price_eur"]
    assert set(detail["actions"]) == {"exact_match", "alt_version", "in_deck_only", "none"}
    assert "Expressive Iteration" not in str(detail)  # maybeboard left out

    assert list(only["cards"]) == ["in_deck_only"] and only["summary"] == detail["summary"]
    assert overview["decks"] == [{"id": 1, "deck": "Jace", "synced_at": detail["synced_at"],
                                  "summary": detail["summary"]}]
    assert binder is None

    main = {c["name"]: c for cards_ in contents["boards"]["main"].values() for c in cards_}
    assert main["Goblin Guide"]["collection"] == "in_deck_only" and main["Island"]["collection"] == "proxy"
    assert contents["collection_status"]["summary"] == detail["summary"]


async def test_take_from_decks_preview_uses_markers(db, svc, fetcher):
    await _sync(db, svc.sync, fetcher, connected=True)
    ops = MythicOps(db, FakeWriter(), svc.analyzer, svc.sync)
    preview = await ops.preview_take("Jace")
    assert preview["ready"] is True and preview["based_on"] == "marqueurs de collection Mythic"
    assert preview["moves"] == [{"name": "Goblin Guide", "quantity": 1, "from_deck": "Lyra"}]
    reasons = {x["name"]: x["reason"] for x in preview["not_takeable"]}
    assert set(reasons) == {"Sol Ring", "Armageddon", "Swords to Plowshares"}
    assert "mythic_link_collection" in reasons["Sol Ring"]
    # Asking for one card by its French name.
    assert (await ops.preview_take("Jace", ["Guide gobelin"]))["moves"][0]["from_deck"] == "Lyra"
    assert (await ops.preview_take("Jace", ["Sol Ring"]))["ready"] is False


async def test_deck_page_shows_markers(db, svc, fetcher):
    from starlette.testclient import TestClient

    from cardbrain.admin import build_admin_app

    await _sync(db, svc.sync, fetcher, connected=True)
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        page = client.get("/sources/1").text
    assert "Possédées 1" in page and "Libres en classeur 1" in page and "À acheter 1" in page
    assert 'class="mark mark-in_deck_only"' in page and 'title="Dans un autre deck"' in page
    assert 'role="img" title="Possédées"' not in page  # owned cards carry no dot


async def test_mythic_is_the_source_of_truth_for_ownership(db, svc, fetcher):
    """Owned = what Mythic counts in the collection: binder copies, and deck cards it links to the collection.
    An unlinked deck card is only planned; a binder copy taken by a deck counts once, in that deck."""
    from .conftest import LIST_URL, list_payload

    deck = deck_payload()
    stp = card("Swords to Plowshares", **STP)
    stp["collection"] = _matches()  # in the deck, but Mythic says: not owned
    goblin = card("Goblin Guide", **GOBLIN)  # sleeved from the binder (holding 101)
    goblin["collection"] = {"in": True, "from": {"id": 7999877, "name": "Classeur", "holding_id": 101},
                            "homes": [{"id": 7999877, "name": "Classeur", "holding_id": 101}]}
    deck["lists"]["main"]["grouped_cards"] += [{"type": "Instant", "cards": [stp]}, {"type": "Creature", "cards": [goblin]}]
    binder = list_payload()
    binder["list"]["cards"][1]["list_card_ids"] = [101, 102]
    svc.sync.reader = FakeReader({DECK_URL: deck, LIST_URL: binder})
    with db.tx() as conn:
        deck_id, _ = store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")

    with db.tx() as conn:
        assert library.search_library(conn, query="Swords")["total"] == 0  # not owned: not in the library
        scoped = library.search_library(conn, query="deck:Jace Swords")["cards"][0]
        stp_info = collection.availability(conn, ["Swords to Plowshares"])[0]
        check = library.check_cards(conn, ["1 Swords to Plowshares", "2 Goblin Guide"])
        stats = library.library_stats(conn)
        goblins = collection.availability(conn, ["Goblin Guide"])[0]
    assert scoped["quantity"] == 0 and "locations" not in scoped
    assert scoped["planned_in"] == [{"deck": "Jace", "board": "main", "quantity": 1, "collection": "none"}]
    assert stp_info == {"name": "Swords to Plowshares", "total": 0, "free": 0, "in_decks": [],
                        "planned_in_decks": [{"deck": "Jace", "board": "main", "quantity": 1, "collection": "none"}]}
    assert [m["name"] for m in check["missing"]] == ["Swords to Plowshares"]
    assert check["owned"][0]["owned"] == 2  # 1 free in the binder + 1 in the Jace deck, not 3
    assert stats["copies"] == 7  # deck: Jace, Sol Ring, 2 Island, Goblin; binder: Iteration + 1 free Goblin
    assert goblins["free"] == 1 and goblins["in_decks"] == [{"deck": "Jace", "board": "main", "quantity": 1}]

    with db.tx() as conn:  # the deck is gone from CardBrain: its Goblin is free again in the binder
        store.delete_source(conn, deck_id)
        assert collection.availability(conn, ["Goblin Guide"])[0]["free"] == 2


async def test_home_page_shows_what_is_left_per_deck(db, svc, fetcher):
    from starlette.testclient import TestClient

    from cardbrain.admin import build_admin_app

    await _sync(db, svc.sync, fetcher, connected=True)
    with db.tx() as conn:
        # Sol Ring (same printing) and Armageddon (other printing) are free in a binder, Goblin Guide sits in Lyra.
        assert collection.deck_todo(conn) == {1: {"take": 2, "elsewhere": 1, "buy": 1, "complete": False}}

    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        page = client.get("/").text  # Mythic not connected: the counts, no button
        assert "2 à prendre" in page and "1 à acheter" in page and "1 dans un autre deck" in page
        assert "/sources/1/link" not in page

        fake = FakeWriter()
        svc.mythic.writer = fake
        page = client.get("/").text
        assert 'action="/sources/1/link"' in page and 'name="from_page" value="home"' in page
        resp = client.post("/sources/1/link", data={"csrf": client.cookies["cb_csrf"], "from_page": "home"},
                           follow_redirects=False)
        assert resp.status_code == 303 and resp.headers["location"].startswith("/?ok=")


async def test_deck_todo_complete_and_unknown(db, sync, fetcher):
    await _sync(db, sync, fetcher, connected=False)  # read anonymously: markers unknown, nothing to show
    with db.tx() as conn:
        assert collection.deck_todo(conn) == {}
        conn.execute("UPDATE entries SET collection_status = 'owned'")
        assert collection.deck_todo(conn) == {1: {"take": 0, "elsewhere": 0, "buy": 0, "complete": True}}
