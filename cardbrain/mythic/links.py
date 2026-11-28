"""Parse and validate Mythic Tools share links."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

ALLOWED_HOSTS = {"mythic.tools", "www.mythic.tools"}
_CODE = r"[A-Za-z0-9_-]{1,32}"
_DECK_PATH = re.compile(rf"^/user/(?P<user>{_CODE})/deck/(?P<item>{_CODE})/?$")
_LIST_PATH = re.compile(rf"^/user/(?P<user>{_CODE})/collection/list/(?P<item>{_CODE})/?$")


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
