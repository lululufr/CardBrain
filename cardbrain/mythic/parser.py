"""Turn raw api.mythic.tools JSON payloads into normalized snapshots."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

COLOR_ORDER = "WUBRGC"

# Mythic Tools format ids (from api.mythic.tools/formats). Refreshed at sync time when seen.
KNOWN_FORMATS: dict[int, str] = {
    0: "None", 1: "Archon", 2: "Australian Highlander", 3: "Canadian Highlander",
    4: "European Highlander", 5: "Centurion", 6: "Commander / EDH", 7: "Conquest",
    8: "Dandân", 9: "Duel Commander", 10: "Legacy", 11: "Leviathan", 12: "Modern",
    13: "Oathbreaker", 14: "Old School", 15: "Pauper", 16: "Pauper Commander",
    17: "Pioneer", 18: "PreDH", 19: "Premodern", 20: "Primordial", 21: "Standard",
    22: "Vintage", 23: "Tiny Leaders", 24: "Brawl", 25: "Pauper Duel Commander",
    26: "Peasant", 27: "Pendragon", 28: "Limited",
}

DECK_BOARDS = ("main", "sideboard", "maybeboard")


class PayloadError(ValueError):
    pass


@dataclass
class CardData:
    scryfall_id: str
    oracle_id: str | None
    name: str
    printed_name: str | None
    lang: str | None
    mana_cost: str | None
    cmc: float | None
    type_line: str | None
    printed_type_line: str | None
    oracle_text: str | None
    printed_text: str | None
    colors: str
    color_identity: str
    power: str | None
    toughness: str | None
    loyalty: str | None
    defense: str | None
    rarity: str | None
    set_code: str | None
    set_name: str | None
    collector_number: str | None
    layout: str | None
    legalities: dict[str, str]
    produced_mana: str | None
    game_changer: bool
    card_faces: list[dict[str, Any]] | None
    image_url: str | None
    price_eur: float | None
    price_usd: float | None


@dataclass
class Entry:
    card: CardData
    board: str  # binder | commander | main | sideboard | maybeboard
    quantity: int
    finish: str | None
    condition: str | None
    lang: str | None
    remote_entry_id: int | None
    # Collection links (Mythic "collection status"): a binder entry lists its copies (holdings); a deck entry
    # linked to the collection says which binder copies it uses. Unlinked deck cards are just planned copies.
    holdings: list[int] = field(default_factory=list)
    linked: list[int] = field(default_factory=list)
    linked_qty: int = 0
    linked_from: str | None = None
    # Mythic's marker on a deck card (see collection_status), None when unknown (anonymous read, binder entry),
    # and where the user's other copies are (free in binders, or in other decks).
    status: str | None = None
    matches: dict[str, Any] | None = None


@dataclass
class DeckMeta:
    remote_id: int
    name: str
    format_id: int | None
    format_name: str | None
    colors: str
    commander_oracle_id: str | None
    partner_oracle_id: str | None
    companion_oracle_id: str | None
    description: str | None
    privacy: str | None
    bracket: dict[str, Any] | None
    remote_updated_at: str | None
    stats: dict[str, Any] | None = None
    games: list[Any] | None = None


@dataclass
class Snapshot:
    kind: str  # deck | list
    remote_user_id: int | None
    remote_id: int
    name: str
    entries: list[Entry] = field(default_factory=list)
    deck: DeckMeta | None = None

    @property
    def card_count(self) -> int:
        return sum(e.quantity for e in self.entries)


def _colors(value: Any) -> str:
    if not value:
        return ""
    letters = {str(c).upper() for c in value}
    return "".join(c for c in COLOR_ORDER if c in letters)


def _float(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _str(value: Any) -> str | None:
    return None if value is None else str(value)


def _faces(raw: Any) -> list[dict[str, Any]] | None:
    if not raw:
        return None
    keep = ("name", "printed_name", "mana_cost", "type_line", "printed_type_line",
            "oracle_text", "printed_text", "power", "toughness", "loyalty", "defense")
    faces = [{k: f.get(k) for k in keep if f.get(k) is not None} for f in raw if isinstance(f, dict)]
    return faces or None


def parse_card(raw: dict[str, Any]) -> CardData:
    scryfall_id = raw.get("scryfallid") or raw.get("cardid")
    name = raw.get("name")
    if not scryfall_id or not name:
        raise PayloadError("card without scryfallid/name")
    faces = _faces(raw.get("card_faces"))
    oracle_text = raw.get("oracle_text")
    printed_text = raw.get("printed_text")
    if faces and not oracle_text:
        oracle_text = "\n//\n".join(f.get("oracle_text", "") for f in faces) or None
    if faces and not printed_text:
        printed_text = "\n//\n".join(f.get("printed_text", "") for f in faces if f.get("printed_text")) or None
    images = raw.get("en_images") or []
    image_url = images[0].get("normal") if images and isinstance(images[0], dict) else None
    foil = raw.get("finish") in ("foil", "etched")
    price_eur = _float(raw.get("current_value_eur_foil" if foil else "current_value_eur"))
    price_usd = _float(raw.get("current_value_usd_foil" if foil else "current_value_usd"))
    return CardData(
        scryfall_id=str(scryfall_id),
        oracle_id=_str(raw.get("oracleid")),
        name=str(name),
        printed_name=_str(raw.get("printed_name")),
        lang=_str(raw.get("lang")),
        mana_cost=_str(raw.get("mana_cost")),
        cmc=_float(raw.get("cmc")),
        type_line=_str(raw.get("type_line")),
        printed_type_line=_str(raw.get("printed_type_line")),
        oracle_text=_str(oracle_text),
        printed_text=_str(printed_text),
        colors=_colors(raw.get("colors")),
        color_identity=_colors(raw.get("color_identity")),
        power=_str(raw.get("power")),
        toughness=_str(raw.get("toughness")),
        loyalty=_str(raw.get("loyalty")),
        defense=_str(raw.get("defense")),
        rarity=_str(raw.get("rarity")),
        set_code=_str(raw.get("set_code")),
        set_name=_str(raw.get("set_name")),
        collector_number=_str(raw.get("collector_number")),
        layout=_str(raw.get("layout")),
        legalities=dict(raw.get("legalities") or {}),
        produced_mana=_colors(raw.get("produced_mana")) or None,
        game_changer=bool(raw.get("game_changer")),
        card_faces=faces,
        image_url=image_url,
        price_eur=price_eur,
        price_usd=price_usd,
    )


def _ids(values: Any) -> list[int]:
    out = []
    for v in values if isinstance(values, list) else []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def _links(raw: dict[str, Any], board: str, quantity: int) -> dict[str, Any]:
    if board == "binder":
        ids = _ids(raw.get("list_card_ids")) or _ids([raw.get("list_card_id")])
        return {"holdings": ids}
    coll = raw.get("collection")
    if not isinstance(coll, dict) or coll.get("in") is not True or raw.get("proxy") is True:
        return {}
    homes = [h for h in coll.get("homes") or [] if isinstance(h, dict)]
    origin = coll.get("from") if isinstance(coll.get("from"), dict) else {}
    held = _ids([h.get("holding_id") for h in homes]) or _ids([origin.get("holding_id")])
    return {"linked": held, "linked_qty": min(quantity, len(held)) if held else quantity,
            "linked_from": _str(origin.get("name")) or next((_str(h.get("name")) for h in homes), None)}


# Mythic's collection markers on deck cards, in the order the app checks them (deck page, hover preview).
STATUSES = ("owned", "proxy", "exact_match", "alt_version", "in_deck_only", "none")


def collection_status(raw: dict[str, Any]) -> str | None:
    """The marker Mythic shows on a deck card (its own rule, read from the app 2026-12-05):
    linked to a collection copy → owned (proxy when marked so); else a free copy of this exact printing in a
    box/binder → exact_match; else a free copy of another printing → alt_version; else a copy sits in another
    deck → in_deck_only; else none. None when the payload carries no collection data (anonymous read)."""
    coll = raw.get("collection")
    if not isinstance(coll, dict):
        return None
    if coll.get("in") is True:
        return "proxy" if raw.get("proxy") is True else "owned"
    matches = coll.get("matches")
    if not isinstance(matches, dict):
        return None  # Mythic says "none" here, but without matches we cannot tell owned-elsewhere from missing
    if matches.get("exact"):
        return "exact_match"
    if matches.get("all"):
        return "alt_version"
    if matches.get("has_in_deck") is True:
        return "in_deck_only"
    return "none"


def _copy_key(item: dict[str, Any]) -> Any:
    card = item.get("card") if isinstance(item.get("card"), dict) else {}
    return card.get("list_card_id") or card.get("cardid") or id(item)


def _printing(item: dict[str, Any]) -> str | None:
    card = item.get("card") if isinstance(item.get("card"), dict) else {}
    if not card.get("set_code"):
        return None
    label = f"{str(card['set_code']).upper()} {card.get('collector_number') or ''}".strip()
    return label + (" foil" if card.get("finish") in ("foil", "etched") else "")


def _group(items: list[dict[str, Any]], key: str, label: str, printings: bool = False) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    seen: set[Any] = set()
    for item in items:
        holder = item.get(key) if isinstance(item.get(key), dict) else {}
        name = _str(holder.get("name"))
        copy = _copy_key(item)
        if not name or (name, copy) in seen:
            continue
        seen.add((name, copy))
        g = groups.setdefault(name, {label: name, "copies": 0})
        g["copies"] += 1
        if printings and (p := _printing(item)):
            g.setdefault("printings", [])
            if p not in g["printings"] and len(g["printings"]) < 4:
                g["printings"].append(p)
    return list(groups.values())


def collection_matches(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Where the user's copies of an unlinked deck card are: free in boxes/binders with this exact printing,
    with another printing, or in other decks. Grouped by container, copies counted once."""
    coll = raw.get("collection")
    matches = coll.get("matches") if isinstance(coll, dict) else None
    if not isinstance(matches, dict):
        return None
    def items(key: str) -> list[dict[str, Any]]:
        value = matches.get(key)
        return [m for m in value if isinstance(m, dict)] if isinstance(value, list) else []

    exact = items("exact")
    exact_keys = {_copy_key(m) for m in exact}
    alt = [m for m in items("all") if _copy_key(m) not in exact_keys]
    out = {"exact": _group(exact, "list", "list"), "alt": _group(alt, "list", "list", printings=True),
           "decks": _group(items("in_deck"), "deck", "deck")}
    return {k: v for k, v in out.items() if v} or None


