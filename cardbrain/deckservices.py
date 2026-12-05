"""Advanced deck services: goldfish simulation, mana base advice, EDHREC comparison, upgrades, commanders."""

from __future__ import annotations

import asyncio
import random
import re
import statistics
from collections import Counter
from typing import Any

from .analysis import COLORS, Deck, DeckAnalyzer, DeckEntry, ownership, tags_by_oracle
from .db import Database
from .external.edhrec import Edhrec
from .external.http import ExternalError
from .external.scryfall import Scryfall, upsert_oracle_cards

RAMP_TAGS = {"ramp", "mana-rock", "mana-dork", "land-ramp"}
# Frank Karsten's colored-source targets for a 99-card Commander deck (approximation of his 2022 tables):
# (pips of the color, turn you want to cast it) -> sources needed for ~90% consistency.
KARSTEN = {
    (1, 1): 19, (1, 2): 18, (1, 3): 16, (1, 4): 15, (1, 5): 14, (1, 6): 13,
    (2, 2): 30, (2, 3): 28, (2, 4): 26, (2, 5): 24, (2, 6): 23,
    (3, 3): 36, (3, 4): 34, (3, 5): 32, (3, 6): 30,
}


def _front_type(e: DeckEntry) -> str:
    return (e.card.get("type_line") or "").split("//")[0]


def _is_land(e: DeckEntry) -> bool:
    return "Land" in _front_type(e)


def _pips(cost: str | None) -> Counter[str]:
    counts: Counter[str] = Counter()
    for sym in re.findall(r"\{([^}]+)\}", cost or ""):
        for part in sym.split("/"):
            if part in COLORS:
                counts[part] += 1
    return counts


# --- goldfish simulation ------------------------------------------------------------------------

def simulate(deck: Deck, tags: dict[str, set[str]], *, iterations: int = 10000, turns: int = 6,
             on_play: bool = True, seed: int | None = None) -> dict[str, Any]:
    """Monte Carlo goldfish: opening hands, land drops, ramp and casting the commander on curve.

    Simplified rules: London mulligan to 6 cards when the 7 has fewer than 2 or more than 5 lands;
    one land per turn when available; cheap ramp (mana rocks/dorks/ramp spells, MV <= 3) cast as soon as
    affordable gives +1 mana from the next turn; nothing else is cast.
    """
    rng = random.Random(seed)
    library: list[tuple[bool, int, bool]] = []  # (is_land, mv, is_ramp)
    for e in deck.board("main"):
        if not e.card:
            continue
        is_land = _is_land(e)
        mv = int(e.card.get("cmc") or 0)
        is_ramp = (not is_land) and mv <= 3 and bool(tags.get(e.card.get("oracle_id"), set()) & RAMP_TAGS)
        library.extend([(is_land, mv, is_ramp)] * e.quantity)
    if len(library) < 20:
        return {"error": "Deck trop petit pour une simulation."}
    commander_mv = max((int(e.card.get("cmc") or 0) for e in deck.commanders if e.card), default=None)

    land_counts: Counter[int] = Counter()
    mulligans = 0
    hit_drops = [0] * turns
    mana_by_turn = [[] for _ in range(turns)]
    ramp_in_opening = 0
    commander_on_curve = 0
    commander_turns: list[int] = []

    for _ in range(iterations):
        cards = library[:]
        rng.shuffle(cards)
        hand = cards[:7]
        lands_in_hand = sum(1 for c in hand if c[0])
        land_counts[lands_in_hand] += 1
        pos = 7
        if lands_in_hand < 2 or lands_in_hand > 5:
            mulligans += 1
            rng.shuffle(cards)
            hand = cards[:7]
            # bottom the worst card: an extra land if flooded, else the most expensive spell
            lands = [c for c in hand if c[0]]
            spells = sorted((c for c in hand if not c[0]), key=lambda c: c[1])
            if len(lands) > 4:
                lands.pop()
            elif spells:
                spells.pop()
            hand = lands + spells
        if any(c[2] for c in hand):
            ramp_in_opening += 1
        lands_played = 0
        extra_mana = 0
        pending_ramp = 0
        cast_commander_turn = None
        for turn in range(turns):
            if turn > 0 or not on_play:
                hand.append(cards[pos])
                pos += 1
            extra_mana += pending_ramp
            pending_ramp = 0
            land = next((c for c in hand if c[0]), None)
            if land:
                hand.remove(land)
                lands_played += 1
            if lands_played >= turn + 1:
                hit_drops[turn] += 1
            mana = lands_played + extra_mana
            mana_by_turn[turn].append(mana)
            if commander_mv is not None and cast_commander_turn is None and mana >= commander_mv:
                cast_commander_turn = turn + 1
                mana -= commander_mv
            for ramp in sorted((c for c in hand if c[2]), key=lambda c: c[1]):
                if ramp[1] <= mana:
                    mana -= ramp[1]
                    hand.remove(ramp)
                    pending_ramp += 1
        if cast_commander_turn is not None:
            commander_turns.append(cast_commander_turn)
            if commander_mv is not None and cast_commander_turn <= max(commander_mv, 1):
                commander_on_curve += 1

    pct = lambda n: round(100 * n / iterations, 1)  # noqa: E731
    result: dict[str, Any] = {
        "iterations": iterations,
        "on_the_play": on_play,
        "deck_lands": sum(1 for c in library if c[0]),
        "cheap_ramp_cards": sum(1 for c in library if c[2]),
        "opening_hand_lands_pct": {str(k): pct(v) for k, v in sorted(land_counts.items())},
        "mulligan_rate_pct": pct(mulligans),
        "ramp_in_opening_hand_pct": pct(ramp_in_opening),
        "hit_every_land_drop_pct": {f"turn_{t + 1}": pct(n) for t, n in enumerate(hit_drops)},
        "average_mana_by_turn": {f"turn_{t + 1}": round(statistics.mean(v), 2) for t, v in enumerate(mana_by_turn)},
        "rules": "Goldfish simplifié : mulligan si <2 ou >5 terrains, un terrain par tour, ramp ≤ 3 lancé dès que possible.",
    }
    if commander_mv is not None:
        result["commander_mana_value"] = commander_mv
        result["commander_on_curve_pct"] = pct(commander_on_curve)
        if commander_turns:
            result["commander_median_turn"] = statistics.median(commander_turns)
        result["commander_cast_by_turn_pct"] = {
            f"turn_{t}": pct(sum(1 for x in commander_turns if x <= t)) for t in range(1, turns + 1)}
    return result


