import json

import pytest

from cardbrain import drafts, versions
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

    # every new deck takes its cards from the collection: deck ⋮ → Collection Status → free copies of the binders,
    # sideboard included, nothing added to the collection for the cards not owned; never "Update to Match Collection"
    # (on the real site it only changes printings)
    assert created["collection"] == {"linked_to_collection": True, "cards_taken": 4}
    links = [c for c in calls if c[0] == "PUT" and "/collection?" in c[1]]
    assert [c[1].split("?")[0] for c in links] == ["/user/lists/42/collection", "/user/lists/43/collection"]
    assert [(x["old"]["list_card_id"], x["new"]["list_card_id"]) for x in links[0][2]["cards"]] == [
        (1010, 5101), (1020, 5201), (1021, 5202)]
    assert not any("/collection/update" in c[1] or "/cards/edit" in c[1] for c in calls)

    added = await writer.add_cards(created["url"], "2 Island")
    assert added["added"] == 1 and added["collection"]["linked_to_collection"]
    with pytest.raises(MythicError, match="pas « Autre deck » : suppression annulée"):
        await writer.delete_deck(created["url"], expected_name="Autre deck")
    assert not any(c[0] == "DELETE" for c in fake_mythic.STATE["calls"])
    deleted = await writer.delete_deck(created["url"], expected_name="test cardbrain")
    assert deleted["deleted"] and deleted["cards_back_in_collection"]
    assert any(c[0] == "DELETE" and c[1].endswith("?keep_cards=true") for c in fake_mythic.STATE["calls"])

    found = await writer.discover()
    assert [d["name"] for d in found["decks"]] == ["Jace", "Nouveau"]
    assert found["decks"][0]["url"] == "https://mythic.tools/user/5V7gN6/deck/3yHBEL"
    assert [(x["name"], x["kind"]) for x in found["lists"]] == [("Boîte", "box"), ("Classeur", "binder")]
    assert found["lists"][1]["url"] == "https://mythic.tools/user/5V7gN6/collection/list/4HgrEA"


async def test_crash_after_creation_keeps_the_deck_url(writer):
    """Both real failures (2026-11-29) created the deck, imported it, then crashed: the URL was lost and the
    MCP layer only said 'Error executing tool', so the retry made a duplicate."""
    await writer.import_session(SESSION)

    async def crash(page):
        raise RuntimeError("Target page, context or browser has been closed")

    writer._link_collection = crash
    created = await writer.create_deck(name="Test CardBrain", commander="Jace, Multiverse Architect",
                                       cards_text="1 Sol Ring")
    assert created["url"] == "https://mythic.tools/user/5V7gN6/deck/newdeck" and created["added"] == 1
    assert created["collection"] == {"linked_to_collection": False,
                                     "error": "RuntimeError : Target page, context or browser has been closed"}

    async def import_crash(page, text):
        raise ValueError("")

    writer._import = import_crash
    created = await writer.create_deck(name="Test CardBrain", commander="Jace, Multiverse Architect",
                                       cards_text="1 Sol Ring")
    assert created["url"].endswith("/deck/newdeck") and created["error_after_create"] == "ValueError : ValueError"


async def test_take_cards_from_another_deck(writer):
    await writer.import_session(SESSION)
    result = await writer.take_from_decks("https://mythic.tools/user/5V7gN6/deck/newdeck", [
        {"name": "Sol Ring", "from_deck": "Jace", "quantity": 1},  # owned: no "In deck only" status
        {"name": "Goblin Guide", "names": ["Goblin Guide", "Guide gobelin"], "from_deck": "Jace", "quantity": 1},
    ])
    assert result["taken"] == [{"name": "Goblin Guide", "from_deck": "Jace"}]
    assert [f["name"] for f in result["failed"]] == ["Sol Ring"] and "In deck only" in result["failed"][0]["error"]
    put = [c for c in fake_mythic.STATE["calls"] if c[0] == "PUT" and c[1].startswith("/user/lists/42/collection?")]
    assert len(put) == 1
    # the other deck keeps the card, unowned (not Mythic's remembered default, a proxy)
    assert put[0][2]["cards"][0]["source_mode"] == "unlink" and put[0][2]["cards"][0]["new"]["list_card_id"] == 9001
    assert put[0][2]["cards"][0]["old"]["list_card_id"] == 1010  # this deck's Goblin Guide