def _entry(raw: dict[str, Any], board: str) -> Entry:
    quantity = raw.get("quantity")
    try:
        quantity = max(int(quantity), 0)
    except (TypeError, ValueError):
        quantity = 1
    status = collection_status(raw) if board != "binder" else None
    return Entry(**_links(raw, board, quantity),
        status=status,
        matches=collection_matches(raw) if status not in (None, "owned", "proxy") else None,
        card=parse_card(raw),
        board=board,
        quantity=quantity,
        finish=_str(raw.get("finish")),
        condition=_str(raw.get("condition")),
        lang=_str(raw.get("lang")),
        remote_entry_id=raw.get("list_card_id"),
    )


def parse_list_payload(payload: dict[str, Any]) -> Snapshot:
    data = payload.get("list")
    if not isinstance(data, dict) or "id" not in data:
        raise PayloadError("réponse de liste inattendue (clé 'list' absente)")
    entries = [_entry(c, "binder") for c in data.get("cards") or []]
    return Snapshot(
        kind="list",
        remote_user_id=data.get("owner_userid"),
        remote_id=int(data["id"]),
        name=str(data.get("name") or f"Liste {data['id']}"),
        entries=entries,
    )


def _board_cards(board: dict[str, Any]) -> list[tuple[dict[str, Any], bool]]:
    """Return (card, is_commander_group) pairs whether the board is grouped or flat."""
    if board.get("grouped_cards") is not None:
        out = []
        for group in board["grouped_cards"]:
            is_cmd = str(group.get("type", "")).lower() == "commander"
            out.extend((card, is_cmd) for card in group.get("cards") or [])
        return out
    return [(card, False) for card in board.get("cards") or []]


