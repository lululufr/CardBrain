import pytest

from cardbrain import library, store
from cardbrain.external.scryfall import upsert_oracle_cards
from cardbrain.mythic.links import parse_link
from cardbrain.query import QueryError, compile_query, tokenize

from .conftest import DECK_URL, LIST_URL


def oracle(oid, name, **kw):
    base = {"oracle_id": oid, "name": name, "mana_cost": None, "cmc": None, "type_line": None, "oracle_text": None,
            "colors": "", "color_identity": "", "keywords": [], "legalities": {}, "game_changer": False,
            "edhrec_rank": None, "price_eur": None, "price_usd": None, "produced_mana": None, "power": None,
            "toughness": None, "loyalty": None, "layout": "normal", "rarity": None, "image_url": None,
            "scryfall_uri": None}
    return {**base, **kw}


@pytest.fixture
async def lib(db, sync):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await sync.run(trigger="test")
    with db.tx() as conn:
        upsert_oracle_cards(conn, [
            oracle("o-solring", "Sol Ring", edhrec_rank=1, game_changer=False, produced_mana="C"),
            oracle("o-goblin", "Goblin Guide", keywords=["Haste"], edhrec_rank=900, power="2", toughness="2"),
            oracle("o-jace", "Jace, Test", edhrec_rank=5000, game_changer=True, power="3", toughness="5"),
            oracle("o-iter", "Expressive Iteration", edhrec_rank=300),
        ])
        conn.executemany("INSERT INTO card_tags (tag, oracle_id) VALUES (?, ?)", [
            ("ramp", "o-solring"), ("mana-rock", "o-solring"), ("card-advantage", "o-iter"),
            ("draw", "o-jace"), ("evasion", "o-goblin"),
        ])
    return db


def names(db, query, **kw):
    with db.tx() as conn:
        return [c["name"] for c in library.search_library(conn, query=query, **kw)["cards"]]


async def test_type_color_and_mana_value(lib):
    assert names(lib, "t:creature mv<=1") == ["Goblin Guide"]
    assert names(lib, "id<=ur") == ["Expressive Iteration", "Goblin Guide", "Island", "Sol Ring"]
    # (the fixture gives Island colors=U, unlike real basics)
    assert names(lib, "id:izzet -c:c") == ["Expressive Iteration", "Goblin Guide", "Island"]
    assert names(lib, "c:c") == ["Sol Ring"]
    assert names(lib, "c=ur") == ["Expressive Iteration"]
    assert names(lib, "id>=wubr") == ["Jace, Test"]
    assert names(lib, "c:m") == ["Expressive Iteration", "Jace, Test"]


async def test_oracle_text_regex_and_names(lib):
    assert names(lib, 'o:"top three cards"') == ["Expressive Iteration"]
    assert names(lib, "o:/scry \\d/") == ["Jace, Test"]
    assert names(lib, '!"sol ring"') == ["Sol Ring"]
    assert names(lib, "Île") == ["Island"]  # printed (French) name
    assert names(lib, "guide or iteration") == ["Expressive Iteration", "Goblin Guide"]


async def test_tags_keywords_and_flags(lib):
    assert names(lib, "otag:ramp") == ["Sol Ring"]
    assert names(lib, "otag:draw or otag:card-advantage") == ["Expressive Iteration", "Jace, Test"]
    assert names(lib, "kw:haste") == ["Goblin Guide"]
    assert names(lib, "is:gamechanger") == ["Jace, Test"]
    assert names(lib, "is:commander") == ["Jace, Test"]
    assert names(lib, "t:creature -is:gamechanger") == ["Goblin Guide"]
    assert names(lib, "pow>=3") == ["Jace, Test"]
    assert names(lib, "tou>pow") == ["Jace, Test"]


async def test_location_filters(lib):
    assert names(lib, "deck:jace board:commander") == ["Jace, Test"]
    assert names(lib, "in:binder") == ["Expressive Iteration", "Goblin Guide"]
    assert names(lib, "qty>=2") == ["Goblin Guide", "Island"]  # the maybeboard Iteration is planned, not owned
    assert names(lib, "is:foil") == ["Expressive Iteration"]
    assert names(lib, "f:commander -(t:land or t:artifact)") == ["Expressive Iteration", "Goblin Guide", "Jace, Test"]


async def test_sorting(lib):
    assert names(lib, "order:edhrec")[:2] == ["Sol Ring", "Expressive Iteration"]
    assert names(lib, "-t:land", sort="qty")[0] in ("Goblin Guide", "Expressive Iteration")


async def test_results_carry_tags_and_rank(lib):
    with lib.tx() as conn:
        card = library.search_library(conn, query="!\"Sol Ring\"")["cards"][0]
    assert card["tags"] == ["mana-rock", "ramp"] and card["edhrec_rank"] == 1


@pytest.mark.parametrize("bad, message", [
    ("otag:nope", "Tag inconnu"),
    ("foo:bar", "Critère inconnu"),
    ("mv>=abc", "numérique"),
    ("(t:creature", "Parenthèse"),
    ("c:purple", "Couleurs invalides"),
    ("f:'x", "Format invalide"),
])
def test_errors_are_explicit(bad, message):
    with pytest.raises(QueryError, match=message):
        compile_query(bad)


def test_tokenizer_handles_quotes_and_negation():
    toks = tokenize('-o:"draw a card" (t:elf or t:goblin) !"Sol Ring"')
    assert toks[0].negate and toks[0].value == "draw a card"
    assert toks[1] == "(" and toks[3] == "or" and toks[5] == ")"
    assert toks[6].exact and toks[6].value == "Sol Ring"


def test_values_are_parameterized():
    compiled = compile_query("o:\"'; DROP TABLE cards; --\"")
    assert "DROP" not in compiled.where
    assert any("DROP" in str(p) for p in compiled.params)
