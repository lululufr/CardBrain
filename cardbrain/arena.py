"""Export a deck for MTG Arena: Arena's import text, with the cards that do not exist on Arena set aside.

A Commander deck becomes a Historic Brawl deck on Arena (100 cards, one commander, Arena card pool). Arena
imports English names; double-faced and adventure cards go by their front face, split cards keep "A // B".
"""

from __future__ import annotations

from typing import Any

from .analysis import Deck
from .external.scryfall import Scryfall

# Layouts Arena names after their front face only.
FRONT_FACE = {"transform", "modal_dfc", "adventure", "flip", "meld", "prepare"}
BRAWL_LABELS = {"banned": "bannie en Brawl", "not_legal": "non légale en Brawl"}


def arena_name(card: dict[str, Any]) -> str:
    faces = card.get("card_faces") or []
    if card.get("layout") in FRONT_FACE and faces and faces[0].get("name"):
        return faces[0]["name"]
    return card["name"]


async def export(scryfall: Scryfall, deck: Deck, include_missing: bool = False) -> dict[str, Any]:
    oracle_ids = [e.card["oracle_id"] for e in deck.entries if e.card and e.card.get("oracle_id")]
    on_arena = await scryfall.arena_cards(oracle_ids)
    sections = {"commander": "Commander", "main": "Deck", "sideboard": "Sideboard"}
    lines: dict[str, list[str]] = {board: [] for board in sections}
    missing, warnings, count = [], [], 0
    for e in deck.entries:
        if e.board not in sections:
            continue  # Arena has no maybeboard
        card = e.card or {}
        info = on_arena.get(card.get("oracle_id") or "")
        label = card.get("name_fr") or e.name
        if info is None:
            missing.append({"name": e.name, "name_fr": card.get("name_fr"), "quantity": e.quantity, "board": e.board})
            if not include_missing:
                continue
        name = info["name"] if info else e.name
        lines[e.board].append(f"{e.quantity} {name}")
        count += e.quantity
        brawl = (info or {}).get("brawl")
        if brawl in BRAWL_LABELS:
            warnings.append(f"{label} : {BRAWL_LABELS[brawl]}")
    blocks = [f"{sections[b]}\n" + "\n".join(lines[b]) for b in sections if lines[b]]
    text = "\n\n".join(blocks)
    commander_deck = bool(deck.commanders)
    missing_count = sum(m["quantity"] for m in missing)
    notes = []
    if commander_deck:
        notes.append("Sur Arena, un deck Commander se joue en Brawl historique (100 cartes, cartes d'Arena "
                     "uniquement). Import : Decks → Importer, le texte est lu depuis le presse-papiers.")
    if missing and not include_missing:
        notes.append(f"{missing_count} carte(s) absente(s) d'Arena retirée(s) de la liste : remplace-les pour "
                     f"revenir à {count + missing_count} cartes.")
    return {
        "text": text,
        "count": count,
        "missing": missing,
        "missing_count": missing_count,
        "warnings": warnings,
        "format": "Brawl historique" if commander_deck else None,
        "notes": notes,
    }