async def test_take_from_another_deck_never_touches_another_card(writer):
    """The deck page shows image stacks without card names (2026-12-13): the card's tile is found by its image and
    "hovered" by events. If Mythic's preview shows another card, its status is not opened; if Save names another
    card of this deck, the request is blocked. Nothing is taken."""
    await writer.import_session(SESSION)
    move = {"name": "Goblin Guide", "from_deck": "Jace", "quantity": 1}
    fake_mythic.STATE["mis_hover"] = True
    result = await writer.take_from_decks("https://mythic.tools/user/5V7gN6/deck/newdeck", [move])
    assert result["taken"] == [] and "montre une autre carte" in result["failed"][0]["error"]
    fake_mythic.STATE.update(mis_hover=False, mis_save=True)
    result = await writer.take_from_decks("https://mythic.tools/user/5V7gN6/deck/newdeck", [move])
    assert result["taken"] == [] and "prise bloquée, rien n'a été pris" in result["failed"][0]["error"]
    assert not any(c[0] == "PUT" and "/collection?" in c[1] for c in fake_mythic.STATE["calls"])


async def test_update_deck_in_place_keeps_cards_in_the_collection(writer):
    """2026-12-13: an update deleted the deck, recreated it, then a strict locator ("Import Completed" shown twice)
    crashed before the collection link: the deck had lost the link of every card. Now the deck is changed in place:
    each removed copy linked to the collection goes back to its binder, the other cards are not touched."""
    await writer.import_session(SESSION)
    result = await writer.update_deck("https://mythic.tools/user/5V7gN6/deck/newdeck", [
        {"name": "Sol Ring", "board": "main", "quantity": 1},  # linked: Mythic's dialog, "Restore…" kept checked
        {"name": "Island", "board": "main", "quantity": 2},  # a stack of 3: the dialog's quantity
        {"name": "Goblin Guide", "names": ["Goblin Guide", "Guide gobelin"], "board": "main", "quantity": 1},
        {"name": "Sol Ring", "board": "sideboard", "quantity": 1},  # in the folded Sideboard section
        {"name": "Black Lotus", "board": "main", "quantity": 1},  # not in the deck
    ], "1 Lightning Bolt")
    assert [(r["name"], r["board"], r["quantity"], r["back_in_collection"]) for r in result["removed"]] == [
        ("Sol Ring", "main", 1, 1), ("Island", "main", 2, 0), ("Goblin Guide", "main", 1, 0),
        ("Sol Ring", "sideboard", 1, 0)]
    assert [f["name"] for f in result["failed_removals"]] == ["Black Lotus"]
    assert "introuvable" in result["failed_removals"][0]["error"]
    assert result["added"] == 1 and result["collection"]["linked_to_collection"]
    calls = [c for c in fake_mythic.STATE["calls"] if c[0] in ("POST", "PUT") and "/user/lists/42/" in c[1]]
    removes = [c for c in calls if "/cards/remove" in c[1]]
    assert [("keep_cards=true" in c[1], [x["list_card_id"] for x in c[2]["cards"]]) for c in removes] == [
        (True, [1000]), (False, [1020, 1021]), (False, [1010]), (False, [1030])]
    # removals first (a Commander deck refuses an import past 100 cards), then the import, then the link
    steps = ["remove" if "/cards/remove" in c[1] else "import" if "/cards" in c[1] else "link" for c in calls]
    assert steps == ["remove"] * 4 + ["import", "link"]
    assert not any(c[0] == "DELETE" for c in fake_mythic.STATE["calls"])  # the deck itself is never deleted
    assert not any("/test/view-details" in c[1] for c in fake_mythic.STATE["calls"])  # no stray click on a tile


async def test_update_deck_never_removes_another_card(writer):
    """2026-12-13, live: the deck page shows image stacks where only the last tile (and the one brought to the front)
    has a ⋮, and removing Thriving Heath removed Phyrexian Tower, the last tile of its stack. Goblin Guide sits inside
    the stack here: its own tile is brought to the front first. And if Mythic's menu still acted on another card, the
    removal request is checked against the card's own list_card_ids (from the page's read of the deck) and blocked;
    a dialog naming another card is cancelled. Nothing else leaves the deck."""
    await writer.import_session(SESSION)
    result = await writer.update_deck("https://mythic.tools/user/5V7gN6/deck/newdeck", [
        {"name": "Goblin Guide", "board": "main", "quantity": 1}], "", link_collection=False)
    assert result["removed"] == [{"name": "Goblin Guide", "board": "main", "quantity": 1, "back_in_collection": 0}]
    assert [c[2]["cards"] for c in fake_mythic.STATE["calls"] if "/cards/remove" in c[1]] == [[{"list_card_id": 1010}]]

    fake_mythic.STATE["mis_target"] = True
    fake_mythic.STATE["calls"].clear()
    result = await writer.update_deck("https://mythic.tools/user/5V7gN6/deck/newdeck", [
        {"name": "Sol Ring", "board": "main", "quantity": 1},  # the menu removes Goblin Guide at once instead
        {"name": "Goblin Guide", "board": "main", "quantity": 1},  # the menu opens the dialog of Island instead
    ], "", link_collection=False)
    assert result["removed"] == []
    errors = {f["name"]: f["error"] for f in result["failed_removals"]}
    assert "retrait bloqué, rien n'a été retiré" in errors["Sol Ring"]
    assert "visait une autre carte" in errors["Goblin Guide"]
    assert not any("/cards/remove" in c[1] for c in fake_mythic.STATE["calls"])


