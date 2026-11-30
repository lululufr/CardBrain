"""Purchase watch: Vinted page parsing, title reading, card matching, valuation, scans and the Achat pages."""

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from cardbrain import alerts, buy, drafts, store
from cardbrain.admin import build_admin_app
from cardbrain.buy import SEVERAL, CardIndex, evaluate, parse_title, reference
from cardbrain.external.vinted import parse_catalog
from cardbrain.mythic.links import parse_link

from . import fakes
from .conftest import DECK_URL, LIST_URL


@pytest.fixture(autouse=True)
def vinted_reset():
    fakes.VINTED.clear()
    fakes.VINTED_CALLS.clear()
    fakes.VINTED_BLOCKED.clear()
    yield
    fakes.VINTED.clear()
    fakes.VINTED_CALLS.clear()
    fakes.VINTED_BLOCKED.clear()


@pytest.fixture
async def seeded(db, svc):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")


CRITERIA = dict(buy.DEFAULT_CRITERIA, min_price=0.5, max_price=60.0)


def row(title, price, total=None, **kw):
    return {"title": title, "price_eur": price, "total_eur": total if total is not None else price + 0.8,
            "currency": "EUR", "condition": "Très bon état", "name_lang": None, **kw}


# --- Vinted page ------------------------------------------------------------------------------------------

def test_parse_catalog_reads_items_from_the_flight_data():
    items = [fakes.vinted_item(11, "Sol Ring VF", 4.0, fee=0.9), fakes.vinted_item(12, "Jace, Test foil", 10.0)]
    page = parse_catalog(fakes.vinted_page(items, total_pages=3), "www.vinted.fr")
    assert [x.id for x in page.listings] == [11, 12]
    first = page.listings[0]
    assert first.url == "https://www.vinted.fr/items/11-sol-ring-vf"
    assert (first.price_eur, first.total_eur, first.currency) == (4.0, 4.9, "EUR")
    assert first.condition == "Très bon état" and first.brand == "Magic: The Gathering"
    assert first.photo_url.startswith("https://images1.vinted.net/")
    assert page.total_pages == 3


def test_parse_catalog_rejects_a_page_without_data():
    from cardbrain.external.http import ExternalError

    with pytest.raises(ExternalError):
        parse_catalog("<html><body>Captcha</body></html>", "www.vinted.fr")


# --- titles, names, values ---------------------------------------------------------------------------------

@pytest.mark.parametrize("title, qty, foil, langs, flag", [
    ("1x MTG Sol Ring borderless foil 703 eng", 1, True, {"en"}, None),
    ("Sol ring 2X", 2, False, set(), None),
    ("Anneau solaire VF x3 en très bon état", 3, False, {"fr"}, None),   # "en" is not English
    ("Sol Ring non foil ITA", 1, False, {"it"}, None),
    ("Lot de 4 cartes magic", 1, False, set(), "lot"),
    ("Deck Commander Lathril", 1, False, set(), "deck"),
    ("Sol Ring PSA 9", 1, False, set(), "graded"),
    ("Sol Ring custom proxy", 1, False, set(), "proxy"),
    ("Playset Swords to Plowshares", 4, False, set(), None),
    ("Sol Ring 2X2", 1, False, set(), None),                              # Double Masters 2022, not a quantity
    ("Carte Pokémon Dracaufeu", 1, False, set(), "other_game"),
])
def test_parse_title(title, qty, foil, langs, flag):
    info = parse_title(title)
    assert (info.quantity, info.foil, info.langs, info.flag) == (qty, foil, langs, flag)


def test_card_index_finds_the_card_of_a_title():
    index = CardIndex(["Sol Ring", "Swords to Plowshares", "Fire // Ice", "Never // Return", "Opt", "_____ Goblin",
                       "Secret Lair", "Island", "Shatter"], {"Anneau solaire": "Sol Ring"})
    find = lambda t: index.find(parse_title(t).norm)  # noqa: E731
    assert find("MTG Sonnenring (Sol Ring) Deutsch NM") == ("Sol Ring", "sol ring")
    assert find("Anneau Solaire VF") == ("Sol Ring", "anneau solaire")
    assert "anneau solaire" in index.french
    assert find("Swords to plowshares x4") == ("Swords to Plowshares", "swords to plowshares")
    assert find("Fire Ice foil") == ("Fire // Ice", "fire ice")
    assert find("Sol Ring never played") == ("Sol Ring", "sol ring")      # "Never" alone is not indexed
    assert find("Sol Ring + Swords to Plowshares") == SEVERAL               # two cards: not one listing price
    assert find("Sol Ring Shatter") == ("Sol Ring", "sol ring")             # a one-word name is likely a plain word
    assert find("Opt") is None and find("Goblin themed lot") is None and find("Island") is None
    assert find("Sol Ring secret lair") == ("Sol Ring", "sol ring")


