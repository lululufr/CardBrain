"""Deck versions: v5 made through CardBrain (the version in the deck's Mythic name), v5.1 changed by hand in Mythic."""

import json

from cardbrain import store, versions
from cardbrain.mythic.links import parse_link

from .conftest import DECK_URL, GOBLIN, card


def test_version_in_the_deck_name():
    assert versions.split_name("Lyra v2") == ("Lyra", 2)
    assert versions.split_name("Eirdu  V12.3") == ("Eirdu", 12)
    assert versions.split_name("Eirdu") == ("Eirdu", None)
    assert versions.split_name("v2") == ("v2", None)  # a name that is only a version is a name
    assert versions.versioned_name("Eirdu", 2) == "Eirdu v2"
    assert versions.versioned_name("Lyra v2", 3) == "Lyra v3"
    assert versions.versioned_name("Lyra v2", 1) == "Lyra"
    long = versions.versioned_name("x" * 120, 12)
    assert len(long) == 100 and long.endswith(" v12")
    assert versions.label(5) == "v5" and versions.label(5, 1) == "v5.1"


def _add_goblin(fetcher):
    fetcher.payloads[DECK_URL]["lists"]["main"]["grouped_cards"].append(
        {"type": "Creature", "cards": [card("Goblin Guide", **GOBLIN)]})


async def test_versions_follow_mythic_and_the_changes_made_through_cardbrain(db, svc, fetcher):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await svc.sync.run(trigger="test")
    with db.tx() as conn:  # the first list CardBrain sees is the deck's first version
        history = versions.history(conn, DECK_URL)
        assert history["current"] == "v1" and history["versions"][0]["origin"] == "start"
        assert "added" not in history["versions"][0]

    # changed by hand in Mythic: a sub-version, the name is not touched
    _add_goblin(fetcher)
    await svc.sync.run(trigger="test")
    await svc.sync.run(trigger="test")  # nothing new: no version
    with db.tx() as conn:
        history = versions.history(conn, DECK_URL)
        assert [v["version"] for v in history["versions"]] == ["v1.1", "v1"]
        assert history["versions"][0]["origin"] == "mythic"
        assert history["versions"][0]["added"] == [{"board": "main", "name": "Goblin Guide", "quantity": 1}]
        assert history["versions"][0]["removed"] == []
        up = versions.upcoming(conn, DECK_URL, "Jace")
        assert (up["now"], up["next"], up["new_name"]) == ("v1.1", "v2", "Jace v2")

        # a change made through CardBrain: recorded by the sync that sees it, with the user's request
        versions.expect(conn, DECK_URL, major=2, name="Jace v2", request="enlève le Sol Ring",
                        summary="Sol Ring → maybeboard")
        assert versions.history(conn, DECK_URL)["pending"]["version"] == "v2"
    payload = fetcher.payloads[DECK_URL]
    payload["deck"]["name"] = "Jace v2"
    main = payload["lists"]["main"]["grouped_cards"]
    sol = next(g for g in main if g["type"] == "Artifact")
    main.remove(sol)
    payload["lists"]["maybeboard"]["grouped_cards"].append(sol)
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        history = versions.history(conn, DECK_URL)
        v2 = history["versions"][0]
        assert (v2["version"], v2["origin"], v2["name"]) == ("v2", "cardbrain", "Jace v2")
        assert (v2["request"], v2["summary"]) == ("enlève le Sol Ring", "Sol Ring → maybeboard")
        assert v2["added"] == [{"board": "maybeboard", "name": "Sol Ring", "quantity": 1}]
        assert v2["removed"] == [{"board": "main", "name": "Sol Ring", "quantity": 1}]
        assert "pending" not in history and history["total"] == 3
        # an old version with its whole list, to go back to it
        old = versions.get(conn, DECK_URL, "v1.1")
        assert "1 Goblin Guide" in old["decklist"] and "Maybeboard\n1 Expressive Iteration" in old["decklist"]
        assert versions.get(conn, DECK_URL, "5") is None and versions.get(conn, DECK_URL, "bad") is None
        # a version written by hand in the name goes on from there
        assert versions.upcoming(conn, DECK_URL, "Jace v9")["new_name"] == "Jace v10"

        # a change no sync saw within a day did not reach Mythic: its note is dropped
        versions.expect(conn, DECK_URL, major=3)
        conn.execute("UPDATE deck_version_notes SET at = '2026-01-01T00:00:00+00:00'")
        assert "pending" not in versions.history(conn, DECK_URL)

        versions.forget(conn, DECK_URL)
        assert versions.history(conn, DECK_URL)["total"] == 0


async def test_a_deck_named_with_a_version_starts_there(db, svc, fetcher):
    fetcher.payloads[DECK_URL]["deck"]["name"] = "Jace v4"
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        assert versions.history(conn, DECK_URL)["current"] == "v4"
        assert versions.upcoming(conn, DECK_URL, "Jace v4")["new_name"] == "Jace v5"
        # a new deck: the version in its name, else v1, and its name is kept
        assert versions.first("Eirdu")["next"] == "v1" and versions.first("Lyra v2")["next"] == "v2"


async def test_deck_history_tool_and_page(svc, db, fetcher):
    from starlette.testclient import TestClient

    from cardbrain.db import utcnow
    from cardbrain.mcp_server import build_public_app
    from cardbrain.security import STATIC_TOKEN_PREFIX, hash_token, new_token

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await svc.sync.run(trigger="test")
    _add_goblin(fetcher)
    await svc.sync.run(trigger="test")
    token = new_token(STATIC_TOKEN_PREFIX)
    with db.tx() as conn:
        conn.execute("INSERT INTO api_tokens (name, token_hash, prefix, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("r", hash_token(token), token[:8], "cardbrain:read", utcnow()))
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "Authorization": f"Bearer {token}"}
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as client:
        def call(name, args):
            client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            res = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                             "params": {"name": name, "arguments": args}}).json()["result"]
            return res.get("structuredContent") or json.loads(res["content"][0]["text"])

        history = call("deck_history", {"deck": "Jace"})
        assert history["deck"] == "Jace" and history["current"] == "v1.1"
        assert [v["version"] for v in history["versions"]] == ["v1.1", "v1"]
        assert history["versions"][0]["origin_label"] == "modifié à la main dans Mythic"
        assert call("deck_history", {"deck": DECK_URL, "version": "v1"})["decklist"].startswith("Commander\n1 Jace")
        assert call("deck_history", {"deck": "Jace", "version": "v7"})["found"] is False
        assert call("deck_history", {"deck": "Inconnu"})["found"] is False


async def test_deck_page_shows_the_versions(svc, db, fetcher):
    from starlette.testclient import TestClient

    from cardbrain.admin import build_admin_app

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        versions.expect(conn, DECK_URL, major=2, request="ajoute un gobelin rapide", summary="+ Goblin Guide")
    _add_goblin(fetcher)
    await svc.sync.run(trigger="test")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        page = client.get("/sources/1").text
    assert 'href="#history"' in page and "<h2" in page and ">Versions</h2>" in page
    assert "<strong>v2</strong>" in page and "« ajoute un gobelin rapide »" in page and "par Claude" in page
    assert "+1 Goblin Guide" in page and "<strong>v1</strong>" in page and "première version connue" in page