async def test_unexpected_browser_error_is_readable(tmp_path):
    async def hook(ctx):
        raise KeyError("x")

    writer = MythicWriter(tmp_path / "profile", timeout_seconds=15, context_hook=hook)
    with pytest.raises(MythicError, match="Erreur inattendue en pilotant Mythic Tools \\(KeyError"):
        await writer.create_deck(name="X", commander=None)


async def test_rename_deck_through_its_edit_page(writer):
    await writer.import_session(SESSION)
    url = "https://mythic.tools/user/5V7gN6/deck/newdeck"
    fake_mythic.STATE["deck_name"] = "Eirdu"
    # the form shows another deck's name: nothing is saved
    with pytest.raises(MythicError, match="pas « Lyra » : renommage annulé"):
        await writer.rename_deck(url, "Lyra v3", expected_name="Lyra")
    assert not any(c[0] == "PUT" and c[1].startswith("/deck/") for c in fake_mythic.STATE["calls"])
    done = await writer.rename_deck(url, "Eirdu v2", expected_name="eirdu")
    assert done == {"url": url, "name": "Eirdu v2", "previous_name": "Eirdu", "changed": True}
    puts = [c for c in fake_mythic.STATE["calls"] if c[0] == "PUT" and c[1].startswith("/deck/")]
    assert [(c[1], c[2]["name"]) for c in puts] == [("/deck/2103999", "Eirdu v2")]  # the visible form button
    fake_mythic.STATE["deck_name"] = "Eirdu v2"
    same = await writer.rename_deck(url, "Eirdu v2")
    assert same["changed"] is False and len([c for c in fake_mythic.STATE["calls"] if c[0] == "PUT"
                                             and c[1].startswith("/deck/")]) == 1
    with pytest.raises(MythicError, match="invalide"):
        await writer.rename_deck("https://evil.example/deck/1", "X")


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
        self.created, self.added, self.deleted, self.taken = [], [], [], []
        self.configured = True

    async def take_from_decks(self, url, moves, source_mode="unlink"):
        self.taken.append((url, moves, source_mode))
        return {"url": url, "taken": [{"name": m["name"], "from_deck": m["from_deck"]} for m in moves],
                "failed": [], "source_mode": source_mode}

    async def create_deck(self, **kw):
        self.created.append(kw)
        code = "abc123" if len(self.created) == 1 else f"new{len(self.created)}"
        return {"url": f"https://mythic.tools/user/5V7gN6/deck/{code}", "deck_id": 1, "name": kw["name"],
                "privacy": kw["privacy"], "added": 3, "failed_cards": [],
                "collection": {"linked_to_collection": True, "cards_taken": 1}}

    async def link_collection(self, url):
        return {"url": url, "linked_to_collection": True, "cards_taken": 1}

    async def discover(self):
        from cardbrain.mythic.writer import parse_discovery

        from .fake_mythic import COLLECTION_LISTING, DECKS_LISTING

        return parse_discovery(439724, [("https://api.mythic.tools/user/decks", DECKS_LISTING),
                                        ("https://api.mythic.tools/user/collection", COLLECTION_LISTING)])

    async def add_cards(self, url, text):
        self.added.append((url, text))
        return {"url": url, "added": text.count("\n") + 1, "failed_cards": []}

    async def update_deck(self, url, removals, cards_text):
        self.updated = [*getattr(self, "updated", []), (url, removals, cards_text)]
        return {"url": url, "removed": [{"name": r["name"], "board": r["board"], "quantity": r["quantity"],
                                         "back_in_collection": r["quantity"]} for r in removals],
                "failed_removals": [], "added": cards_text.count("\n") + 1 if cards_text else 0,
                "failed_cards": [], "collection": {"linked_to_collection": True, "cards_taken": 1}}

    async def rename_deck(self, url, new_name, expected_name=None):
        self.renamed = [*getattr(self, "renamed", []), (url, new_name, expected_name)]
        return {"url": url, "name": new_name, "previous_name": expected_name, "changed": True}

    async def delete_deck(self, url, expected_name=None):
        self.deleted.append(url)
        self.expected_names = [*getattr(self, "expected_names", []), expected_name]
        return {"deleted": True, "url": url, "cards_back_in_collection": True}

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

    # Only decks of the user's account; one CardBrain created needs no name (its journal has it).
    with pytest.raises(MythicError, match="pas dans ton compte"):
        await ops.delete_deck("https://mythic.tools/user/5V7gN6/deck/someoneelse")
    done = await ops.delete_deck(result["url"])
    assert fake.deleted == [result["url"]] and fake.expected_names == ["Mon deck"]
    # Mythic is the source of truth: the deleted deck leaves CardBrain, with its draft
    assert done["drafts_deleted"] == ["Mon deck"]
    with db.tx() as conn:
        assert drafts.get(conn, d["id"]) is None
        assert conn.execute("SELECT COUNT(*) FROM sources WHERE url = ?", (result["url"],)).fetchone()[0] == 0


