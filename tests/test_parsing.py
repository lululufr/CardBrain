import pytest

from cardbrain.mythic.links import InvalidLinkError, parse_link
from cardbrain.mythic.parser import PayloadError, parse_deck_payload, parse_list_payload

from .conftest import deck_payload, list_payload


def test_parse_deck_link():
    link = parse_link("https://mythic.tools/user/5V7gN6/deck/3yHBEL")
    assert (link.kind, link.user_code, link.item_code) == ("deck", "5V7gN6", "3yHBEL")


def test_parse_list_link_normalizes_url():
    link = parse_link("  https://www.mythic.tools/user/5V7gN6/collection/list/4HgrEA/  ")
    assert link.kind == "list"
    assert link.url == "https://mythic.tools/user/5V7gN6/collection/list/4HgrEA"


@pytest.mark.parametrize("url", [
    "http://mythic.tools/user/a/deck/b",          # not https
    "https://evil.example/user/a/deck/b",         # other host
    "https://mythic.tools.evil.example/user/a/deck/b",
    "https://mythic.tools/user/a/collection",     # not a list
    "https://mythic.tools/user/a/deck/b/../../x",
    "",
])
def test_rejects_bad_links(url):
    with pytest.raises(InvalidLinkError):
        parse_link(url)


def test_parse_deck_payload_boards_and_commander():
    snap = parse_deck_payload(deck_payload())
    assert snap.kind == "deck" and snap.remote_id == 2100690 and snap.remote_user_id == 439724
    assert snap.deck.format_name == "Commander / EDH"
    assert snap.deck.colors == "WUBR"
    boards = {(e.card.name, e.board, e.quantity) for e in snap.entries}
    assert ("Jace, Test", "commander", 1) in boards
    assert ("Island", "main", 2) in boards
    assert ("Expressive Iteration", "maybeboard", 1) in boards
    assert snap.card_count == 5
    # Bracket keeps the level and card names only (no image payloads).
    assert snap.deck.bracket == {"level": 2, "fastManaCount": 1, "fastManaCards": ["Sol Ring"]}


def test_parse_card_fields():
    snap = parse_list_payload(list_payload())
    iteration = next(e for e in snap.entries if e.card.name == "Expressive Iteration")
    assert iteration.card.printed_name == "Itération expressive"
    assert iteration.card.color_identity == "UR"
    assert iteration.card.cmc == 2.0
    assert iteration.card.price_eur == 3.0  # foil price for a foil copy
    assert iteration.card.legalities["commander"] == "legal"


def test_flat_deck_lists_are_supported():
    payload = deck_payload()
    main = payload["lists"]["main"]
    main["cards"] = [c for g in main.pop("grouped_cards") for c in g["cards"]]
    snap = parse_deck_payload(payload)
    # Without a "Commander" group the commander is still recognised by its oracle id.
    assert any(e.board == "commander" and e.card.name == "Jace, Test" for e in snap.entries)


def test_rejects_unexpected_payload():
    with pytest.raises(PayloadError):
        parse_deck_payload({"message": "nope"})
    with pytest.raises(PayloadError):
        parse_list_payload({"deck": {}})
