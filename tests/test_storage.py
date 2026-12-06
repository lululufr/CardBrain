"""Physical storage (iPhone app, « Rangement »): containers, rows, computed places, routes and the app's API."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from cardbrain import storage
from cardbrain.admin import build_admin_app
from cardbrain.db import utcnow
from cardbrain.mcp_server import build_public_app
from cardbrain.security import SCOPE_READ, hash_token

# (name, colors, type_line, set, number, qty, printed name if French)
BULK = [
    ("Abrade", "R", "Instant", "dmu", "1", 1, None),
    ("Burn the Accursed", "R", "Instant", "vow", "2", 1, None),
    ("Pyroclasm", "R", "Sorcery", "m10", "3", 2, None),
    ("Vengeful Possession", "R", "Sorcery", "vow", "4", 1, None),
    ("Puppet Crafting", "G", "Sorcery", "dsk", "5", 1, None),
    ("Rustvine Cultivator", "G", "Creature — Elf", "bro", "6", 1, None),
    ("Éclat de lave", "R", "Instant", "dmu", "7", 1, None),  # English name with an accent: sorted as "Eclat"
    ("Cult Healer", "W", "Creature — Human", "dsk", "8", 1, "Guérisseuse du culte"),
    ("Kill Shot", "W", "Instant", "dsk", "9", 1, None),
    ("Sol Ring", "", "Artifact", "c21", "10", 1, None),
    ("Command Tower", "", "Land", "c21", "11", 1, None),
    ("Fire // Ice", "UR", "Instant", "mh2", "12", 1, None),
    ("Mox Amber", "C", "Legendary Artifact", "dom", "13", 1, None),
]
CLASSEUR = [("Abhorrent Oculus", "U", "Creature", "mh3", "42", 1, None),
            ("Enduring Vitality", "G", "Enchantment Creature", "dsk", "222", 1, None),
            ("Polluted Delta", "", "Land", "mh3", "224", 1, None)]
# Deck "Aerid": (name, colors, type, status, matches, linked_from, quantity)
DECK = [
    ("Burst Lightning", "R", "Instant", "exact_match", {"exact": [{"list": "bulk", "copies": 1}]}, None, 1),
    ("Rabid Bite", "G", "Sorcery", "alt_version",
     {"alt": [{"list": "bulk", "copies": 1, "printings": ["M19 196"]}]}, None, 1),
    ("Enduring Vitality", "G", "Enchantment Creature", "exact_match",
     {"exact": [{"list": "Classeur", "copies": 1}]}, None, 1),
    ("Glimpse the Impossible", "U", "Instant", "exact_match", {"exact": [{"list": "Boîte secrète", "copies": 1}]},
     None, 1),
    ("Goblin Guide", "R", "Creature — Goblin", "in_deck_only", {"decks": [{"deck": "Lyra", "copies": 1}]}, None, 1),
    ("Swords to Plowshares", "W", "Instant", "none", None, None, 1),
    ("Lightning Greaves", "", "Artifact", "owned", None, "bulk", 1),
    ("Dack Fayden", "UR", "Legendary Planeswalker", "owned", None, "bulk", 1),
    ("Island", "", "Basic Land — Island", "proxy", None, None, 2),
]


def _card(conn, sid, name, colors, type_line, set_code, number, printed=None, lang="en"):
    conn.execute(
        "INSERT OR IGNORE INTO cards (scryfall_id, oracle_id, name, printed_name, lang, colors, type_line, set_code, "
        "collector_number, image_url, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sid, "o-" + name, name, printed or name, lang, colors, type_line, set_code, number,
         f"https://cards.scryfall.io/normal/{sid}.jpg", utcnow()))


def _source(conn, sid, kind, name):
    conn.execute("INSERT INTO sources (id, url, kind, user_code, item_code, name, status, created_at) "
                 "VALUES (?, ?, ?, 'u', ?, ?, 'ok', ?)", (sid, f"https://mythic.tools/{kind}/{sid}", kind, str(sid),
                                                          name, utcnow()))


def _list(conn, source_id, cards):
    for name, colors, type_line, set_code, number, qty, printed in cards:
        sid = f"s-{set_code}-{number}"
        _card(conn, sid, name, colors, type_line, set_code, number, printed, "fr" if printed else "en")
        conn.execute("INSERT INTO entries (source_id, board, scryfall_id, quantity, lang, copies_here) "
                     "VALUES (?, 'binder', ?, ?, ?, ?)", (source_id, sid, qty, "fr" if printed else "en", qty))


@pytest.fixture
def seeded(db):
    with db.tx() as conn:
        _source(conn, 1, "list", "bulk")
        _source(conn, 2, "list", "Classeur")
        _source(conn, 3, "deck", "Aerid")
        _list(conn, 1, BULK)
        _list(conn, 2, CLASSEUR)
        for i, (name, colors, type_line, status, matches, linked_from, qty) in enumerate(DECK):
            sid = f"d-{i}"
            _card(conn, sid, name, colors, type_line, "tst", str(i))
            if name == "Enduring Vitality":  # the same printing as the binder copy
                sid = "s-dsk-222"
            linked = qty if status in ("owned",) else 0
            conn.execute(
                "INSERT INTO entries (source_id, board, scryfall_id, quantity, lang, collection_status, "
                "collection_matches, linked_from, linked_qty, copies_here) VALUES (3, 'main', ?, ?, 'en', ?, ?, ?, ?, ?)",
                (sid, qty, status, json.dumps(matches) if matches else None, linked_from, linked, linked))
    return db


def _types(conn):
    return {t["name"]: t["id"] for t in storage.list_types(conn)}


def _boxes(conn):
    """Bulk over two boxes (white/red rows, then green/colourless/lands), the binder sorted by colour then name."""
    t = _types(conn)
    box1 = storage.save_container(conn, {"name": "Boîte 1", "type_id": t["Boîte triée"], "source_id": 1,
                                         "place": "Étagère", "capacity": 500,
                                         "rows": [{"category": "W"}, {"category": "R"},
                                                  {"category": "R", "from_letter": "P", "label": "Rouge P → Z"}]})
    box2 = storage.save_container(conn, {"name": "Boîte 2", "type_id": t["Boîte triée"], "source_id": 1,
                                         "rows": [{"category": "G"}, {"category": "C"}, {"category": "L"}]})
    binder = storage.save_container(conn, {"name": "Classeur", "type_id": t["Classeur trié"], "source_id": 2})
    return box1, box2, binder


def _copy(conn, name):
    row = conn.execute(f"SELECT {storage._COPY_COLUMNS}, e.copies_here AS qty {storage._COPY_JOINS} "
                       "WHERE c.name = ? AND s.kind = 'list'", (name,)).fetchone()
    return storage._copy(row)


def test_category():
    assert storage.category("R", "Instant") == "R"
    assert storage.category("UR", "Instant") == "M"
    assert storage.category("", "Artifact") == "C"
    assert storage.category("C", "Legendary Artifact") == "C"
    assert storage.category("G", "Land Creature — Forest Dryad") == "L"
    assert storage.category("", "Creature // Land", json.dumps([{"colors": ["G"]}, {"colors": []}])) == "G"
    assert storage.category(None, "Creature — Eldrazi") == "C"  # devoid: colourless by default


def test_seeded_types_and_scan_choice(db):
    with db.tx() as conn:
        types = {t["name"]: t for t in storage.list_types(conn)}
        assert set(types) == {"Boîte triée", "Classeur trié", "Classeur libre", "Vrac", "Deck box"}
        assert types["Classeur libre"]["scan"] == "page" and types["Classeur libre"]["suggested_scan"] == "page"
        # The scan is the user's choice, not the suggested one.
        custom = storage.save_type(conn, {"name": "Boîte A-Z", "forme": "boite", "ordre": "nom", "scan": "rafale"})
        assert custom["scan"] == "rafale" and custom["suggested_scan"] == "piles"
        with pytest.raises(storage.StorageError):
            storage.save_type(conn, {"name": "X", "forme": "boite", "ordre": "nom", "scan": "page"})
        with pytest.raises(storage.StorageError):
            storage.delete_type(conn, types["Vrac"]["id"])
        storage.delete_type(conn, custom["id"])
    with db.tx() as conn:  # seeding happens once: an emptied list is not refilled
        db.init()
        assert len(storage.list_types(conn)) == 5


def test_container_validation(seeded):
    with seeded.tx() as conn:
        t = _types(conn)
        bad = [
            {"name": "", "type_id": t["Boîte triée"]},
            {"name": "Deck", "type_id": t["Deck box"]},
            {"name": "B", "type_id": t["Boîte triée"], "source_id": 3},
            {"name": "B", "type_id": t["Boîte triée"], "rows": [{"category": "R"}, {"category": "R"}]},
            {"name": "B", "type_id": t["Boîte triée"], "rows": [{"category": "Z"}]},
            {"name": "B", "type_id": t["Boîte triée"], "capacity": "lots"},
        ]
        for data in bad:
            with pytest.raises(storage.StorageError):
                storage.save_container(conn, data)


def test_place_between_neighbours(seeded):
    with seeded.tx() as conn:
        box1, box2, binder = _boxes(conn)
        lay = storage.Layout(conn)
        burn = lay.locate(_copy(conn, "Burn the Accursed"))
        assert burn["container"] == "Boîte 1" and burn["row"] == "Rouge" and burn["precision"] == "voisines"
        assert burn["after"] == {"name": "Abrade", "printed": None}
        assert burn["before"] == {"name": "Éclat de lave", "printed": None}  # accents ignored when sorting
        # Pyroclasm starts the second red row (from P): first in it, before Vengeful Possession.
        pyro = lay.locate(_copy(conn, "Pyroclasm"))
        assert pyro["row"] == "Rouge P → Z" and pyro["after"] is None
        assert pyro["before"]["name"] == "Vengeful Possession" and pyro["position"] == 0
        # The French copy is shown by its printed name.
        kill = lay.locate(_copy(conn, "Kill Shot"))
        assert kill["after"] == {"name": "Cult Healer", "printed": "Guérisseuse du culte"}
        assert lay.locate(_copy(conn, "Rustvine Cultivator"))["after"]["name"] == "Puppet Crafting"
        # A sorted binder gives page and slot.
        vitality = lay.locate(_copy(conn, "Enduring Vitality"))
        assert (vitality["precision"], vitality["page"], vitality["slot"]) == ("case", 1, 2)
        # Multicolour has no row in these boxes.
        fire = lay.locate(_copy(conn, "Fire // Ice"))
        assert fire["precision"] == "aucune" and "Multicolore" in fire["message"]


def test_unsorted_container_gives_container_only(seeded):
    with seeded.tx() as conn:
        storage.save_container(conn, {"name": "Tiroir", "type_id": _types(conn)["Vrac"], "source_id": 1})
        loc = storage.Layout(conn).locate(_copy(conn, "Abrade"))
        assert loc["container"] == "Tiroir" and loc["precision"] == "contenant" and "after" not in loc


def test_plan(seeded):
    with seeded.tx() as conn:
        _boxes(conn)
        plan = storage.plan(conn)
    c1, c2, c3 = plan["containers"]
    assert [r["title"] for r in c1["rows"]] == ["Blanc", "Rouge", "Rouge P → Z"]
    assert [r["count"] for r in c1["rows"]] == [2, 3, 3]
    assert c1["count"] == 8 and c1["unplaced"] == 1  # Fire // Ice: no multicolour row
    assert c2["count"] == 5 and c2["unplaced"] == 0 and c3["count"] == 3
    assert c1["type"]["scan"] == "piles" and c1["source"] == {"id": 1, "name": "bulk"}
    assert {lst["name"]: (lst["copies"], lst["described"], lst["unplaced"]) for lst in plan["lists"]} == {
        "bulk": (14, True, 1), "Classeur": (3, True, 0)}
    assert plan["decks"][0]["name"] == "Aerid" and plan["decks"][0]["todo"]["take"] == 4


def test_build_route(seeded):
    with seeded.tx() as conn:
        _boxes(conn)
        _card(conn, "s-m19-196", "Rabid Bite", "G", "Sorcery", "m19", "196")
        conn.execute("INSERT INTO entries (source_id, board, scryfall_id, quantity, lang, copies_here) "
                     "VALUES (1, 'binder', 's-m19-196', 1, 'en', 1)")
        route = storage.build_route(conn, 3)
        assert storage.build_route(conn, 1) is None  # a list is not a deck
    stops = route["stops"]
    assert [(s["kind"], s.get("container"), s.get("row") or s.get("list")) for s in stops] == [
        ("row", "Boîte 1", "Rouge"), ("row", "Boîte 2", "Vert"), ("row", "Classeur", None),
        ("list", None, "Boîte secrète")]
    burst = stops[0]["items"][0]
    assert burst["name"] == "Burst Lightning" and burst["after"]["name"] == "Burn the Accursed"
    assert burst["before"]["name"] == "Éclat de lave"
    bite = stops[1]["items"][0]
    assert bite["other_printing"] is True and bite["printing"] == "M19 196"
    assert (bite["after"]["name"], bite["before"]["name"]) == ("Puppet Crafting", "Rustvine Cultivator")
    assert stops[2]["items"][0]["page"] == 1
    assert route["take"] == 4
    assert route["elsewhere"] == [{"name": "Goblin Guide", "name_fr": None, "qty": 1, "image_url": route["elsewhere"][0]["image_url"],
                                   "decks": ["Lyra"]}]
    assert [c["name"] for c in route["to_buy"]] == ["Swords to Plowshares"]


def test_put_away(seeded):
    with seeded.tx() as conn:
        _boxes(conn)
        result = storage.put_away(conn, 3)
    assert result["proxies"] == 2 and result["count"] == 2
    by_name = {i["name"]: (s.get("container"), s.get("row"), s["kind"]) for s in result["stops"] for i in s["items"]}
    assert by_name["Lightning Greaves"] == ("Boîte 2", "Incolore", "row")
    assert by_name["Dack Fayden"][2] == "no_row"  # multicolour: no row in these boxes


def test_where_is(seeded):
    with seeded.tx() as conn:
        _boxes(conn)
        found = storage.where_is(conn, "guerisseuse")  # French name, without accents
        assert [c["name"] for c in found] == ["Cult Healer"]
        place = found[0]["places"][0]
        assert place["kind"] == "container" and place["container"] == "Boîte 1" and place["row"] == "Blanc"
        assert place["printed"] == "Guérisseuse du culte"
        greaves = storage.where_is(conn, "greaves")[0]["places"]
        assert greaves == [{"qty": 1, "printing": "TST 6", "printed": None, "kind": "deck", "deck_id": 3,
                            "deck": "Aerid", "board": None}]
        assert storage.where_is(conn, "a") == []


# --- API ----------------------------------------------------------------------------------------------------


@pytest.fixture
def public(svc):
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as client:
        yield client


def _app_token(svc) -> str:
    admin = TestClient(build_admin_app(svc), base_url="https://admin.example.internal")
    admin.get("/access")
    page = admin.post("/tokens/app", data={"csrf": admin.cookies["cb_csrf"]})
    assert page.status_code == 200 and 'src="data:image/svg+xml' in page.text
    code = re.search(r"cardbrain://connect\?[^<\s]+", page.text).group(0).replace("&amp;", "&")
    params = parse_qs(urlparse(code).query)
    assert params["server"] == ["https://cards.example.com"]
    return params["token"][0]


def test_api_flow(public, svc, seeded):
    assert public.get("/app/v1/plan").status_code == 401
    token = _app_token(svc)
    auth = {"Authorization": f"Bearer {token}"}
    me = public.get("/app/v1/me", headers=auth).json()
    assert me["can_edit"] is True and me["api"] == 1

    types = {t["name"]: t["id"] for t in public.get("/app/v1/types", headers=auth).json()["types"]}
    resp = public.post("/app/v1/containers", headers=auth, json={
        "name": "Boîte 1", "type_id": types["Boîte triée"], "source_id": 1,
        "rows": [{"category": "W"}, {"category": "R"}]})
    assert resp.status_code == 200, resp.text
    box = resp.json()
    assert [r["count"] for r in box["rows"]] == [2, 6] and box["unplaced"] == 6
    bad = public.post("/app/v1/containers", headers=auth, json={"name": "X", "type_id": types["Deck box"]})
    assert bad.status_code == 400 and "deck box" in bad.json()["message"]
    assert public.post("/app/v1/containers", headers=auth, content=b"[1]").status_code == 400

    plan = public.get("/app/v1/plan", headers=auth).json()
    assert plan["containers"][0]["name"] == "Boîte 1"
    route = public.get("/app/v1/decks/3/route", headers=auth).json()
    assert route["stops"][0]["items"][0]["name"] == "Burst Lightning"
    assert public.get("/app/v1/decks/999/route", headers=auth).status_code == 404
    cards = public.get("/app/v1/cards", params={"q": "abra"}, headers=auth).json()
    assert cards["cards"][0]["places"][0]["row"] == "Rouge"

    renamed = public.put(f"/app/v1/containers/{box['id']}", headers=auth, json={
        "name": "Boîte rouge", "type_id": types["Boîte triée"], "source_id": 1, "rows": [{"category": "R"}]})
    assert renamed.json()["name"] == "Boîte rouge"
    assert public.delete(f"/app/v1/containers/{box['id']}", headers=auth).json() == {"deleted": True}
    assert public.get(f"/app/v1/containers/{box['id']}", headers=auth).status_code == 404


def test_api_read_only_token_cannot_describe(public, svc, seeded):
    with svc.db.tx() as conn:
        conn.execute("INSERT INTO api_tokens (name, token_hash, prefix, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("Claude Code", hash_token("cb_readonly_token"), "cb_reado", SCOPE_READ, utcnow()))
    auth = {"Authorization": "Bearer cb_readonly_token"}
    assert public.get("/app/v1/plan", headers=auth).status_code == 200
    assert public.get("/app/v1/me", headers=auth).json()["can_edit"] is False
    resp = public.post("/app/v1/types", headers=auth, json={"name": "X", "forme": "vrac"})
    assert resp.status_code == 403


def test_api_cors_preflight(public):
    resp = public.options("/app/v1/plan", headers={
        "Origin": "http://localhost:8081", "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization"})
    assert resp.status_code == 200 and resp.headers["access-control-allow-origin"] == "*"