def sample_hands(deck: Deck, tags: dict[str, set[str]], *, hands: int = 3, next_draws: int = 3,
                 seed: int | None = None) -> dict[str, Any]:
    """Random opening hands + following draws, for mulligan / first-turns coaching."""
    seed = seed if seed is not None else random.randrange(1_000_000)
    rng = random.Random(seed)
    library: list[DeckEntry] = []
    for e in deck.board("main"):
        if e.card:
            library.extend([e] * e.quantity)

    def describe(e: DeckEntry) -> dict[str, Any]:
        roles = sorted(tags.get(e.card.get("oracle_id"), set()) & {
            "ramp", "mana-rock", "mana-dork", "draw", "removal", "board-wipe", "counterspell", "tutor", "protection"})
        return {k: v for k, v in {
            "name": e.name, "name_fr": e.card.get("name_fr"), "mana_cost": e.card.get("mana_cost"),
            "type": "Terrain" if _is_land(e) else _front_type(e).strip(), "roles": roles or None,
        }.items() if v}

    out = []
    for _ in range(hands):
        cards = library[:]
        rng.shuffle(cards)
        hand = cards[:7]
        out.append({
            "hand": [describe(e) for e in hand],
            "lands": sum(1 for e in hand if _is_land(e)),
            "next_draws": [describe(e) for e in cards[7:7 + next_draws]],
        })
    return {"seed": seed, "commander": [e.name for e in deck.commanders], "hands": out}


# --- mana base -------------------------------------------------------------------------------------

def mana_advice(deck: Deck, tags: dict[str, set[str]]) -> dict[str, Any]:
    playable = [e for e in deck.playable if e.card]
    lands = [e for e in playable if _is_land(e)]
    nonland = [e for e in playable if not _is_land(e)]
    total_nonland = sum(e.quantity for e in nonland) or 1
    avg_mv = sum((e.card.get("cmc") or 0) * e.quantity for e in nonland) / total_nonland
    cheap_ramp = sum(e.quantity for e in nonland
                     if (e.card.get("cmc") or 0) <= 3 and tags.get(e.card.get("oracle_id"), set()) & RAMP_TAGS)
    land_count = sum(e.quantity for e in lands)
    # Karsten's regression for 100-card Commander decks (approximate).
    recommended = round(31.42 + 3.13 * avg_mv - 0.28 * cheap_ramp)

    sources: Counter[str] = Counter()
    for e in playable:
        produced = e.card.get("produced_mana") or ""
        counts_as_source = _is_land(e) or bool(tags.get(e.card.get("oracle_id"), set()) & {"mana-rock", "mana-dork"})
        if counts_as_source:
            for ch in set(produced) & set(COLORS):
                sources[ch] += e.quantity

    colors: dict[str, Any] = {}
    for color in COLORS:
        demands = []
        for e in nonland:
            n = _pips(e.card.get("mana_cost"))[color]
            if n:
                turn = max(1, min(6, int(e.card.get("cmc") or 1)))
                demands.append((min(n, 3), turn, e.name))
        if not demands:
            continue
        hardest = max(demands, key=lambda d: KARSTEN.get((d[0], max(d[1], d[0])), 0))
        needed = KARSTEN.get((hardest[0], max(hardest[1], hardest[0])), 0)
        colors[color] = {
            "sources": sources[color], "recommended_sources": needed,
            "most_demanding_card": hardest[2], "pips": hardest[0], "turn": max(hardest[1], hardest[0]),
            "status": "ok" if sources[color] >= needed else "insuffisant",
        }
    return {
        "lands": land_count,
        "recommended_lands": recommended,
        "average_mana_value": round(avg_mv, 2),
        "cheap_ramp": cheap_ramp,
        "land_assessment": ("ok" if abs(land_count - recommended) <= 1 else
                            ("trop peu de terrains" if land_count < recommended else "beaucoup de terrains")),
        "colored_sources": colors,
        "method": "Approximations des tables et de la formule de Frank Karsten pour Commander (99 cartes).",
    }