async def test_ops_partial_creation_is_logged_and_blocks_duplicates(db, svc):
    fake = FakeWriter()
    real_create = fake.create_deck

    async def create_then_crash(**kw):
        return {**await real_create(**kw), "collection": None, "error_after_create": "PlaywrightError : boom"}

    fake.create_deck = create_then_crash
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck", commander="Jace, Test", decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring")
        twin = drafts.save(conn, name="nouveau", commander="Jace, Test", decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring")

    result = await ops.push_draft(d["id"])
    assert "Ne relance pas la création" in result["warning"] and "boom" in result["warning"]
    entry = ops.journal()[0]
    assert (entry["action"], entry["status"], entry["target"]) == ("create_deck", "partial", result["url"])
    with db.tx() as conn:
        assert drafts.get(conn, d["id"])["mythic_url"] == result["url"]
    assert not (await ops.preview_draft(d["id"]))["ready"]  # a second push is refused: no duplicate
    assert ops._created_by_cardbrain(result["url"])  # it can still be deleted by CardBrain

    # A deck with the same name already in the Mythic account (left by an attempt that lost its URL).
    with pytest.raises(MythicError, match="existe déjà dans Mythic Tools"):
        await ops.push_draft(twin["id"])
    assert len(fake.created) == 1


async def test_ops_take_from_other_decks_only_when_asked(db, svc, fetcher):
    from cardbrain import store
    from cardbrain.mythic.links import parse_link

    from .conftest import DECK_URL, GOBLIN, LIST_URL, card

    # 2 Goblin Guide in the binder, one of them linked to the Jace deck: 1 free, 1 takeable from Jace.
    fetcher.payloads[LIST_URL]["list"]["cards"][1]["list_card_ids"] = [101, 102]
    linked = card("Goblin Guide", **GOBLIN)
    linked["collection"] = {"in": True, "from": {"id": 7999877, "name": "Classeur", "holding_id": 101},
                            "homes": [{"id": 7999877, "name": "Classeur", "holding_id": 101}]}
    fetcher.payloads[DECK_URL]["lists"]["main"]["grouped_cards"].append({"type": "Creature", "cards": [linked]})
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")

    fake = FakeWriter()
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)
    lines = "Commander\n1 Jace, Test\nDeck\n2 Goblin Guide"
    with db.tx() as conn:
        plain = drafts.save(conn, name="Gobelins", commander="Jace, Test", decklist=lines)
        asked = drafts.save(conn, name="Gobelins bis", commander="Jace, Test", decklist=lines)

    preview = await ops.preview_draft(plain["id"])
    # The only Jace, Test is the one the Jace deck took from the collection: it could move too.
    assert preview["from_other_decks"]["moves"] == [{"name": "Jace, Test", "quantity": 1, "from_deck": "Jace"},
                                                    {"name": "Goblin Guide", "quantity": 1, "from_deck": "Jace"}]
    assert preview["take_from_decks"] is False and "1 Goblin Guide" in preview["shopping"]["cards"]
    assert "1 Goblin Guide" not in (await ops.preview_draft(asked["id"], take_from_decks=True))["shopping"]["cards"]

    await ops.push_draft(plain["id"])
    assert fake.taken == []  # the user did not ask: nothing leaves the Jace deck

    result = await ops.push_draft(asked["id"], take_from_decks=True)
    url, moves, mode = fake.taken[0]
    assert url == result["url"] and mode == "unlink"
    assert moves[1]["from_deck"] == "Jace" and moves[1]["names"][0] == "Goblin Guide"
    assert result["from_other_decks"]["taken"] == [{"name": "Jace, Test", "from_deck": "Jace"},
                                                   {"name": "Goblin Guide", "from_deck": "Jace"}]
    assert ops.journal()[0]["action"] == "take_from_decks" and ops.journal()[0]["status"] == "ok"

    # An existing deck: only cards not linked yet are candidates, and here no other deck holds them.
    jace = await ops.preview_take("Jace")
    assert jace["ready"] is False and jace["moves"] == []
    with pytest.raises(MythicError, match="Aucune carte"):
        await ops.take_from_decks("Jace")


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
        assert "Aucun deck synchronisé" in call(read, "mythic_take_from_decks", {"deck": "Jace"})["error"]
        denied = call(read, "mythic_take_from_decks", {"deck": "Jace", "cards": ["Sol Ring"], "confirm": True})
        assert "permission de lecture" in denied["error"] and fake.taken == []
        nouveau = call(read, "mythic_delete_deck", {"deck": "https://mythic.tools/user/5V7gN6/deck/6tQZri"})
        assert nouveau["preview"]["name"] == "Nouveau" and nouveau["preview"]["confirm_with"]["deck_name"] == "Nouveau"
        denied = call(read, "mythic_delete_deck", {"deck": "https://mythic.tools/user/5V7gN6/deck/6tQZri",
                                                   "deck_name": "Nouveau", "confirm": True})
        assert "permission de lecture" in denied["error"] and fake.deleted == []


