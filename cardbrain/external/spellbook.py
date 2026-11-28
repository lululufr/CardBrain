"""Commander Spellbook: combo detection and bracket estimation for a list of cards."""

from __future__ import annotations

from typing import Any

from .http import HttpClient

API = "https://backend.commanderspellbook.com"

SPELLBOOK_BRACKET_TAGS = {
    "E": "Exhibition", "C": "Core", "O": "Oddball", "P": "Powerful", "S": "Spicy", "R": "Ruthless", "B": "Banned",
}


def _payload(commanders: list[str], main: list[str]) -> dict[str, Any]:
    return {
        "commanders": [{"card": n} for n in commanders],
        "main": [{"card": n} for n in main],
    }


def summarize_combo(variant: dict[str, Any], *, missing_from: set[str] | None = None) -> dict[str, Any]:
    uses = [u.get("card", {}).get("name") for u in variant.get("uses", []) if u.get("card")]
    produces = [p.get("feature", {}).get("name") for p in variant.get("produces", []) if p.get("feature")]
    out: dict[str, Any] = {
        "id": variant.get("id"),
        "cards": uses,
        "produces": produces,
        "steps": variant.get("description"),
        "prerequisites": "\n".join(filter(None, [variant.get("easyPrerequisites"), variant.get("notablePrerequisites")])) or None,
        "mana_needed": variant.get("manaNeeded") or None,
        "spellbook_bracket": SPELLBOOK_BRACKET_TAGS.get(variant.get("bracketTag", ""), variant.get("bracketTag")),
        "popularity": variant.get("popularity"),
        "url": f"https://commanderspellbook.com/combo/{variant.get('id')}/",
    }
    if missing_from is not None:
        out["missing"] = [n for n in uses if n not in missing_from]
    return {k: v for k, v in out.items() if v not in (None, "", [])}


class Spellbook:
    def __init__(self, http: HttpClient):
        self.http = http

    async def find_combos(self, commanders: list[str], main: list[str]) -> dict[str, Any]:
        data = await self.http.post_json(f"{API}/find-my-combos", _payload(commanders, main), ttl=24 * 3600)
        return data.get("results", data)

    async def estimate_bracket(self, commanders: list[str], main: list[str]) -> dict[str, Any]:
        return await self.http.post_json(f"{API}/estimate-bracket", _payload(commanders, main), ttl=24 * 3600)
