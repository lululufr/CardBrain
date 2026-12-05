"""Scryfall-style search syntax, compiled to SQL over the local library.

    t:creature id<=ur mv<=3 o:"draw a card"        cards whose rules text says it
    otag:removal f:commander -is:gamechanger       by function (Scryfall Tagger tags)
    (otag:ramp or otag:mana-rock) c=g               boolean logic with parentheses
    kw:flying pow>=4 r>=rare order:edhrec           keywords, stats, rarity, sorting
    deck:Jace board:main  /  in:binder qty>=2       where the copies are (CardBrain extensions)

The SQL runs against `cards c` (owned printings) LEFT JOIN `oracle_cards o` (Scryfall data).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .external.scryfall import TAGS


class QueryError(ValueError):
    pass


COLORS = "WUBRG"
COLOR_NAMES = {
    "white": "W", "blue": "U", "black": "B", "red": "R", "green": "G",
    "azorius": "WU", "dimir": "UB", "rakdos": "BR", "gruul": "RG", "selesnya": "GW",
    "orzhov": "WB", "izzet": "UR", "golgari": "BG", "boros": "RW", "simic": "GU",
    "esper": "WUB", "grixis": "UBR", "jund": "BRG", "naya": "RGW", "bant": "GWU",
    "abzan": "WBG", "jeskai": "URW", "sultai": "BGU", "mardu": "RWB", "temur": "GUR",
    "wubrg": "WUBRG", "rainbow": "WUBRG", "5c": "WUBRG",
}
RARITY_ORDER = {"common": 0, "c": 0, "uncommon": 1, "u": 1, "rare": 2, "r": 2, "mythic": 3, "m": 3,
                "special": 4, "s": 4, "bonus": 5, "b": 5}
SORTS = {
    "name": "name COLLATE NOCASE",
    "cmc": "cmc", "mv": "cmc",
    "edhrec": "edhrec_rank IS NULL, edhrec_rank",
    "eur": "price_eur IS NULL, price_eur", "price": "price_eur IS NULL, price_eur",
    "usd": "price_usd IS NULL, price_usd",
    "qty": "quantity", "quantity": "quantity",
    "power": "power_num IS NULL, power_num", "pow": "power_num IS NULL, power_num",
    "toughness": "toughness_num IS NULL, toughness_num",
    "rarity": "rarity_num",
}

# Column expressions (owned printing first, Scryfall oracle data as fallback).
NAME = "c.name"
PRINTED_NAME = "COALESCE(o.name_fr, c.printed_name, '')"
TEXT = "COALESCE(c.oracle_text, o.oracle_text, '')"
PRINTED_TEXT = "COALESCE(o.text_fr, c.printed_text, '')"
TYPE = "COALESCE(c.type_line, o.type_line, '')"
PRINTED_TYPE = "COALESCE(o.type_line_fr, c.printed_type_line, '')"
CMC = "COALESCE(c.cmc, o.cmc)"
MANA = "COALESCE(c.mana_cost, o.mana_cost, '')"
LEGAL = "COALESCE(c.legalities, o.legalities, '{}')"
LAYOUT = "COALESCE(c.layout, o.layout, '')"


def _num(col: str) -> str:
    return f"(CASE WHEN {col} GLOB '[0-9]*' OR {col} GLOB '-[0-9]*' THEN CAST({col} AS REAL) END)"


NUMERIC = {
    "mv": CMC, "cmc": CMC, "manavalue": CMC,
    "pow": _num("COALESCE(c.power, o.power)"), "power": _num("COALESCE(c.power, o.power)"),
    "tou": _num("COALESCE(c.toughness, o.toughness)"), "toughness": _num("COALESCE(c.toughness, o.toughness)"),
    "loy": _num("COALESCE(c.loyalty, o.loyalty)"), "loyalty": _num("COALESCE(c.loyalty, o.loyalty)"),
    "edhrec": "o.edhrec_rank", "edhrecrank": "o.edhrec_rank",
    "eur": "COALESCE(c.price_eur, o.price_eur)", "price": "COALESCE(c.price_eur, o.price_eur)",
    "usd": "COALESCE(c.price_usd, o.price_usd)",
    # Copies owned as Mythic counts them (store.recompute_ownership), all printings of the card.
    "qty": "(SELECT COALESCE(SUM(e3.copies_here), 0) FROM entries e3 JOIN cards c3 ON c3.scryfall_id = e3.scryfall_id "
           "WHERE COALESCE(c3.oracle_id, c3.name) = COALESCE(c.oracle_id, c.name))",
}
NUMERIC["owned"] = NUMERIC["copies"] = NUMERIC["qty"]

TYPE_WORDS = ("creature", "land", "artifact", "enchantment", "planeswalker", "instant", "sorcery", "battle",
              "legendary", "tribal", "kindred", "equipment", "aura", "vehicle", "saga", "token", "snow", "basic")
LAYOUTS = {"dfc": ("transform", "modal_dfc", "meld", "reversible_card"), "mdfc": ("modal_dfc",),
           "transform": ("transform",), "split": ("split",), "adventure": ("adventure",), "flip": ("flip",),
           "meld": ("meld",), "saga": ("saga",), "leveler": ("leveler",), "class": ("class",)}

KEYS_HELP = (
    "name (mot nu, \"…\", !\"nom exact\"), o:/oracle: (texte, /regex/, ~ = nom de la carte), t:/type:, "
    "c:/color:, id:/identity:, m:/mana:, mv/cmc, pow, tou, loy, r:/rarity:, f:/format:/legal:, banned:, "
    "kw:/keyword:, otag:/tag:/function:, is:, not:, produces:, s:/set:, cn:, lang:, edhrec, eur, usd, "
    "deck:/source:, board:, in:deck|binder, qty, order:, direction:"
)


@dataclass
class Compiled:
    where: str
    params: list[Any] = field(default_factory=list)
    order: str | None = None
    descending: bool | None = None
    scoped: bool = False  # filters on a deck/board (deck:, board:, in:deck): its planned cards are listed too


# --- tokenizer --------------------------------------------------------------------------------

_TERM = re.compile(
    r"""
    (?P<neg>-)?
    (?:
        (?P<key>[A-Za-z_]+)(?P<op>!=|<=|>=|:|=|<|>)
        (?P<value>"(?:[^"\\]|\\.)*"|/(?:[^/\\]|\\.)+/|[^\s()]+)
      | (?P<exact>!"(?:[^"\\]|\\.)*"|![^\s()]+)
      | (?P<word>"(?:[^"\\]|\\.)*"|/(?:[^/\\]|\\.)+/|[^\s()]+)
    )
    """,
    re.VERBOSE,
)


@dataclass
class Term:
    negate: bool
    key: str | None
    op: str | None
    value: str
    regex: bool = False
    exact: bool = False


def _unquote(raw: str) -> tuple[str, bool]:
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1].replace('\\"', '"'), False
    if len(raw) >= 2 and raw[0] == raw[-1] == "/":
        return raw[1:-1], True
    return raw, False


def tokenize(text: str) -> list[Any]:
    tokens: list[Any] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(" or (ch == "-" and text[i + 1: i + 2] == "("):
            tokens.append("-(" if ch == "-" else "(")
            i += 2 if ch == "-" else 1
            continue
        if ch == ")":
            tokens.append(")")
            i += 1
            continue
        m = _TERM.match(text, i)
        if not m or m.end() == i:
            raise QueryError(f"Syntaxe invalide près de : {text[i:i + 20]!r}")
        i = m.end()
        if m["key"]:
            value, regex = _unquote(m["value"])
            tokens.append(Term(bool(m["neg"]), m["key"].lower(), m["op"], value, regex))
        elif m["exact"]:
            value, _ = _unquote(m["exact"][1:])
            tokens.append(Term(bool(m["neg"]), None, None, value, exact=True))
        else:
            raw = m["word"]
            if not m["neg"] and raw.lower() in ("or", "and"):
                tokens.append(raw.lower())
                continue
            value, regex = _unquote(raw)
            tokens.append(Term(bool(m["neg"]), None, None, value, regex))
    return tokens


# --- parser -----------------------------------------------------------------------------------

class _Parser:
    def __init__(self, tokens: list[Any]):
        self.tokens = tokens
        self.pos = 0
        self.params: list[Any] = []
        self.order: str | None = None
        self.descending: bool | None = None
        self.scoped = False

    def peek(self) -> Any:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def parse(self) -> str:
        sql = self.parse_or()
        if self.peek() is not None:
            raise QueryError("Parenthèse fermante en trop.")
        return sql

    def parse_or(self) -> str:
        parts = [self.parse_and()]
        while self.peek() == "or":
            self.pos += 1
            parts.append(self.parse_and())
        return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"

    def parse_and(self) -> str:
        parts = []
        while True:
            tok = self.peek()
            if tok is None or tok in (")", "or"):
                break
            if tok == "and":
                self.pos += 1
                continue
            sql = self.parse_unary()
            if sql:
                parts.append(sql)
        if not parts:
            return "1"
        return parts[0] if len(parts) == 1 else "(" + " AND ".join(parts) + ")"

    def parse_unary(self) -> str | None:
        tok = self.peek()
        self.pos += 1
        if tok in ("(", "-("):
            inner = self.parse_or()
            if self.peek() != ")":
                raise QueryError("Parenthèse non fermée.")
            self.pos += 1
            return f"NOT {inner}" if tok == "-(" else inner
        if isinstance(tok, Term):
            sql = self.term(tok)
            if sql is None:
                return None
            return f"NOT ({sql})" if tok.negate else sql
        raise QueryError(f"Élément inattendu : {tok!r}")

    # --- terms ---------------------------------------------------------------------------------

    def p(self, value: Any) -> str:
        self.params.append(value)
        return "?"

    def like_any(self, cols: list[str], value: str, regex: bool) -> str:
        if regex:
            return "(" + " OR ".join(f"{c} REGEXP {self.p(value)}" for c in cols) + ")"
        return "(" + " OR ".join(f"{c} LIKE {self.p(f'%{value}%')}" for c in cols) + ")"

    def term(self, t: Term) -> str | None:
        if t.key is None:
            if t.exact:
                return f"({NAME} = {self.p(t.value)} COLLATE NOCASE OR {PRINTED_NAME} = {self.p(t.value)} COLLATE NOCASE)"
            return self.like_any([NAME, PRINTED_NAME], t.value, t.regex)
        key, op, value = t.key, t.op, t.value

        if key in ("order", "sort"):
            if value.lower() not in SORTS:
                raise QueryError(f"order: inconnu ({value}). Valeurs : {', '.join(sorted(SORTS))}")
            self.order = value.lower()
            return None
        if key in ("direction", "dir"):
            self.descending = value.lower().startswith("desc")
            return None

        if key in ("name", "n"):
            return self.like_any([NAME, PRINTED_NAME], value, t.regex)
        if key in ("o", "oracle", "text", "fo", "fulloracle"):
            cols = [TEXT, PRINTED_TEXT]
            if "~" in value:
                cols = [f"REPLACE({TEXT}, c.name, '~')", PRINTED_TEXT]
            return self.like_any(cols, value, t.regex)
        if key in ("t", "type"):
            return self.like_any([TYPE, PRINTED_TYPE], value, t.regex)
        if key in ("c", "color", "colors"):
            return self.colors("c.colors", op, value, default=">=")
        if key in ("id", "identity", "ci", "commander"):
            return self.colors("c.color_identity", op, value, default="<=")
        if key in ("produces",):
            return self.colors("COALESCE(c.produced_mana, o.produced_mana, '')", op, value, default=">=")
        if key in ("m", "mana"):
            return f"{MANA} LIKE {self.p('%' + _mana(value) + '%')}"
        if key in NUMERIC:
            return self.numeric(NUMERIC[key], op, value)
        if key in ("r", "rarity"):
            return self.rarity(op, value)
        if key in ("f", "format", "legal"):
            return f"json_extract({LEGAL}, {self.p('$.' + _format(value))}) IN ('legal', 'restricted')"
        if key in ("banned", "restricted"):
            return f"json_extract({LEGAL}, {self.p('$.' + _format(value))}) = '{key}'"
        if key in ("kw", "keyword"):
            return (f"EXISTS (SELECT 1 FROM json_each(COALESCE(o.keywords, '[]')) "
                    f"WHERE lower(value) = lower({self.p(value)}))")
        if key in ("otag", "tag", "function", "oracletag", "role"):
            tag = value.lower()
            if tag not in TAGS:
                raise QueryError(f"Tag inconnu : {value}. Tags disponibles : {', '.join(TAGS)}")
            return f"EXISTS (SELECT 1 FROM card_tags ct WHERE ct.oracle_id = c.oracle_id AND ct.tag = {self.p(tag)})"
        if key in ("is", "not"):
            sql = self.is_(value.lower())
            return f"NOT ({sql})" if key == "not" else sql
        if key in ("s", "set", "e", "edition"):
            return f"lower(c.set_code) = lower({self.p(value)})"
        if key in ("cn", "number"):
            return f"c.collector_number = {self.p(value)}"
        if key in ("lang", "language"):
            return f"lower(c.lang) = lower({self.p(value)})"
        if key in ("deck", "source", "src"):
            self.scoped = True
            return ("EXISTS (SELECT 1 FROM entries e2 JOIN sources s2 ON s2.id = e2.source_id "
                    f"WHERE e2.scryfall_id = c.scryfall_id AND s2.name LIKE {self.p('%' + value + '%')})")
        if key == "board":
            self.scoped = True
            return ("EXISTS (SELECT 1 FROM entries e2 WHERE e2.scryfall_id = c.scryfall_id "
                    f"AND e2.board = {self.p(value.lower())})")
        if key == "in":
            kind = {"deck": "deck", "decks": "deck", "binder": "list", "list": "list", "lists": "list"}.get(value.lower())
            if not kind:
                raise QueryError("in: attend deck ou binder")
            # Where owned copies are, per Mythic: free in a box/binder, or taken from the collection by a deck.
            return ("EXISTS (SELECT 1 FROM entries e2 JOIN sources s2 ON s2.id = e2.source_id "
                    f"WHERE e2.scryfall_id = c.scryfall_id AND s2.kind = '{kind}' AND e2.copies_here > 0)")
        raise QueryError(f"Critère inconnu : {key}:. Critères disponibles : {KEYS_HELP}")

    def numeric(self, col: str, op: str, value: str) -> str:
        sql_op = {":": "=", "=": "=", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}[op]
        if value.lower() in NUMERIC:
            return f"{col} {sql_op} {NUMERIC[value.lower()]}"
        try:
            number = float(value)
        except ValueError as exc:
            raise QueryError(f"Valeur numérique attendue, reçu {value!r}") from exc
        return f"{col} {sql_op} {self.p(number)}"

    def rarity(self, op: str, value: str) -> str:
        if value.lower() not in RARITY_ORDER:
            raise QueryError("rarity: common, uncommon, rare, mythic")
        rank = RARITY_ORDER[value.lower()]
        sql_op = {":": "=", "=": "=", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}[op]
        return f"{RARITY_SQL} {sql_op} {self.p(rank)}"

    def colors(self, col: str, op: str, value: str, default: str) -> str:
        v = value.lower()
        if op == ":":
            op = default
        if v in ("m", "multi", "multicolor"):
            return f"length({col}) >= 2"
        if v.isdigit():
            sql_op = "=" if op == ":" else op
            return f"length({col}) {sql_op} {self.p(int(v))}"
        if v in ("c", "colorless"):
            wanted = ""
        elif v in COLOR_NAMES:
            wanted = COLOR_NAMES[v]
        elif all(ch in "wubrgc" for ch in v):
            wanted = "".join(ch for ch in COLORS if ch.lower() in v)
        else:
            raise QueryError(f"Couleurs invalides : {value} (lettres WUBRG, ou azorius, izzet, jund…)")
        if not wanted and op == ">=":
            op = "="  # c:c means "colorless", not "contains nothing"
        has_all = " AND ".join(f"instr({col}, '{ch}') > 0" for ch in wanted) or "1"
        only = " AND ".join(f"instr({col}, '{ch}') = 0" for ch in COLORS if ch not in wanted) or "1"
        n = len(wanted)
        return {
            ">=": f"({has_all})",
            "<=": f"({only})",
            "=": f"({has_all} AND {only})",
            "!=": f"NOT ({has_all} AND {only})",
            ">": f"({has_all} AND length({col}) > {n})",
            "<": f"({only} AND length({col}) < {n})",
        }[op]

    def is_(self, v: str) -> str:
        if v in ("commander", "cmdr"):
            return (f"(({TYPE} LIKE '%Legendary%' AND {TYPE} LIKE '%Creature%') "
                    f"OR {TEXT} LIKE '%can be your commander%')")
        if v in ("gamechanger", "gc"):
            return "COALESCE(o.game_changer, c.game_changer, 0) = 1"
        if v in ("permanent",):
            return "(" + " OR ".join(f"{TYPE} LIKE '%{w}%'" for w in
                                     ("Creature", "Artifact", "Enchantment", "Land", "Planeswalker", "Battle")) + ")"
        if v in ("spell",):
            return f"{TYPE} NOT LIKE '%Land%'"
        if v in ("historic",):
            return f"({TYPE} LIKE '%Legendary%' OR {TYPE} LIKE '%Artifact%' OR {TYPE} LIKE '%Saga%')"
        if v in ("multicolor", "multi"):
            return "length(c.colors) >= 2"
        if v in ("monocolor", "mono"):
            return "length(c.colors) = 1"
        if v in ("colorless",):
            return "c.colors = ''"
        if v in ("vanilla",):
            return f"{TEXT} = ''"
        if v in ("foil", "etched"):
            return ("EXISTS (SELECT 1 FROM entries e2 WHERE e2.scryfall_id = c.scryfall_id "
                    "AND e2.finish IN ('foil', 'etched'))")
        if v in ("partner",):
            return ("EXISTS (SELECT 1 FROM json_each(COALESCE(o.keywords, '[]')) WHERE lower(value) LIKE 'partner%') "
                    f"OR {TEXT} LIKE 'Partner%'")
        if v in ("mld", "masslanddenial"):
            return self.term(Term(False, "otag", ":", "mass-land-denial")) or "0"
        if v in ("extraturn",):
            return self.term(Term(False, "otag", ":", "extra-turn")) or "0"
        if v in LAYOUTS:
            return f"{LAYOUT} IN ({', '.join(repr(x) for x in LAYOUTS[v])})"
        if v in TYPE_WORDS:
            return f"{TYPE} LIKE {self.p('%' + v + '%')}"
        raise QueryError(
            f"is:{v} inconnu. Valeurs : commander, gamechanger, permanent, spell, historic, multicolor, "
            f"monocolor, colorless, vanilla, foil, partner, mld, extraturn, {', '.join(LAYOUTS)}, "
            + ", ".join(TYPE_WORDS)
        )


RARITY_SQL = ("(CASE lower(c.rarity) WHEN 'common' THEN 0 WHEN 'uncommon' THEN 1 WHEN 'rare' THEN 2 "
              "WHEN 'mythic' THEN 3 WHEN 'special' THEN 4 WHEN 'bonus' THEN 5 END)")


def _mana(value: str) -> str:
    if "{" in value:
        return value.upper()
    out = []
    for m in re.finditer(r"\d+|[A-Za-z]", value):
        out.append("{" + m.group(0).upper() + "}")
    return "".join(out)


def _format(value: str) -> str:
    v = value.lower()
    if not re.fullmatch(r"[a-z0-9_]{2,30}", v):
        raise QueryError(f"Format invalide : {value}")
    aliases = {"edh": "commander", "cedh": "commander", "pdh": "paupercommander", "duel": "duel"}
    return aliases.get(v, v)


def compile_query(text: str) -> Compiled:
    tokens = tokenize(text or "")
    parser = _Parser(tokens)
    where = parser.parse() if tokens else "1"
    return Compiled(where=where, params=parser.params, order=parser.order, descending=parser.descending,
                    scoped=parser.scoped)