async def test_ops_update_deck_in_place(db, svc):
    fake = FakeWriter()
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck", commander="Jace, Test",
                        decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n2 Island")
    first = await ops.push_draft(d["id"], privacy="private")
    with pytest.raises(MythicError, match="déjà dans Mythic"):
        await ops.push_draft(d["id"])
    with db.tx() as conn:
        drafts.save(conn, name="Mon deck", commander="Jace, Test", draft_id=d["id"],
                    decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n1 Island\n1 Goblin Guide\n"
                             "Sideboard\n1 Expressive Iteration")
    preview = await ops.preview_update(d["id"])
    assert preview["ready"] and preview["method"] == "in_place" and "_diff" not in preview
    assert preview["added"] == ["1 Goblin Guide (main)", "1 Expressive Iteration (sideboard)"]
    assert preview["removed"] == ["1 Island (main)"]
    assert preview["current_from"].startswith("dernière liste écrite par CardBrain")  # not readable from Mythic here
    assert "retournent dans leur boîte/classeur" in preview["how"]

    done = await ops.update_deck(d["id"])
    # nothing deleted nor recreated: same deck, only the differences
    assert fake.deleted == [] and len(fake.created) == 1 and done["url"] == first["url"]
    url, removals, text = fake.updated[0]
    assert url == first["url"] and text == "1 Goblin Guide\nSideboard\n1 Expressive Iteration"
    assert [(r["name"], r["board"], r["quantity"]) for r in removals] == [("Island", "main", 1)]
    assert done["method"] == "in_place" and done["cards_back_in_collection"] == 1 and "warnings" not in done
    entry = ops.journal()[0]
    assert (entry["action"], entry["status"], entry["details"]["method"]) == ("update_deck", "ok", "in_place")
    with db.tx() as conn:
        assert drafts.get(conn, d["id"])["mythic_url"] == first["url"]
    # the deck now matches the draft: nothing left to do
    assert not (await ops.preview_update(d["id"]))["ready"]

    # a removal Mythic could not make is reported, never hidden
    with db.tx() as conn:
        drafts.save(conn, name="Mon deck", commander="Jace, Test", draft_id=d["id"],
                    decklist="Commander\n1 Jace, Test\nDeck\n1 Island\n1 Goblin Guide\nSideboard\n1 Expressive Iteration")
    real = fake.update_deck

    async def stuck(url, removals, text):
        return {**await real(url, [], text), "failed_removals": [
            {"name": "Sol Ring", "board": "main", "quantity": 1, "error": "carte introuvable sur la page du deck"}]}

    fake.update_deck = stuck
    with pytest.raises(MythicError, match="ou le brouillon a changé depuis l'aperçu"):  # not shown yet
        await ops.update_deck(d["id"])
    assert (await ops.preview_update(d["id"]))["removed"] == ["1 Sol Ring (main)"]
    partial = await ops.update_deck(d["id"])
    assert "Sol Ring" in partial["warnings"][0] and "Restore cards into collection" in partial["warnings"][0]
    assert ops.journal()[0]["status"] == "partial"