def test_reference_prefers_the_printing_named_in_the_title():
    prints = [{"set": "c21", "number": "263", "eur": 1.0, "eur_foil": 3.0},
              {"set": "cmm", "number": "703", "eur": 9.0, "eur_foil": 25.0}]
    cheapest = reference(prints, parse_title("Sol Ring"))
    assert (cheapest["eur"], cheapest["set"], cheapest["cheapest"]) == (1.0, None, 1.0)
    assert reference(prints, parse_title("Sol Ring foil"))["eur"] == 3.0
    by_set = reference(prints, parse_title("Sol Ring CMM foil"))
    assert (by_set["eur"], by_set["set"], by_set["label"]) == (25.0, "CMM", "CMM foil")
    by_number = reference(prints, parse_title("Sol Ring borderless 703"))
    assert (by_number["eur"], by_number["label"]) == (9.0, "CMM n°703")
    assert reference(prints, parse_title("Sol Ring 2021"))["eur"] == 1.0  # a year is not a collector number
    assert reference([{"set": "x", "number": "1", "eur": None, "eur_foil": None}], parse_title("Sol Ring")) is None


def test_evaluate_deal_language_condition_and_needs():
    prints = [{"set": "tst", "number": "1", "eur": 3.0, "eur_foil": 30.0}]
    deal = evaluate(row("Jace foil ENG", 10.0, 11.2), CRITERIA, prints, None)
    assert deal["status"] == "match" and deal["is_deal"] == 1
    assert deal["margin_eur"] == round(30.0 - 11.2 - 3.0, 2) and deal["lang"] == "en"
    # Shipping eats the margin of a cheap card.
    assert evaluate(row("Jace", 1.0, 1.8), CRITERIA, prints, None)["reason"] == "marge insuffisante"
    assert evaluate(row("Jace ITA", 1.0), CRITERIA, prints, None)["reason"] == "langue : italien"
    assert evaluate(row("Jace", 1.0), {**CRITERIA, "allow_unknown_lang": False}, prints, None)["reason"] == \
        "langue non précisée"
    french_name = evaluate(row("Jace", 1.0, name_lang="fr"), {**CRITERIA, "allow_unknown_lang": False}, prints, None)
    assert french_name["lang"] == "fr" and french_name["reason"] == "marge insuffisante"  # language accepted
    bad = row("Jace", 1.0, condition="Satisfaisant")
    assert evaluate(bad, CRITERIA, prints, None)["reason"] == "état : satisfaisant"
    assert evaluate(row("Jace", 1.0), CRITERIA, None, None)["status"] == "pending"
    assert evaluate(row("Jace", 100.0), CRITERIA, prints, None)["reason"] == "prix hors de tes critères"
    # For a deck: fair price = cheapest printing + tolerance, shipping left out.
    need = {"for": ["Jace"], "quantity": 1, "target_eur": None}
    ok = evaluate(row("Jace", 2.5, 3.2), CRITERIA, prints, need)
    assert ok["is_need"] == 1 and ok["is_deal"] == 0 and json.loads(ok["need"])["limit_eur"] == 3.3
    assert evaluate(row("Jace", 3.0, 3.9), CRITERIA, prints, need)["reason"] == "trop cher pour tes decks"
    # Wishlist target price wins over the tolerance.
    assert evaluate(row("Jace", 3.0, 3.9), CRITERIA, prints, {**need, "target_eur": 4.0})["is_need"] == 1


def test_criteria_are_sanitized(db):
    with db.tx() as conn:
        crit = buy.set_criteria(conn, {"interval_hours": "5", "requests_per_scan": "500", "languages": ["fr", "xx"],
                                       "min_price": "3,5", "max_price": "1", "broad_queries": "magic\n\n MTG \nmtg\n",
                                       "min_condition": "bogus"})
        again = buy.get_criteria(conn)
    assert crit == again
    assert crit["interval_hours"] == buy.DEFAULT_CRITERIA["interval_hours"]  # 5 h is not offered
    assert crit["requests_per_scan"] == 20 and crit["languages"] == ["fr"]
    assert (crit["min_price"], crit["max_price"]) == (3.5, 3.5)
    assert crit["broad_queries"] == ["magic", "MTG"] and crit["min_condition"] == "good"


# --- scans -------------------------------------------------------------------------------------------------

