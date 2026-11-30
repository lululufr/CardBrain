"""Offline stand-ins for Scryfall, Commander Spellbook and EDHREC (httpx MockTransport)."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx


def sf(name, oid, *, type_line, mana="", cmc=0.0, ci="", text="", kw=(), gc=False, rank=None, eur=None,
       produced=None, power=None, toughness=None, legal="legal"):
    return {
        "object": "card", "id": "s-" + oid[2:], "oracle_id": oid, "name": name, "mana_cost": mana, "cmc": cmc, "type_line": type_line,
        "oracle_text": text, "colors": list(ci), "color_identity": list(ci), "keywords": list(kw),
        "legalities": {"commander": legal, "modern": "legal"}, "game_changer": gc, "edhrec_rank": rank,
        "prices": {"eur": str(eur) if eur is not None else None, "usd": None}, "produced_mana": produced,
        "power": power, "toughness": toughness, "layout": "normal", "rarity": "rare",
        "image_uris": {"normal": f"https://cards.scryfall.io/normal/{oid}.jpg"},
        "scryfall_uri": f"https://scryfall.com/card/{oid}",
    }


CARDS = {c["name"]: c for c in [
    sf("Sol Ring", "o-solring", type_line="Artifact", mana="{1}", cmc=1, text="{T}: Add {C}{C}.", rank=1,
       eur=1.5, produced=["C"]),
    sf("Jace, Test", "o-jace", type_line="Legendary Creature — Human Wizard", mana="{U}{B}{R}{W}", cmc=4,
       ci="WUBR", text="Whenever you draw a card, scry 1.", gc=True, rank=5000, eur=3.0, power="3", toughness="5"),
    sf("Island", "o-island", type_line="Basic Land — Island", ci="U", produced=["U"], eur=0.1),
    sf("Expressive Iteration", "o-iter", type_line="Sorcery", mana="{U}{R}", cmc=2, ci="UR",
       text="Look at the top three cards of your library.", rank=300, eur=4.0),
    sf("Goblin Guide", "o-goblin", type_line="Creature — Goblin", mana="{R}", cmc=1, ci="R", text="Haste",
       kw=["Haste"], rank=900, eur=2.0, power="2", toughness="2"),
    sf("Swords to Plowshares", "o-stp", type_line="Instant", mana="{W}", cmc=1, ci="W",
       text="Exile target creature.", rank=10, eur=1.0),
    sf("Armageddon", "o-geddon", type_line="Sorcery", mana="{3}{W}", cmc=4, ci="W", text="Destroy all lands.",
       eur=8.0),
    sf("Black Lotus", "o-lotus", type_line="Artifact", mana="{0}", cmc=0, text="Add three mana.", eur=20000.0,
       legal="banned"),
]}
TAGS = {"ramp": ["o-solring"], "mana-rock": ["o-solring"], "removal": ["o-stp"], "creature-removal": ["o-stp"],
        "mass-land-denial": ["o-geddon"], "draw": ["o-jace"], "card-advantage": ["o-iter"]}
BY_ORACLE = {c["oracle_id"]: c for c in CARDS.values()}
BY_ID = {c["id"]: c for c in CARDS.values()}
# Oracle ids Scryfall "does not know" (like some Mythic special printings): only findable by printing id.
UNKNOWN_ORACLES = {"o-goblin"}
# MTG Arena: cards absent from Arena, and Historic Brawl legality overrides.
NOT_ON_ARENA = {"o-solring", "o-lotus"}
ARENA_BRAWL = {"o-geddon": "banned"}
# Per-printing EUR price overrides, to simulate price moves between two snapshots.
PRICES: dict[str, float] = {}
FRENCH = {"o-solring": {"printed_name": "Anneau solaire", "printed_type_line": "Artefact",
                        "printed_text": "{T} : Ajoutez {C}{C}.",
                        "image_uris": {"normal": "https://cards.scryfall.io/normal/front/f/r/solring-fr.jpg"}}}


# Paper printings per oracle id: (set, collector number, eur, eur_foil). Default: one printing at the card price.
PRINTINGS: dict[str, list[tuple[str, str, float | None, float | None]]] = {
    "o-jace": [("tst", "1", 3.0, 30.0)],
    "o-solring": [("c21", "263", 1.0, 3.0), ("cmm", "703", 9.0, 25.0)],
}

# Vinted search pages served by the fake www.vinted.fr: search text (lowercase) -> list of pages of items.
VINTED: dict[str, list[list[dict]]] = {}
VINTED_CALLS: list[dict[str, str]] = []
VINTED_BLOCKED: set[str] = set()   # search texts answered with HTTP 403


def vinted_item(item_id, title, price, *, fee=None, brand="Magic: The Gathering", condition="Très bon état",
                currency="EUR"):
    """A Vinted catalog item, shaped like the "productItem" objects of the real page."""
    fee = round(0.7 + price * 0.05, 2) if fee is None else fee
    return {"id": item_id, "title": title, "url": f"/items/{item_id}-{title.lower().replace(' ', '-')}",
            "favouriteCount": 1, "price": {"amount": f"{price:.2f}", "currencyCode": currency},
            "serviceFee": {"amount": f"{fee:.2f}", "currencyCode": currency},
            "totalItemPrice": {"amount": f"{price + fee:.2f}", "currencyCode": currency}, "isPromoted": False,
            "thumbnailUrl": f"https://images1.vinted.net/t/{item_id}/310x430/x.webp", "user": {"id": 77, "isBusiness": False},
            "itemBox": {"firstLine": brand, "secondLine": condition, "exposure": "$undefined"}}


def vinted_page(items, page=1, total_pages=1) -> str:
    """HTML of a catalog page: the data sits in Next.js flight chunks, like on the real site."""
    flight = "0:[" + ",".join(json.dumps({"id": i["id"], "productItem": i}) for i in items) + "]\n"
    flight += "1:" + json.dumps({"pagination": {"current_page": page, "per_page": 96, "total_entries": len(items) * total_pages,
                                                "total_pages": total_pages}}) + "\n"
    half = len(flight) // 2  # split in two chunks, as the real page does
    chunks = "".join(f'<script>self.__next_f.push([1,{json.dumps(part)}])</script>' for part in (flight[:half], flight[half:]))
    return f"<!doctype html><html><body><div>catalogue</div>{chunks}</body></html>"


def with_price(card):
    if card["id"] in PRICES:
        return {**card, "prices": {**card["prices"], "eur": str(PRICES[card["id"]])}}
    return card


def combo(cid, names, produces="Infinite mana"):
    return {"id": cid, "uses": [{"card": {"name": n}} for n in names],
            "produces": [{"feature": {"name": produces}}], "description": "Do the thing.",
            "bracketTag": "S", "popularity": 100 if "Goblin Guide" in names else 10}


def handler(request: httpx.Request) -> httpx.Response:
    url = urlsplit(str(request.url))
    qs = {k: v[0] for k, v in parse_qs(url.query).items()}
    body = json.loads(request.content) if request.content else {}
    if url.hostname == "www.vinted.fr" and url.path == "/catalog":
        text = qs.get("search_text", "").lower()
        VINTED_CALLS.append(qs)
        if text in VINTED_BLOCKED:
            return httpx.Response(403, text="<html>blocked</html>")
        pages = VINTED.get(text, [[]])
        page = int(qs.get("page", 1))
        items = pages[page - 1] if page <= len(pages) else []
        return httpx.Response(200, text=vinted_page(items, page, len(pages)), headers={"content-type": "text/html"})
    if url.hostname == "api.scryfall.com":
        if url.path == "/catalog/card-names":
            return httpx.Response(200, json={"object": "catalog", "data": sorted(CARDS) + ["_____ Goblin", "Secret Lair"]})
        if url.path == "/cards/collection":
            data, missing = [], []
            for ident in body["identifiers"]:
                oid = ident.get("oracle_id")
                card = (None if oid in UNKNOWN_ORACLES else BY_ORACLE.get(oid)) or BY_ID.get(ident.get("id")) or next(
                    (c for n, c in CARDS.items() if ident.get("name", "").lower() in (n.lower(),)), None)
                (data.append(with_price(card)) if card else missing.append(ident))
            return httpx.Response(200, json={"data": data, "not_found": missing})
        if url.path == "/cards/named":
            card = next((c for n, c in CARDS.items() if qs["fuzzy"].lower() in n.lower()), None)
            return httpx.Response(200, json=card) if card else httpx.Response(404, json={"details": "No card"})
        if url.path == "/cards/search":
            q = qs.get("q", "")
            if q.startswith("oracleid:") and "game:paper" in q:  # printings with prices (purchase watch)
                oid = q.split()[0][len("oracleid:"):]
                if oid not in BY_ORACLE:
                    return httpx.Response(404, json={"details": "No cards found"})
                card = BY_ORACLE[oid]
                eur = card["prices"]["eur"]
                rows = PRINTINGS.get(oid) or [("tst", "1", float(eur) if eur else None, None)]
                data = [{**card, "set": st, "collector_number": num,
                         "prices": {"eur": str(e) if e is not None else None, "eur_foil": str(f) if f is not None else None}}
                        for st, num, e, f in rows]
                return httpx.Response(200, json={"total_cards": len(data), "has_more": False, "data": data})
            if q.startswith("oracleid:"):
                oid = q.split()[0][len("oracleid:"):]
                if oid not in FRENCH:
                    return httpx.Response(404, json={"details": "No cards found"})
                return httpx.Response(200, json={"total_cards": 1, "data": [{**BY_ORACLE[oid], "lang": "fr", **FRENCH[oid]}]})
            if len(q) > 1000:  # like Scryfall, which truncates long queries
                return httpx.Response(400, json={"details": "Your search contains unclosed parentheses."})
            if q.startswith("game:arena"):
                import re as _re

                wanted = _re.findall(r"oracleid:([\w-]+)", q)
                cards = [{**BY_ORACLE[o], "legalities": {**BY_ORACLE[o]["legalities"], "brawl": ARENA_BRAWL.get(o, "legal")}}
                         for o in wanted if o in BY_ORACLE and o not in NOT_ON_ARENA]
                if not cards:
                    return httpx.Response(404, json={"details": "No cards found"})
                return httpx.Response(200, json={"total_cards": len(cards), "has_more": False, "data": cards})
            if q.startswith("otag:"):
                tag = q.split()[0][5:]
                cards = [BY_ORACLE[o] for o in TAGS.get(tag, [])]
            else:
                cards = [c for c in CARDS.values() if q.lower() in c["oracle_text"].lower() or "*" in q]
            if not cards:
                return httpx.Response(404, json={"details": "Your query didn't match any cards."})
            return httpx.Response(200, json={"total_cards": len(cards), "has_more": False, "data": cards})
    if url.hostname == "backend.commanderspellbook.com":
        names = {c["card"] for c in body.get("commanders", []) + body.get("main", [])}
        if url.path == "/find-my-combos/":
            url = url._replace(path="/find-my-combos")
        if url.path == "/find-my-combos":
            included = [combo("1-2", ["Jace, Test", "Sol Ring"])] if {"Jace, Test", "Sol Ring"} <= names else []
            almost = [combo("1-3", ["Jace, Test", "Goblin Guide"]), combo("1-4", ["Jace, Test", "Black Lotus"])]
            almost = [c for c in almost if not {u["card"]["name"] for u in c["uses"]} <= names]
            return httpx.Response(200, json={"results": {"identity": "WUBR", "included": included,
                                                         "almostIncluded": almost}})
        if url.path == "/estimate-bracket":
            cards = [{"card": {"name": n}, "gameChanger": n == "Jace, Test", "massLandDenial": n == "Armageddon",
                      "extraTurn": False} for n in names]
            combos = [{"combo": combo("1-2", ["Jace, Test", "Sol Ring"]), "definitelyTwoCard": True}] \
                if {"Jace, Test", "Sol Ring"} <= names else []
            return httpx.Response(200, json={"bracketTag": "S", "cards": cards, "combos": combos})
    if url.hostname == "json.edhrec.com":
        if url.path == "/pages/commanders/jace-test.json":
            return httpx.Response(200, json={
                "tag_counts": [{"value": "Spellslinger", "slug": "spellslinger", "count": 50}],
                "similar": ["Other Jace"], "creature": 20, "land": 36,
                "container": {"json_dict": {
                    "card": {"name": "Jace, Test", "num_decks": 1000, "rank": 42, "salt": 1.2},
                    "cardlists": [
                        {"header": "High Synergy Cards", "cardviews": [
                            {"name": "Expressive Iteration", "synergy": 0.5, "num_decks": 500, "potential_decks": 1000},
                            {"name": "Black Lotus", "synergy": 0.1, "num_decks": 10, "potential_decks": 1000}]},
                        {"header": "Top Cards", "cardviews": [
                            {"name": "Sol Ring", "synergy": 0.0, "num_decks": 990, "potential_decks": 1000}]},
                    ]}},
            })
        if url.path == "/pages/average-decks/jace-test.json":
            return httpx.Response(200, json={"deck": {"commander": ["Jace, Test"], "cards": {
                "Artifact": [["Sol Ring", 1], ["Black Lotus", 1]], "Land": [["Island", 30]]}}})
        return httpx.Response(404, json={})
    return httpx.Response(404, json={"error": f"unmocked {request.url}"})


def transport() -> httpx.MockTransport:
    return httpx.MockTransport(handler)