def parse_deck_payload(payload: dict[str, Any]) -> Snapshot:
    deck = payload.get("deck")
    lists = payload.get("lists")
    if not isinstance(deck, dict) or not isinstance(lists, dict) or "id" not in deck:
        raise PayloadError("réponse de deck inattendue (clés 'deck'/'lists' absentes)")

    # Mythic stores the commander as a card id (Scryfall id); accept oracle ids as well.
    commander_ids = {deck.get("commander"), deck.get("partner"),
                     deck.get("commander_card_id"), deck.get("partner_card_id")} - {None}
    entries: list[Entry] = []
    for board_name in DECK_BOARDS:
        board = lists.get(board_name)
        if not isinstance(board, dict):
            continue
        for card, in_cmd_group in _board_cards(board):
            board_label = board_name
            card_ids = {card.get("oracleid"), card.get("scryfallid"), card.get("cardid")}
            if board_name == "main" and (in_cmd_group or card_ids & commander_ids):
                board_label = "commander"
            entries.append(_entry(card, board_label))

    owner = deck.get("owner") if isinstance(deck.get("owner"), dict) else {}
    format_id = deck.get("formatid")
    bracket = _compact_bracket(deck.get("bracket"))
    meta = DeckMeta(
        remote_id=int(deck["id"]),
        name=str(deck.get("name") or f"Deck {deck['id']}"),
        format_id=format_id,
        format_name=KNOWN_FORMATS.get(format_id) if format_id is not None else None,
        colors=_colors(list(deck.get("colors") or "")),
        commander_oracle_id=_str(deck.get("commander")),
        partner_oracle_id=_str(deck.get("partner")),
        companion_oracle_id=_str(deck.get("companion")),
        description=_str(deck.get("description")),
        privacy=_str(deck.get("privacy")),
        bracket=bracket,
        remote_updated_at=_str(deck.get("updated_at")),
        stats=_lean(deck.get("stats")) if isinstance(deck.get("stats"), dict) else None,
        games=_lean((payload.get("games") or [])[:20]) if isinstance(payload.get("games"), list) else None,
    )
    return Snapshot(
        kind="deck",
        remote_user_id=owner.get("id") or deck.get("created_by"),
        remote_id=meta.remote_id,
        name=meta.name,
        entries=entries,
        deck=meta,
    )


