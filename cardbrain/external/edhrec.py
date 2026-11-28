"""EDHREC public JSON pages: commander recommendations, themes and average decks."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .http import HttpClient, NotFoundError

API = "https://json.edhrec.com/pages"


def slugify(name: str) -> str:
    """'Niv-Mizzet, Parun' -> 'niv-mizzet-parun' (EDHREC slug rules); only the front face is used."""
    name = name.split("//")[0].strip()
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    name = re.sub(r"[^a-zA-Z0-9\s-]", "", name).strip().lower()
    return re.sub(r"[\s-]+", "-", name)


class Edhrec:
    def __init__(self, http: HttpClient):
        self.http = http

    async def commander(self, name: str, theme: str | None = None, budget: bool = False) -> dict[str, Any] | None:
        path = f"commanders/{slugify(name)}"
        if theme:
            path += f"/{slugify(theme)}"
        if budget:
            path += "/budget"
        try:
            data = await self.http.get_json(f"{API}/{path}.json", ttl=24 * 3600)
        except NotFoundError:
            return None
        jd = (data.get("container") or {}).get("json_dict") or {}
        card = jd.get("card") or {}
        lists = []
        for cl in jd.get("cardlists") or []:
            lists.append({
                "category": cl.get("header"),
                "cards": [
                    {
                        "name": cv.get("name"),
                        "synergy": round(cv["synergy"], 2) if isinstance(cv.get("synergy"), (int, float)) else None,
                        "inclusion": round(cv["num_decks"] / cv["potential_decks"], 2)
                        if cv.get("num_decks") and cv.get("potential_decks") else None,
                        "num_decks": cv.get("num_decks"),
                    }
                    for cv in cl.get("cardviews") or []
                ],
            })
        return {
            "commander": card.get("name") or name,
            "decks": card.get("num_decks"),
            "rank": card.get("rank"),
            "salt": round(card["salt"], 2) if isinstance(card.get("salt"), (int, float)) else None,
            "themes": [{"name": t.get("value"), "slug": t.get("slug"), "decks": t.get("count")}
                       for t in (data.get("tag_counts") or [])[:25]],
            "similar_commanders": data.get("similar") or [],
            "average_type_counts": {k: data.get(k) for k in ("creature", "instant", "sorcery", "artifact",
                                                           "enchantment", "planeswalker", "land", "basic", "nonbasic")
                                    if data.get(k) is not None},
            "lists": lists,
            "url": f"https://edhrec.com/{path}",
        }

    async def average_deck(self, name: str, theme: str | None = None) -> dict[str, Any] | None:
        path = f"average-decks/{slugify(name)}"
        if theme:
            path += f"/{slugify(theme)}"
        try:
            data = await self.http.get_json(f"{API}/{path}.json", ttl=24 * 3600)
        except NotFoundError:
            return None
        deck = data.get("deck") or {}
        sections = {}
        for section, cards in (deck.get("cards") or {}).items():
            sections[section] = [{"name": c[0], "quantity": c[1]} for c in cards if isinstance(c, list) and c]
        return {
            "commander": (deck.get("commander") or [name])[0],
            "sections": sections,
            "url": f"https://edhrec.com/{path}",
        }