async def test_ops_delete_or_change_a_deck_the_user_built(db, svc, fetcher):
    from cardbrain import store
    from cardbrain.mythic.links import parse_link

    from .conftest import DECK_URL

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
    await svc.sync.run(trigger="test")
    fake = FakeWriter()
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)

    preview = await ops.preview_delete("Jace")
    assert (preview["name"], preview["deck_url"], preview["created_by_cardbrain"]) == ("Jace", DECK_URL, False)
    assert preview["cards"] and preview["confirm_with"] == {"confirm": True, "deck_name": "Jace"}
    for wrong in (None, "Jace 2"):  # a deck CardBrain did not create needs its exact name back
        with pytest.raises(MythicError, match="deck_name = « Jace »"):
            await ops.delete_deck("Jace", deck_name=wrong)
    assert fake.deleted == []

    # A deck of the account that CardBrain does not sync: found by the discovery, named from it.
    nouveau = await ops.preview_delete("https://mythic.tools/user/5V7gN6/deck/6tQZri")
    assert nouveau["name"] == "Nouveau" and nouveau["cards"] is None

    # Changing the user's deck to match an edited draft (removals included), in place: no name needed.
    with db.tx() as conn:
        d = drafts.save(conn, name="Jace v2", commander="Jace, Test",
                        decklist="Commander\n1 Jace, Test\nDeck\n1 Goblin Guide\n2 Island")
    up = await ops.preview_update(d["id"], deck="Jace")
    assert up["ready"] and up["deck"] == "Jace" and up["method"] == "in_place" and up["confirm_with"] is None
    assert up["added"] == ["1 Goblin Guide (main)"]
    assert up["removed"] == ["1 Sol Ring (main)", "1 Expressive Iteration (maybeboard)"]
    assert up["current_from"].startswith("Mythic Tools, lu le")
    # what is still to buy: the commander this deck already took from the collection is owned, not to buy
    assert up["shopping"]["cards"] == ["1 Goblin Guide"]

    # The user changed the deck in Mythic after the preview: it is read again, nothing is done, the new changes
    # are returned to be shown; once shown, the confirmation goes through.
    from .conftest import GOBLIN, card
    fetcher.payloads[DECK_URL]["lists"]["main"]["grouped_cards"].append(
        {"type": "Creature", "cards": [card("Goblin Guide", **GOBLIN)]})
    with db.tx() as conn:
        conn.execute("UPDATE sources SET last_synced_at = '2026-01-01T00:00:00+00:00' WHERE url = ?", (DECK_URL,))
    with pytest.raises(MythicError, match="a changé depuis l'aperçu") as changed:
        await ops.update_deck(d["id"], deck="Jace")
    assert "ajouts aucun" in str(changed.value) and not getattr(fake, "updated", None)
    done = await ops.update_deck(d["id"], deck="Jace")
    url, removals, text = fake.updated[0]
    assert url == DECK_URL and text == "" and done["url"] == DECK_URL and fake.deleted == []
    # the change is the deck's next version, carried by its name in Mythic; the Goblin Guide the user added by hand
    # in Mythic, seen when the deck was read again, is a sub-version of v1
    assert done["version"] == {"version": "v2", "previous_version": "v1.1", "renamed": "Jace v2"}
    assert fake.renamed == [(DECK_URL, "Jace v2", "Jace")]
    assert [(r["name"], r["board"]) for r in removals] == [("Sol Ring", "main"), ("Expressive Iteration", "maybeboard")]
    assert removals[0]["names"][0] == "Sol Ring"  # every name the deck page may show
    with db.tx() as conn:
        assert drafts.get(conn, d["id"])["mythic_url"] == DECK_URL
        assert conn.execute("SELECT 1 FROM sources WHERE url = ?", (DECK_URL,)).fetchone() is not None

    # A new commander cannot be set in place: only with recreate=true (delete + recreate), and the exact name.
    with db.tx() as conn:
        new_cmd = drafts.save(conn, name="Gobelins", commander="Goblin Guide",
                              decklist="Commander\n1 Goblin Guide\nDeck\n1 Sol Ring")
    up = await ops.preview_update(new_cmd["id"], deck="Jace")
    assert not up["ready"] and "recreate=true" in " ".join(up["problems"])
    with pytest.raises(MythicError, match="commandant change"):
        await ops.update_deck(new_cmd["id"], deck="Jace")
    up = await ops.preview_update(new_cmd["id"], deck="Jace", recreate=True)
    assert up["ready"] and up["method"] == "recreate" and up["confirm_with"] == {"deck_name": "Jace"}
    assert up["version"] == {"now": "v1.1", "next": "v3", "rename_to": "Gobelins v3"}  # v2 not seen by a sync yet
    with pytest.raises(MythicError, match="deck_name"):
        await ops.update_deck(new_cmd["id"], deck="Jace", recreate=True)
    done = await ops.update_deck(new_cmd["id"], deck="Jace", deck_name="jace", recreate=True)
    assert fake.deleted == [DECK_URL] and fake.expected_names == ["Jace"] and fake.created[0]["name"] == "Gobelins v3"
    assert done["method"] == "recreate" and done["version"]["version"] == "v3"
    with db.tx() as conn:
        assert drafts.get(conn, new_cmd["id"])["mythic_url"] == done["url"]
        assert conn.execute("SELECT 1 FROM sources WHERE url = ?", (DECK_URL,)).fetchone() is None
        # the history follows the recreated deck
        history = versions.history(conn, done["url"])
        assert [v["version"] for v in history["versions"]] == ["v1.1", "v1"] and history["pending"]["version"] == "v3"
        assert history["versions"][0]["origin"] == "mythic" and history["versions"][0]["added"] == [
            {"board": "main", "name": "Goblin Guide", "quantity": 1}]
        assert versions.history(conn, DECK_URL)["total"] == 0