def _lean(value: Any, depth: int = 0) -> Any:
    """Drop images and other heavy noise from Mythic game/stat payloads, keep the numbers and names."""
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {k: _lean(v, depth + 1) for k, v in value.items()
                if "image" not in k.lower() and "picture" not in k.lower() and not k.endswith("_uri")
                and v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_lean(v, depth + 1) for v in value[:50]]
    return value


def _compact_bracket(raw: Any) -> dict[str, Any] | None:
    """Keep the bracket level and the cards behind it, drop the image payloads."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {"level": raw.get("user") or raw.get("auto")}
    metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    for key, value in metrics.items():
        if key.endswith("Cards") and isinstance(value, list) and value:
            out[key] = [c.get("name") for c in value if isinstance(c, dict) and c.get("name")]
        elif key.endswith("Count") and value:
            out[key] = value
    if raw.get("reasons"):
        out["reasons"] = raw["reasons"]
    return out


def parse_formats_payload(payload: dict[str, Any]) -> dict[int, str]:
    formats = payload.get("formats") if isinstance(payload, dict) else None
    out: dict[int, str] = {}
    for item in formats or []:
        if isinstance(item, dict) and isinstance(item.get("id"), int) and item.get("name"):
            out[item["id"]] = str(item["name"])
    return out


def dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