def setup_market():
    fakes.VINTED["magic"] = [[
        fakes.vinted_item(102, "Jace, Test foil ENG", 10.0, fee=1.2),        # Cardmarket foil 30 € -> deal
        fakes.vinted_item(103, "Goblin Guide ITA", 0.6),                      # language refused
        fakes.vinted_item(104, "Lot 10 cartes magic Sol Ring", 5.0),          # a lot: set aside
        fakes.vinted_item(105, "Bague en argent", 12.0, brand="Bijoux"),      # not a card: ignored
    ]]
    fakes.VINTED["armageddon"] = [[fakes.vinted_item(101, "Armageddon VF", 2.0, fee=0.8)]]  # wishlist, target 5 €
    fakes.VINTED["swords to plowshares"] = [[fakes.vinted_item(106, "Swords to Plowshares NM", 0.7, fee=0.4)]]


async def test_scan_finds_deals_and_cards_for_decks_within_the_budget(db, svc, seeded):
    setup_market()
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "requests_per_scan": 3, "enabled": True})
        alerts.wishlist_add(conn, {"oracle_id": "o-geddon", "name": "Armageddon"}, 5.0, None)
        drafts.save(conn, name="Blanc", decklist="1 Swords to Plowshares", commander=None)
    result = await svc.buy.scan(trigger="test")
    assert result["status"] == "ok" and result["requests"] == 3
    assert len(fakes.VINTED_CALLS) == 3
    call = fakes.VINTED_CALLS[0]
    assert call["catalog[]"] == "4875" and call["order"] == "newest_first" and call["price_to"] == "60"
    with db.tx() as conn:
        deals = buy.results(conn, "deal")
        needs = buy.results(conn, "need")
        skipped = {r["reason"]: r["n"] for r in buy.skipped_summary(conn)}
        stored = {r[0] for r in conn.execute("SELECT id FROM buy_listings")}
        notes = alerts.notifications(conn)
    assert [d["id"] for d in deals] == [102]
    assert deals[0]["margin_eur"] == round(30.0 - 11.2 - 3.0, 2) and deals[0]["ref_label"] == "la moins chère, foil"
    assert {n["id"] for n in needs} == {101, 106}
    assert next(n for n in needs if n["id"] == 101)["need"]["for"] == ["liste de souhaits"]
    assert next(n for n in needs if n["id"] == 106)["need"]["for"] == ["brouillon Blanc"]
    assert skipped == {"langue : italien": 1, "lot ou plusieurs cartes": 1}
    assert 105 not in stored
    assert any(n["kind"] == "buy" and "3 annonces Vinted" in n["title"] for n in notes)
    # The page and Claude's tool read the same results.
    listing = buy.public_listing(deals[0])
    assert listing["url"].startswith("https://www.vinted.fr/items/102") and listing["language"] == "EN"


async def test_targeted_searches_take_turns(db, svc, seeded):
    setup_market()
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "requests_per_scan": 2})
        alerts.wishlist_add(conn, {"oracle_id": "o-geddon", "name": "Armageddon"}, 5.0, None)
        drafts.save(conn, name="Blanc", decklist="1 Swords to Plowshares", commander=None)
    await svc.buy.scan(trigger="test")
    await svc.buy.scan(trigger="test")
    targeted = [c["search_text"] for c in fakes.VINTED_CALLS if c["search_text"] != "magic"]
    assert sorted(targeted) == ["Armageddon", "Swords to Plowshares"]  # one each, wishlist first
    assert targeted[0] == "Armageddon"


async def test_second_page_only_when_the_first_was_all_new(db, svc):
    fakes.VINTED["magic"] = [[fakes.vinted_item(201, "Sol Ring", 3.0)], [fakes.vinted_item(200, "Sol Ring", 3.0)]]
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "requests_per_scan": 4,
                                "watch_decks": False, "watch_wishlist": False})
    await svc.buy.scan(trigger="test")
    assert [c.get("page", "1") for c in fakes.VINTED_CALLS] == ["1", "2"]
    fakes.VINTED_CALLS.clear()
    fakes.VINTED["magic"][0].insert(0, fakes.vinted_item(202, "Sol Ring", 3.0))  # one new listing on top
    await svc.buy.scan(trigger="test")
    assert [c.get("page", "1") for c in fakes.VINTED_CALLS] == ["1"]


async def test_vinted_refusal_pauses_the_watch(db, svc):
    fakes.VINTED_BLOCKED.add("magic")
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic", "mtg"], "enabled": True,
                                "watch_decks": False, "watch_wishlist": False})
    result = await svc.buy.scan(trigger="test")
    assert result["status"] == "blocked" and len(fakes.VINTED_CALLS) == 1  # stops at the first refusal
    assert svc.buy.blocked_until() is not None
    started, message = svc.buy.start_background("manual")
    assert not started and "pause" in message
    await svc.buy.tick()
    assert len(fakes.VINTED_CALLS) == 1