async def test_ops_discovery_adds_new_sources_and_respects_removals(db, svc):
    ops = MythicOps(db, FakeWriter(), svc.analyzer, svc.sync)
    found = await ops.discover()
    assert {x["name"] for x in found["new"]} == {"Jace", "Nouveau", "Classeur", "Boîte"} and "added" not in found
    ops.ignore_source("https://mythic.tools/user/5V7gN6/collection/list/4HgrEA")
    applied = await ops.discover(apply=True)
    assert applied["added"] == 3 and applied["ignored"] == ["Classeur"] and ops.discovery_auto
    again = await ops.discover(apply=True)
    assert again["new"] == [] and again["already_tracked"] == 3


async def test_admin_pages_for_collection_features(db, svc):
    from starlette.testclient import TestClient

    from cardbrain.admin import build_admin_app

    svc.mythic = MythicOps(db, FakeWriter(), svc.analyzer, svc.sync)
    with db.tx() as conn:
        d = drafts.save(conn, name="Mon deck", commander="Jace, Test", decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring")
    await svc.mythic.push_draft(d["id"])
    with db.tx() as conn:
        drafts.save(conn, name="Mon deck", commander="Jace, Test", draft_id=d["id"],
                    decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n1 Black Lotus")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        home = client.get("/").text
        assert "Trouver tous mes decks et classeurs" in home
        csrf = client.cookies["cb_csrf"]
        page = client.get(f"/drafts/{d['id']}").text
        assert "Mettre à jour dans Mythic Tools" in page and "1 Black Lotus (main)" in page
        assert "À acheter" in page and "Copier la liste d'achat" in page
        done = client.post(f"/drafts/{d['id']}/mythic/update", data={"csrf": csrf})
        assert "Deck mis à jour dans Mythic Tools" in done.text
        found = client.post("/discover", data={"csrf": csrf})
        assert "ajouté(s)" in found.text and "Classeur" in found.text


def _deck(name: str, ident: int, payload: dict | None = None) -> dict:
    from .conftest import deck_payload

    payload = payload or deck_payload()
    payload["deck"].update(name=name, id=ident)
    return payload


async def test_decks_deleted_in_mythic_leave_cardbrain_with_their_drafts(db, svc, fetcher):
    """2026-12-13, the user: Mythic Tools is the source of truth, CardBrain must not pile up decks that are not in
    Mythic any more (five deleted decks were still there, empty, and "Lyra" matched three decks). A deck that
    Mythic no longer lists and that reads empty leaves CardBrain with its drafts; an archived deck (not listed,
    still full), another user's deck and everything when Mythic's listing is unreadable stay."""
    from cardbrain import store
    from cardbrain.mythic.links import link_for, parse_link

    from .conftest import DECK_URL

    gone, archived = link_for("deck", 439724, 2100111).url, link_for("deck", 439724, 2100222).url
    other = link_for("deck", 1234, 2100333).url  # someone else's deck, shared with a link
    empty = _deck("Lyra débutant", 2100111)
    for board in empty["lists"].values():
        board.update(count=0, grouped_cards=[])
    fetcher.payloads.update({gone: empty, archived: _deck("Archivé", 2100222), other: _deck("Ami", 2100333)})
    with db.tx() as conn:
        for url in (DECK_URL, gone, archived, other):
            store.add_source(conn, parse_link(url))
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        old = drafts.save(conn, name="Lyra débutant", decklist="1 Sol Ring", notes="plan")
        drafts.link(conn, old["id"], gone)
        loose = drafts.save(conn, name="Idée", decklist="1 Sol Ring")  # never sent to Mythic: the user decides
    fake = FakeWriter()
    ops = MythicOps(db, fake, svc.analyzer, svc.sync)

    listed = await ops.discover()
    assert listed["gone_from_mythic"] == ["Lyra débutant"]
    with db.tx() as conn:
        assert drafts.get(conn, old["id"])  # listing changes nothing
    applied = await ops.discover(apply=True)
    assert applied["removed_from_cardbrain"] == ["Lyra débutant"] and applied["drafts_deleted"] == ["Lyra débutant"]
    with db.tx() as conn:
        urls = {r["url"] for r in conn.execute("SELECT url FROM sources")}
        assert gone not in urls and {DECK_URL, archived, other} <= urls
        assert drafts.get(conn, old["id"]) is None and drafts.get(conn, loose["id"])
    assert ops.journal()[0]["action"] == "discover"

    # Mythic's listing unreadable (empty, or another shape): nothing is removed.
    with db.tx() as conn:
        store.add_source(conn, parse_link(gone))
    real = fake.discover

    async def nothing_listed():
        return {**await real(), "decks": [], "lists": []}

    fake.discover = nothing_listed
    assert (await ops.discover(apply=True)).get("removed_from_cardbrain") is None
    with db.tx() as conn:
        assert conn.execute("SELECT 1 FROM sources WHERE url = ?", (gone,)).fetchone()


async def test_a_mythic_deck_has_one_draft_that_follows_mythic(db, svc, fetcher):
    """The draft of a deck that is in Mythic is its working copy: older drafts of the same deck are folded into it
    (notes kept); after a sync it takes the deck's list when the deck changed in Mythic (by hand), but keeps a
    change saved in the draft and not sent yet while Mythic is unchanged."""
    from cardbrain import store
    from cardbrain.mythic.links import parse_link

    from .conftest import DECK_URL

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        older = drafts.save(conn, name="Jace v1", decklist="1 Sol Ring", notes="Ancien plan")
        conn.execute("UPDATE drafts SET mythic_url = ? WHERE id = ?", (DECK_URL, older["id"]))  # older code
        d = drafts.save(conn, name="Jace", commander="Jace, Test", notes="Plan",
                        decklist="Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n2 Island\nMaybeboard\n"
                                 "1 Expressive Iteration")
        assert drafts.link(conn, d["id"], DECK_URL) == [older["id"]]
        assert drafts.get(conn, older["id"]) is None
        assert drafts.get(conn, d["id"])["notes"] == "Plan\n\nAncien plan"
        assert [x["in_mythic"] for x in drafts.list_all(conn)] == [DECK_URL]

    await svc.sync.run(trigger="test")  # same list as Mythic: nothing rewritten
    with db.tx() as conn:
        assert drafts.get(conn, d["id"])["previous_versions"] == 0
        pending = "Commander\n1 Jace, Test\nDeck\n1 Sol Ring\n1 Black Lotus\n2 Island"
        drafts.save(conn, name="Jace", commander="Jace, Test", notes="Plan", decklist=pending, draft_id=d["id"])
    await svc.sync.run(trigger="test")  # Mythic unchanged: the change saved in the draft is kept
    with db.tx() as conn:
        assert drafts.get(conn, d["id"])["decklist"] == pending

    with db.tx() as conn:  # a second draft of the deck left by an older version: folded into the latest one
        stray = drafts.save(conn, name="Jace v0", decklist="1 Island", notes="Vieille note")
        conn.execute("UPDATE drafts SET mythic_url = ?, updated_at = '2026-11-01T00:00:00+00:00' WHERE id = ?",
                     (DECK_URL, stray["id"]))
    changed = _deck("Jace", 2100690)  # the user removed Sol Ring by hand in Mythic
    changed["lists"]["main"]["grouped_cards"] = [g for g in changed["lists"]["main"]["grouped_cards"]
                                                 if g["type"] != "Artifact"]
    fetcher.payloads[DECK_URL] = changed
    await svc.sync.run(trigger="test")
    with db.tx() as conn:
        now = drafts.get(conn, d["id"])
    assert now["decklist"] == ("Commander\n1 Jace, Test\n\nDeck\n2 Island\n\nMaybeboard\n"
                               "1 Expressive Iteration")
    assert now["notes"] == "Plan\n\nVieille note" and now["previous_versions"] == 2
    with db.tx() as conn:
        assert drafts.get(conn, stray["id"]) is None
