import json

import pytest

from cardbrain import drafts
from cardbrain.mythic.writer import MythicError, MythicWriter, decklist_text, parse_session
from cardbrain.mythic_ops import MythicOps

from . import fake_mythic

RECORDS = [{
    "fbase_key": "firebase:authUser:AIzaFAKE:[DEFAULT]",
    "value": {"uid": "u1", "stsTokenManager": {"refreshToken": "r", "accessToken": "a", "expirationTime": 1}},
}]
USER = json.dumps({"userData": {"id": 439724, "username": "lululufr", "code": "5V7gN6"}})
SESSION = json.dumps({"cardbrain": "mythic-session", "v": 2, "records": RECORDS, "user": USER})


@pytest.fixture
def writer(tmp_path):
    fake_mythic.STATE.clear()
    return MythicWriter(tmp_path / "profile", timeout_seconds=15, context_hook=fake_mythic.install)


def test_parse_session_validation():
    assert parse_session(SESSION)[0]["value"]["uid"] == "u1"
    with pytest.raises(MythicError, match="Données utilisateur"):
        parse_session(json.dumps({"records": RECORDS, "user": json.dumps({"userData": None})}))
    with pytest.raises(MythicError, match="invalide"):
        parse_session("pas du json")
    with pytest.raises(MythicError, match="Aucune session"):
        parse_session(json.dumps({"records": [{"fbase_key": "other", "value": {}}]}))


def test_decklist_text_sections():
    assert decklist_text([(1, "Sol Ring")], [(1, "Island")], None) == "1 Sol Ring\nSideboard\n1 Island"


async def test_old_export_format_is_refused(writer):
    with pytest.raises(MythicError, match="ancien code"):
        await writer.import_session(json.dumps({"cardbrain": "mythic-session", "records": RECORDS}))


async def test_session_import_status_create_add_delete(writer):
    assert (await writer.status())["connected"] is False
    status = await writer.import_session(SESSION)
    assert status == {"connected": True, "username": "lululufr", "user_code": "5V7gN6"}
    assert writer.configured

    created = await writer.create_deck(name="Test CardBrain", commander="Jace, Multiverse Architect",
                                       privacy="unlisted", cards_text="1 Sol Ring\n1 Unknown Card")
    assert created["url"] == "https://mythic.tools/user/5V7gN6/deck/newdeck" and created["deck_id"] in (2103999, None)
    assert created["added"] == 1 and created["failed_cards"] == ["Unknown Card"]
    calls = fake_mythic.STATE["calls"]
    deck_call = next(c for c in calls if c[1] == "/deck")
    assert deck_call[2]["commander"] == "Jace, Multiverse Architect" and deck_call[2]["privacy"] == {"type": "unlisted"}
    assert deck_call[2]["formatid"] == 6

    added = await writer.add_cards(created["url"], "2 Island")
    assert added["added"] == 1
    deleted = await writer.delete_deck(created["url"])
    assert deleted["deleted"] and any(c[0] == "DELETE" for c in fake_mythic.STATE["calls"])


async def test_not_logged_in_is_reported(writer):
    writer.profile_dir.mkdir(parents=True)
    (writer.profile_dir / "x").write_text("x")
    with pytest.raises(MythicError, match="expirée"):
        await writer.create_deck(name="X", commander=None, cards_text="")


async def test_bad_deck_url_is_rejected(writer):
    with pytest.raises(MythicError, match="invalide"):
        await writer.add_cards("https://evil.example/deck/1", "1 Sol Ring")


class FakeWriter:
    def __init__(self):
        self.created, self.added, self.deleted = [], [], []
        self.configured = True

    async def create_deck(self, **kw):
        self.created.append(kw)
        return {"url": "https://mythic.tools/user/5V7gN6/deck/abc123", "deck_id": 1, "name": kw["name"],
                "privacy": kw["privacy"], "added": 3, "failed_cards": []}

    async def add_cards(self, url, text):
        self.added.append((url, text))
        return {"url": url, "added": text.count("\n") + 1, "failed_cards": []}

    async def delete_deck(self, url):
        self.deleted.append(url)
        return {"deleted": True, "url": url}

    async def status(self):
        return {"connected": True, "username": "lululufr"}