async def test_manual_scan_cooldown_and_schedule(db, svc):
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "enabled": False,
                                "watch_decks": False, "watch_wishlist": False})
    await svc.buy.tick()  # automatic scans off: nothing
    assert fakes.VINTED_CALLS == []
    await svc.buy.scan(trigger="test")
    started, message = svc.buy.start_background("manual")
    assert not started and "10 minutes" in message
    with db.tx() as conn:
        buy.set_criteria(conn, {"enabled": True, "interval_hours": 6})
    await svc.buy.tick()  # last scan just ran: not due yet
    assert len(fakes.VINTED_CALLS) == 1
    old = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
    with db.tx() as conn:
        conn.execute("UPDATE buy_scans SET started_at = ?", (old,))
    await svc.buy.tick()
    assert len(fakes.VINTED_CALLS) == 2


async def test_criteria_change_reevaluates_without_vinted(db, svc, seeded):
    setup_market()
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "requests_per_scan": 1,
                                "languages": ["fr", "en"]})
    await svc.buy.scan(trigger="test")
    calls = len(fakes.VINTED_CALLS)
    with db.tx() as conn:
        buy.set_criteria(conn, {"languages": ["fr", "en", "it"], "min_margin_eur": 0, "min_margin_pct": 0,
                                "shipping_eur": 0})
    await svc.buy.reevaluate()
    assert len(fakes.VINTED_CALLS) == calls
    with db.tx() as conn:
        ids = [d["id"] for d in buy.results(conn, "deal")]
    assert 102 in ids and 103 in ids  # Goblin Guide ITA at 0,60 € (cote 2 €) is now accepted and profitable


# --- pages and Claude ----------------------------------------------------------------------------------

async def test_buy_pages_and_criteria_form(db, svc, seeded):
    setup_market()
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "requests_per_scan": 1})
    await svc.buy.scan(trigger="test")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as admin:
        page = admin.get("/buy")
        assert page.status_code == 200
        assert 'href="/buy" class="active"' in page.text
        assert "https://www.vinted.fr/items/102" in page.text and 'rel="noopener noreferrer"' in page.text
        assert "https://*.vinted.net" in page.headers["content-security-policy"]
        assert admin.get("/buy/criteria").status_code == 200
        csrf = admin.cookies["cb_csrf"]
        resp = admin.post("/buy/criteria", data={
            "csrf": csrf, "enabled": "on", "interval_hours": "12", "requests_per_scan": "5", "languages": ["fr", "de"],
            "min_price": "1", "max_price": "40", "min_condition": "very_good", "shipping_eur": "2,5",
            "min_margin_eur": "4", "min_margin_pct": "25", "need_tolerance_pct": "15", "broad_queries": "mtg\nmagic vf",
        })
        assert resp.status_code == 200 and "Critères enregistrés" in resp.text
        for _ in range(200):  # let the background re-evaluation finish
            if not svc.buy._tasks:
                break
            time.sleep(0.02)
        with db.tx() as conn:
            crit = buy.get_criteria(conn)
        assert crit["enabled"] and crit["interval_hours"] == 12 and crit["languages"] == ["fr", "de"]
        assert not crit["allow_unknown_lang"] and not crit["notify"] and not crit["watch_decks"]  # unchecked boxes
        assert crit["shipping_eur"] == 2.5 and crit["broad_queries"] == ["mtg", "magic vf"]
        resp = admin.post("/buy/102/dismiss", data={"csrf": csrf})
        assert resp.status_code == 200
        with db.tx() as conn:
            assert conn.execute("SELECT dismissed FROM buy_listings WHERE id = 102").fetchone()[0] == 1
        resp = admin.post("/buy/scan", data={"csrf": csrf})  # last scan under 10 min ago
        assert "10 minutes" in resp.text


async def test_vinted_deals_tool(svc, db, seeded):
    import re

    from cardbrain.mcp_server import build_public_app

    from .test_oauth_mcp import _call_tool

    setup_market()
    with db.tx() as conn:
        buy.set_criteria(conn, {**CRITERIA, "broad_queries": ["magic"], "requests_per_scan": 1})
    await svc.buy.scan(trigger="test")
    admin = TestClient(build_admin_app(svc), base_url="https://admin.example.internal")
    admin.get("/")
    page = admin.post("/tokens", data={"csrf": admin.cookies["cb_csrf"], "name": "test"})
    token = re.search(r"\bcb_[A-Za-z0-9_-]{20,}", page.text).group(0)
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as public:
        result = _call_tool(public, token, "vinted_deals", {})
    assert [d["vinted_title"] for d in result["deals"]] == ["Jace, Test foil ENG"]
    assert result["deals"][0]["margin_eur"] > 0 and result["automatic_scans"] == "désactivées"
    assert result["last_scan"]["vinted_requests"] == 1