# --- EDHREC-based services ---------------------------------------------------------------------

class DeckServices:
    def __init__(self, db: Database, analyzer: DeckAnalyzer, edhrec: Edhrec, scryfall: Scryfall):
        self.db = db
        self.analyzer = analyzer
        self.edhrec = edhrec
        self.scryfall = scryfall

    def tags_for(self, deck: Deck) -> dict[str, set[str]]:
        with self.db.tx() as conn:
            return tags_by_oracle(conn, [e.card["oracle_id"] for e in deck.playable if e.card])

    async def _cards_by_name(self, names: list[str]) -> dict[str, dict[str, Any]]:
        """name (lower) -> oracle-level data incl. price and ownership, fetching unknown cards from Scryfall."""
        lowered = {n.lower() for n in names}
        found: dict[str, dict[str, Any]] = {}
        with self.db.tx() as conn:
            for i in range(0, len(names), 400):
                batch = [n.lower() for n in names[i:i + 400]]
                for r in conn.execute(
                    f"SELECT * FROM oracle_cards WHERE lower(name) IN ({', '.join('?' * len(batch))})", batch):
                    found[r["name"].lower()] = dict(r)
        missing = [n for n in names if n.lower() not in found]
        if missing:
            try:
                cards, _ = await self.scryfall.collection([{"name": n} for n in missing])
            except ExternalError:
                cards = []
            with self.db.tx() as conn:
                upsert_oracle_cards(conn, cards)
            for c in cards:
                found[c["name"].lower()] = c
                found[c["name"].split(" // ")[0].lower()] = c
        with self.db.tx() as conn:
            owned = ownership(conn, [c["oracle_id"] for c in found.values() if c.get("oracle_id")])
        for c in found.values():
            qty, locs = owned.get(c.get("oracle_id"), (0, []))
            c["owned"] = qty
            c["locations"] = locs
        return {k: v for k, v in found.items() if k in lowered or v["name"].lower() in lowered}

    async def compare_with_edhrec(self, deck: Deck, theme: str | None = None) -> dict[str, Any]:
        if not deck.commanders:
            return {"error": "Le deck n'a pas de commandant."}
        commander = deck.commanders[0].name
        page = await self.edhrec.commander(commander, theme=theme)
        avg = await self.edhrec.average_deck(commander, theme=theme)
        if not page:
            return {"error": f"Pas de page EDHREC pour {commander}."}
        in_deck = {e.name.lower() for e in deck.playable} | {e.name.split(" // ")[0].lower() for e in deck.playable}
        recos = {}
        for cl in page["lists"]:
            for c in cl["cards"]:
                recos.setdefault(c["name"], {**c, "category": cl["category"]})
        missing = [c for c in recos.values() if c["name"].lower() not in in_deck]
        info = await self._cards_by_name([c["name"] for c in missing[:150]])
        suggestions = []
        for c in sorted(missing, key=lambda c: -((c.get("synergy") or 0) * 2 + (c.get("inclusion") or 0))):
            data = info.get(c["name"].lower(), {})
            suggestions.append({k: v for k, v in {
                "name": c["name"], "name_fr": data.get("name_fr"), "category": c["category"],
                "synergy": c.get("synergy"), "inclusion": c.get("inclusion"),
                "owned": data.get("owned", 0), "price_eur": data.get("price_eur"),
            }.items() if v not in (None, "")})
        known = {n.lower() for n in recos} | {c["name"].lower() for cards in (avg or {}).get("sections", {}).values() for c in cards}
        unusual = [e.name for e in deck.board("main") if e.card and not _is_land(e)
                   and e.name.lower() not in known and e.name.split(" // ")[0].lower() not in known]
        avg_names = {c["name"].lower() for cards in (avg or {}).get("sections", {}).values() for c in cards
                     if c["name"] not in ("Plains", "Island", "Swamp", "Mountain", "Forest")}
        overlap = len(avg_names & in_deck)
        return {
            "commander": commander,
            "edhrec_decks": page.get("decks"),
            "themes": page.get("themes", [])[:10],
            "overlap_with_average_deck": f"{overlap}/{len(avg_names)}" if avg_names else None,
            "suggestions_owned": [s for s in suggestions if s.get("owned")][:25],
            "suggestions_to_buy": [s for s in suggestions if not s.get("owned")][:25],
            "unusual_picks": unusual[:30],
            "note": "unusual_picks = cartes du deck absentes des recommandations EDHREC : choix personnels ou "
                    "candidats à couper.",
        }

    async def suggest_upgrades(self, deck: Deck, budget_eur: float = 20.0, max_changes: int = 10,
                               theme: str | None = None) -> dict[str, Any]:
        cmp = await self.compare_with_edhrec(deck, theme=theme)
        if "error" in cmp:
            return cmp
        free = [dict(s, cost_eur=0) for s in cmp["suggestions_owned"]][:max_changes]
        buys, spent = [], 0.0
        candidates = sorted(
            (s for s in cmp["suggestions_to_buy"] if s.get("price_eur") is not None),
            key=lambda s: -((s.get("synergy") or 0) * 2 + (s.get("inclusion") or 0)) / max(s["price_eur"], 0.25),
        )
        for s in candidates:
            if len(free) + len(buys) >= max_changes:
                break
            if spent + s["price_eur"] <= budget_eur:
                buys.append(s)
                spent += s["price_eur"]
        nonland = [e for e in deck.board("main") if e.card and not _is_land(e)]
        unusual = set(cmp["unusual_picks"])
        cuts = sorted(nonland, key=lambda e: (e.name not in unusual, -(e.card.get("cmc") or 0)))
        return {
            "commander": cmp["commander"],
            "add_from_collection": free,
            "buy": buys,
            "budget_eur": budget_eur,
            "spent_eur": round(spent, 2),
            "cut_candidates": [e.name for e in cuts[: len(free) + len(buys)]],
            "note": "Ajouts triés par synergie EDHREC ; d'abord ce que tu possèdes (gratuit), puis le meilleur "
                    "rapport synergie/prix dans le budget. Les coupes proposées sont les choix les moins joués "
                    "puis les plus chers en mana : à valider selon le plan de jeu.",
        }

    async def suggest_commanders(self, color_identity: str | None = None, limit: int = 15,
                                 scan: int = 40) -> dict[str, Any]:
        """Rank owned legendary creatures by how much of their EDHREC average deck the user owns."""
        from .library import search_library

        query = "is:commander f:commander" + (f" id<={color_identity}" if color_identity else "")
        with self.db.tx() as conn:
            res = search_library(conn, query=query, sort="edhrec", verbose=True, limit=scan)
        results = []
        for cmd in res["cards"]:
            try:
                avg = await self.edhrec.average_deck(cmd["name"])
            except ExternalError:
                continue
            if not avg:
                continue
            names = [c["name"] for cards in avg["sections"].values() for c in cards
                     if c["name"] not in ("Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes")]
            if not names:
                continue
            with self.db.tx() as conn:
                lowered = [n.lower() for n in names]
                owned = {r[0] for r in conn.execute(
                    "SELECT DISTINCT lower(c.name) FROM cards c JOIN entries e ON e.scryfall_id = c.scryfall_id "
                    f"WHERE e.copies_here > 0 AND lower(c.name) IN ({', '.join('?' * len(lowered))})", lowered)}
            results.append({
                "commander": cmd["name"], "name_fr": cmd.get("name_fr"),
                "color_identity": cmd.get("color_identity"), "edhrec_rank": cmd.get("edhrec_rank"),
                "owned_of_average_deck": f"{len(owned)}/{len(names)}",
                "owned_pct": round(100 * len(owned) / len(names), 1),
                "where": [loc["source"] for loc in cmd.get("locations", [])],
            })
            await asyncio.sleep(0)
        results.sort(key=lambda r: -r["owned_pct"])
        return {
            "scanned": len(results),
            "commanders": results[:limit],
            "note": "Part du deck moyen EDHREC (hors terrains de base) que tu possèdes déjà : plus elle est haute, "
                    "plus le deck est montable tout de suite.",
        }
