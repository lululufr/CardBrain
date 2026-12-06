"""A card a deck or draft misses becomes free in a box/binder: the sync notifies it. Also trigger_sync on one deck."""

from __future__ import annotations

import json

from cardbrain import alerts, drafts, store
from cardbrain.mythic.links import parse_link

from .conftest import DECK_URL, LIST_URL, card, deck_payload, list_payload

STP = dict(sid="s-stp", oid="o-stp", type_line="Instant", mana="{W}", cmc=1, ci=["W"], text="Exile target creature.")
GEDDON = dict(sid="s-geddon", oid="o-geddon", type_line="Sorcery", mana="{3}{W}", cmc=4, ci=["W"],
              text="Destroy all lands.")
OTHER_LIST = "https://mythic.tools/user/5V7gN6/collection/list/7xKpQa"


def _deck_missing_stp() -> dict:
    """The Jace deck plans Swords to Plowshares without taking it from the collection (to buy)."""
    payload = deck_payload()
    payload["lists"]["main"]["grouped_cards"].append({"type": "Instant", "cards": [card("Swords to Plowshares", **STP)]})
    return payload


def _binder(*extra: dict) -> dict:
    payload = list_payload()
    payload["list"]["cards"].extend(extra)
    return payload


async def _setup(db, sync, fetcher):
    fetcher.payloads[DECK_URL] = _deck_missing_stp()
    with db.tx() as conn:
        deck_id, _ = store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    pushed: list[list[dict]] = []

    async def record(notes):
        pushed.append(notes)

    sync.on_notify = record
    await sync.run(trigger="test")
    return deck_id, pushed


def _deck_notes(db) -> list[dict]:
    with db.tx() as conn:
        return [n for n in alerts.notifications(conn) if n["kind"] == "deck"]


async def test_card_free_in_a_binder_is_notified_to_the_deck_missing_it(db, sync, fetcher):
    deck_id, pushed = await _setup(db, sync, fetcher)
    assert _deck_notes(db) == [] and pushed == []  # first sync: nothing is news

    fetcher.payloads[LIST_URL] = _binder(card("Swords to Plowshares", **STP))  # bought, put in the binder
    await sync.run(trigger="test")
    notes = _deck_notes(db)
    assert len(notes) == 1
    note = notes[0]
    assert note["title"].endswith("est libre pour Jace") and note["url"] == f"/sources/{deck_id}"
    assert "Classeur" in note["body"] and "Prendre les cartes dans mes classeurs" in note["body"]
    assert [n["id"] for n in pushed[0]] == [note["id"]]

    await sync.run(trigger="test")  # still free, not news any more
    assert len(_deck_notes(db)) == 1 and len(pushed) == 1


async def test_draft_listing_the_card_is_notified_not_the_maybeboard(db, sync, fetcher):
    await _setup(db, sync, fetcher)
    with db.tx() as conn:
        d = drafts.save(conn, name="Mono blanc", commander=None,
                        decklist="Deck\n1 Armageddon\nMaybeboard\n1 Swords to Plowshares")
        linked = drafts.save(conn, name="Déjà dans Mythic", commander=None, decklist="1 Armageddon")
        conn.execute("UPDATE drafts SET mythic_url = ? WHERE id = ?", (DECK_URL, linked["id"]))

    fetcher.payloads[LIST_URL] = _binder(card("Armageddon", **GEDDON), card("Swords to Plowshares", **STP))
    await sync.run(trigger="test")
    notes = {n["url"]: n["title"] for n in _deck_notes(db)}
    # Swords is only a maybe for the draft (the Jace deck does miss it), and the draft created in Mythic is a synced
    # deck now: only that deck's own slots count for it.
    assert notes.pop(f"/drafts/{d['id']}") == "Armageddon est libre pour Mono blanc"
    assert list(notes.values()) == ["Swords to Plowshares est libre pour Jace"]


async def test_new_binder_and_basic_lands_are_not_news(db, sync, fetcher):
    await _setup(db, sync, fetcher)
    other = _binder(card("Swords to Plowshares", **STP))
    other["list"].update(id=8000001, name="Nouvelle boîte")
    fetcher.payloads[OTHER_LIST] = other
    with db.tx() as conn:
        store.add_source(conn, parse_link(OTHER_LIST))
    await sync.run(trigger="test")  # a binder added (or discovered) brings its whole content at once
    assert _deck_notes(db) == []


async def test_several_cards_make_one_notification_per_deck(db, sync, fetcher):
    payload = _deck_missing_stp()
    payload["lists"]["main"]["grouped_cards"].append({"type": "Sorcery", "cards": [card("Armageddon", **GEDDON)]})
    deck_id, _ = await _setup(db, sync, fetcher)
    fetcher.payloads[DECK_URL] = payload
    await sync.run(trigger="test")
    assert _deck_notes(db) == []

    fetcher.payloads[LIST_URL] = _binder(card("Swords to Plowshares", **STP), card("Armageddon", **GEDDON))
    await sync.run(trigger="test")
    notes = _deck_notes(db)
    assert [n["title"] for n in notes] == ["Jace : 2 cartes manquantes sont libres"]
    assert "Armageddon (Classeur), Swords to Plowshares (Classeur)" in notes[0]["body"]


async def test_trigger_sync_one_deck(svc, db, sync):
    from starlette.testclient import TestClient

    from cardbrain.db import utcnow
    from cardbrain.mcp_server import build_public_app
    from cardbrain.security import STATIC_TOKEN_PREFIX, hash_token, new_token

    with db.tx() as conn:
        deck_id, _ = store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
        token = new_token(STATIC_TOKEN_PREFIX)
        conn.execute("INSERT INTO api_tokens (name, token_hash, prefix, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                     ("t", hash_token(token), token[:8], "cardbrain:read", utcnow()))
    await sync.run(trigger="test")
    started: list[tuple] = []
    sync.start_background = lambda source_ids=None, trigger="manual": started.append((source_ids, trigger)) or True

    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "Authorization": f"Bearer {token}"}
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as client:
        def call(args):
            res = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                             "params": {"name": "trigger_sync", "arguments": args}})
            result = res.json()["result"]
            return result.get("structuredContent") or json.loads(result["content"][0]["text"])

        one = call({"deck": "jace"})
        assert one["started"] and one["source_id"] == deck_id and "« Jace »" in one["message"]
        unknown = call({"deck": "Inconnu"})
        assert not unknown["started"] and "list_sources" in unknown["message"]
        assert call({})["started"]
    assert started == [([deck_id], "mcp"), (None, "mcp")]
