"""Parse and validate Mythic Tools share links."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

ALLOWED_HOSTS = {"mythic.tools", "www.mythic.tools"}
_CODE = r"[A-Za-z0-9_-]{1,32}"
_DECK_PATH = re.compile(rf"^/user/(?P<user>{_CODE})/deck/(?P<item>{_CODE})/?$")
_LIST_PATH = re.compile(rf"^/user/(?P<user>{_CODE})/collection/list/(?P<item>{_CODE})/?$")


# Mythic Tools shows numeric ids as short codes in its URLs (439724 -> 5V7gN6): a multiplicative scramble
# modulo 2^31-1 written in base 54. Same arithmetic as the site, so discovered decks get their usual links.
_ALPHABET = "23456789abcdefghijkmnpqrstuvwyzABCDEFGHJKLMNPQRSTUVWYZ"
_MOD, _MUL, _INV = 2147483647, 1580030173, 1989098352


def encode_id(number: int) -> str:
    n = number * _MUL % _MOD if number else 0
    if n == 0:
        return _ALPHABET[0]
    out = ""
    while n > 0:
        out = _ALPHABET[n % 54] + out
        n //= 54
    return out


def decode_code(code: str) -> int:
    n = 0
    for ch in code.split("X")[0]:
        idx = _ALPHABET.find(ch)
        if idx < 0:
            break
        n = n * 54 + idx
    return n * _INV % _MOD if n else 0


class InvalidLinkError(ValueError):
    pass


@dataclass(frozen=True)
class MythicLink:
    kind: str  # "deck" | "list"
    user_code: str
    item_code: str

    @property
    def url(self) -> str:
        if self.kind == "deck":
            return f"https://mythic.tools/user/{self.user_code}/deck/{self.item_code}"
        return f"https://mythic.tools/user/{self.user_code}/collection/list/{self.item_code}"


def link_for(kind: str, user_id: int, item_id: int) -> MythicLink:
    return MythicLink(kind=kind, user_code=encode_id(int(user_id)), item_code=encode_id(int(item_id)))


def parse_link(raw: str) -> MythicLink:
    """Accept a deck link (/user/X/deck/Y) or a collection list link (/user/X/collection/list/Y)."""
    raw = (raw or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise InvalidLinkError("Le lien doit commencer par https://mythic.tools/")
    for kind, pattern in (("deck", _DECK_PATH), ("list", _LIST_PATH)):
        match = pattern.match(parsed.path)
        if match:
            return MythicLink(kind=kind, user_code=match["user"], item_code=match["item"])
    raise InvalidLinkError(
        "Lien non reconnu : attendu /user/<id>/deck/<id> ou /user/<id>/collection/list/<id>"
    )