async def test_ops_push_draft_logs_links_and_syncs(db, svc):
    fake = FakeWriter()
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck", commander="Jace, Test",
                        decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n2 Island\nSideboard\n1 Goblin Guide")
        bad = drafts.save(conn, name="Mauvais", decklist="1 Sol Ring\n1 Carte Inexistante")
    preview = await ops.preview_draft(d["id"])
    assert preview["ready"] and preview["commander"] == "Jace, Test" and preview["counts"]["main"] == 3
    assert not (await ops.preview_draft(bad["id"]))["ready"]
    with pytest.raises(MythicError, match="Impossible"):
        await ops.push_draft(bad["id"])

    result = await ops.push_draft(d["id"])
    assert fake.created[0]["commander"] == "Jace, Test"
    assert fake.created[0]["cards_text"] == "1 Sol Ring\n2 Island\nSideboard\n1 Goblin Guide"
    assert result["synced_in_cardbrain"]
    with db.tx() as conn:
        assert drafts.get(conn, d["id"])["mythic_url"] == result["url"]
        assert conn.execute("SELECT COUNT(*) FROM sources WHERE url = ?", (result["url"],)).fetchone()[0] == 1
    assert ops.journal()[0]["action"] == "create_deck"

    # Only decks CardBrain created can be deleted.
    with pytest.raises(MythicError, match="que les decks"):
        await ops.delete_deck("https://mythic.tools/user/5V7gN6/deck/someoneelse")
    await ops.delete_deck(result["url"])
    assert fake.deleted == [result["url"]]


async def test_ops_add_cards_to_synced_deck(db, svc):
    from cardbrain import store
    from cardbrain.mythic.links import parse_link

    from .conftest import DECK_URL

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await svc.sync.run(trigger="test")
    fake = FakeWriter()
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)
    preview = await ops.preview_add("Jace", "1 Goblin Guide\nMaybeboard\n1 Sol Ring")
    assert preview["ready"] and preview["deck_url"] == DECK_URL
    assert preview["cards"] == {"main": ["1 Goblin Guide"], "maybeboard": ["1 Sol Ring"]}
    await ops.add_cards("Jace", "1 Goblin Guide\nMaybeboard\n1 Sol Ring")
    assert fake.added == [(DECK_URL, "1 Goblin Guide\nMaybeboard\n1 Sol Ring")]


async def test_mcp_tools_preview_first_and_require_write_scope(svc, db):
    from starlette.testclient import TestClient

    from cardbrain.db import utcnow
    from cardbrain.mcp_server import build_public_app
    from cardbrain.security import STATIC_TOKEN_PREFIX, hash_token, new_token

    fake = FakeWriter()
    svc.mythic.writer = fake
    tokens = {}
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck", commander="Jace, Test", decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring")
        for scopes in ("cardbrain:read", "cardbrain:read cardbrain:write"):
            t = new_token(STATIC_TOKEN_PREFIX)
            conn.execute("INSERT INTO api_tokens (name, token_hash, prefix, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                         (scopes, hash_token(t), t[:8], scopes, utcnow()))
            tokens[scopes] = t
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as client:
        def call(token, name, args):
            h = {**headers, "Authorization": f"Bearer {token}"}
            client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            res = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                       "params": {"name": name, "arguments": args}}).json()["result"]
            return res.get("structuredContent") or json.loads(res["content"][0]["text"])

        read = tokens["cardbrain:read"]
        preview = call(read, "mythic_create_deck", {"draft_id": d["id"]})
        assert preview["preview"]["ready"] and fake.created == []
        denied = call(read, "mythic_create_deck", {"draft_id": d["id"], "confirm": True})
        assert "permission de lecture" in denied["error"] and fake.created == []
        done = call(tokens["cardbrain:read cardbrain:write"], "mythic_create_deck", {"draft_id": d["id"], "confirm": True})
        assert done["done"]["url"].endswith("/abc123") and len(fake.created) == 1
        status = call(read, "mythic_status", {})
        assert status["connected"] and status["can_write"] is False and status["recent_changes"]
