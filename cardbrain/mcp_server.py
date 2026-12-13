"""The public side: MCP tools + OAuth endpoints, served as one Starlette app."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.routes import create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount

from . import alerts, arena, collection, deckservices, drafts, library, prices, versions
from .app_api import build_app_api
from .webapp import build_webapp
from .analysis import ownership, tags_by_oracle
from .external.http import ExternalError
from .external.scryfall import TAGS, upsert_oracle_cards
from .query import QueryError
from .ratelimit import RateLimitMiddleware
from .mythic.writer import MythicError
from .security import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE
from .services import Services

INSTRUCTIONS = """\
CardBrain gives you the user's Magic: The Gathering collection (synced from Mythic Tools) plus deckbuilding
tools backed by Scryfall, Commander Spellbook and EDHREC. The user plays mostly Commander and writes in French.

Library: every card found in the synced Mythic Tools decks and binders. Mythic Tools is the source of truth for
what the user owns: a copy is owned when it is in a box/binder, or in a deck that Mythic links to the collection.
A deck card NOT linked to the collection (proxy, planned, borrowed…) is not owned, whatever the deck says; a binder
copy taken by a deck is counted once, in that deck. Every count (quantity, owned, free, value, stats) follows this
rule. Each result says how many copies the user owns and where they are (binder, or deck + board, `from` = the
binder it came from), so you can say which deck to pull a card from; `planned_in` lists deck slots that are not
owned. Never contradict Mythic: if the user says they own a card Mythic does not count, tell them to add it to
their collection (or link the deck) in Mythic Tools, then trigger_sync.

Searching (never read the whole library card by card):
- search_library takes Scryfall syntax over the OWNED cards (a search on deck:/board: also lists the deck's
  cards that are not owned, with quantity 0): `otag:removal id<=ur f:commander`,
  `o:"whenever you cast" t:creature mv<=3`, `(otag:ramp or otag:mana-rock) -t:land order:edhrec`,
  `kw:flying pow>=4`, `is:commander`, `in:binder qty>=2`, `deck:Jace board:main`.
- otag: uses Scryfall Tagger functional tags (ramp, draw, removal, board-wipe, counterspell, tutor,
  reanimate, sac-outlet, protection, …). It is the fastest way to find "a card that does X".
- scryfall_search searches ALL of Magic (full Scryfall syntax, incl. otag:) and marks what the user owns:
  use it for upgrades / shopping lists.

Building a deck:
1. edhrec_commander (themes, high-synergy cards, already annotated with ownership) and/or edhrec_average_deck
   for a baseline; library_stats for the big picture.
2. search_library by role within the commander's color identity (id<=XY f:commander otag:...).
3. find_combos with use_library=true to discover combos the user can already assemble or is one card away from.
4. analyze_deck on your final list: legality, curve, roles vs. typical Commander ranges, mana sources,
   official bracket estimate (game changers, MLD, extra turns, 2-card combos), combos, price of missing cards.
Prefer cards the user owns; when suggesting purchases, give prices.

More deck services: simulate_deck (goldfish odds + mana base advice), sample_hands (coach mulligans and
first turns), compare_with_edhrec, suggest_upgrades (owned swaps first, then purchases within a budget),
suggest_commanders (which commanders the collection already supports best).
Always save_draft the decks you build: the user sees them in the CardBrain app and can practice with them.
Writing to Mythic Tools: mythic_create_deck turns a draft into a real Mythic deck, mythic_add_cards adds cards to
an existing deck, mythic_update_deck changes a deck to match an edited draft, in place (removals included): the
deck CardBrain created from that draft, or any deck of the account given as `deck` (to change a deck the user
built: get_deck, save_draft with the edited list, then mythic_update_deck with deck=...). Cards that stay keep their
collection link, removed ones go back to their box/binder, new ones are taken from free binder copies; the deck
keeps its link and games. Only a commander change needs recreate=true (delete + recreate, ask the user first).
mythic_delete_deck deletes any deck of the account (synced name, or a Mythic URL). For a deck CardBrain did not
create, deleting or recreating it needs deck_name = its exact name (given by the preview), on top of confirm=true. Every write needs the user's go-ahead: call with confirm=false, show the
preview, and only call again with confirm=true after the user says yes. mythic_status tells whether the Mythic
session is connected.
Deck versions: every change made through CardBrain is the deck's next version (v4 → v5), and the deck is renamed in
Mythic to carry it ("Eirdu v5"); a change the user makes by hand in Mythic is a sub-version (v5.1). With
confirm=true, pass `request` (the user's own words) and `summary` (one line, French): deck_history shows them later,
so the user knows what was done and why. deck_history also gives an old version's list, to go back to it.
The collection is physical: a card put in a deck leaves its binder. New and updated decks take their cards from
free copies in the user's boxes/binders (Mythic "collection status"). A card already in another deck is only
taken from it when the user asks: the previews list those cards in `from_other_decks` (offer it), then
take_from_decks=true on mythic_create_deck / mythic_add_cards, or mythic_take_from_decks for an existing deck.
The other deck keeps the card marked unowned, so it shows in that deck's shopping list. Otherwise such a card is
to buy (shopping_list gives the list with prices, ready for Cardmarket). Deleting a deck, or removing
a card from it, puts the card back in the box/binder it came from. mythic_link_collection does the same linking for an
existing deck. mythic_discover finds every deck and binder of the account (private ones too) so the user never
has to paste links.

MTG Arena: arena_export gives Arena's import text for a deck/draft and lists cards missing from Arena.
Mythic collection markers: every card of a synced deck carries the marker Mythic shows on it (get_deck: field
`collection`, plus a per-deck summary): owned (taken from the collection; from = its box/binder), proxy,
exact_match (a free copy of that printing sits in a binder), alt_version (a free copy of another printing),
in_deck_only (all the user's copies are in other decks) or none (not owned). deck_collection_status gives the
detail card by card (which binder, which printing, which other deck) and, without `deck`, the counts for every deck.
Act on them: exact_match / alt_version → mythic_link_collection; in_deck_only → mythic_take_from_decks (only
when the user asks); none → shopping_list. Markers are known only when the last sync used the Mythic session.
Collection management: shopping_list = what to buy for a deck (other decks' copies count as to buy);
plan_deck_build tells where to take each card (binders, other decks, to buy);
card_availability shows free vs. committed copies; deck_changes / collection_changes show what changed in
Mythic Tools between syncs; deck_game_stats gives wins/losses recorded in Mythic.
Wishlist: wishlist_add the cards you recommend buying (with a target price when relevant): the user is notified
on their phone when the price is reached; price_alerts lists recent price notifications.

Prices: price_report gives the library value over time, gainers/losers and valuable cards sitting in binders
(daily Cardmarket snapshots, history starts when tracking began); price_history gives one card's curve.
Names: results carry name_fr (French name) when known; answer with French card names when the user does. Data is as fresh as the last sync;
call trigger_sync if the user just changed something in Mythic Tools (trigger_sync deck=<name> when it is one deck or
binder: seconds instead of minutes).
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
READ_ONLY_EXTERNAL = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
TAG_LIST = ", ".join(TAGS)


def _err(exc: Exception) -> dict[str, Any]:
    return {"error": str(exc)}


def build_public_app(svc: Services) -> Starlette:
    settings, db = svc.settings, svc.db
    server = MCPServer(
        name="CardBrain",
        instructions=INSTRUCTIONS,
        auth_server_provider=svc.provider,
        auth=AuthSettings(
            issuer_url=settings.public_base_url,
            resource_server_url=settings.mcp_url,
            validate_token_resource=True,
            required_scopes=[SCOPE_READ],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=ALL_SCOPES, default_scopes=ALL_SCOPES
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )

    async def q(fn, *args, **kwargs) -> Any:
        def run():
            with db.tx() as conn:
                return fn(conn, *args, **kwargs)
        return await asyncio.to_thread(run)

    async def annotate(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add owned quantity/locations and functional tags to Scryfall-normalized cards."""
        ids = [c["oracle_id"] for c in cards if c.get("oracle_id")]

        def run():
            with db.tx() as conn:
                upsert_oracle_cards(conn, cards)
                return ownership(conn, ids), tags_by_oracle(conn, ids)
        owned, tags = await asyncio.to_thread(run)
        out = []
        for c in cards:
            qty, locs = owned.get(c.get("oracle_id"), (0, []))
            out.append({k: v for k, v in {
                "name": c["name"], "mana_cost": c["mana_cost"], "cmc": c["cmc"], "type_line": c["type_line"],
                "oracle_text": c["oracle_text"], "power": c["power"], "toughness": c["toughness"],
                "color_identity": c["color_identity"] or "C", "keywords": c["keywords"] or None,
                "tags": sorted(tags.get(c.get("oracle_id"), [])) or None, "edhrec_rank": c["edhrec_rank"],
                "price_eur": c["price_eur"], "game_changer": c["game_changer"] or None,
                "owned": qty, "locations": locs or None,
            }.items() if v is not None})
        return out

    async def owned_names(names: list[str]) -> dict[str, int]:
        def run():
            with db.tx() as conn:
                result: dict[str, int] = {}
                lowered = sorted({n.lower() for n in names if n})
                for i in range(0, len(lowered), 400):
                    batch = lowered[i:i + 400]
                    marks = ", ".join("?" * len(batch))
                    for r in conn.execute(
                        "SELECT lower(c.name) AS n, lower(substr(c.name, 1, instr(c.name || ' //', ' //') - 1)) AS f, "
                        f"SUM(e.copies_here) AS qty FROM cards c JOIN entries e ON e.scryfall_id = c.scryfall_id "
                        f"WHERE e.copies_here > 0 AND (lower(c.name) IN ({marks}) OR "
                        f"lower(substr(c.name, 1, instr(c.name || ' //', ' //') - 1)) IN ({marks})) GROUP BY c.name",
                        batch + batch,
                    ):
                        result[r["n"]] = result.get(r["n"], 0) + r["qty"]
                        if r["f"] != r["n"]:  # double-faced: also answer to the front face name
                            result[r["f"]] = result.get(r["f"], 0) + r["qty"]
                return result
        return await asyncio.to_thread(run)

    # --- library -----------------------------------------------------------------------------------

    @server.tool(annotations=READ_ONLY)
    async def library_stats() -> dict[str, Any]:
        """Overview of the user's library: unique cards, copies, value, breakdown by color identity, card type
        and functional role (tags), number of synced sources, last sync and Scryfall data status."""
        stats = await q(library.library_stats)
        stats["by_role"] = await q(library.role_counts)
        stats["scryfall_data"] = await asyncio.to_thread(svc.enricher.status)
        return stats

    @server.tool(annotations=READ_ONLY)
    async def list_sources() -> dict[str, Any]:
        """List the synced Mythic Tools decks and collection lists (binders) with format, commander,
        colors, card count and sync status."""
        return {"sources": await q(library.list_sources)}

    @server.tool(annotations=READ_ONLY)
    async def search_library(
        query: Annotated[str | None, Field(description=(
            "Scryfall syntax over owned cards. Keys: name / !\"exact\", o: (rules text, /regex/, ~ = card name), "
            "t:, c:, id: (id<=ur = fits a UR commander), m:, mv/cmc, pow, tou, loy, r:, f:/legal:, banned:, "
            "kw:, otag: (functional tag), is: (commander, gamechanger, permanent, spell, historic, multicolor, "
            "colorless, vanilla, foil, partner, mld, extraturn, dfc, creature…), produces:, s:, lang:, "
            "edhrec<N, eur<N, qty>=N, deck:<name>, board:<commander|main|sideboard|maybeboard|binder>, "
            "in:deck|binder, order:<name|cmc|edhrec|eur|qty|power|rarity>, direction:desc. "
            "Boolean: implicit AND, `or`, `-` negation, parentheses. Tags: " + TAG_LIST))] = None,
        text: Annotated[str | None, Field(description="Loose full-text search (EN + FR, accents ignored) when you don't know the exact wording")] = None,
        exclude_decks: Annotated[bool, Field(description="Only count copies sitting in binders/lists, not ones already in decks")] = False,
        sort: Annotated[str | None, Field(description="name, cmc, edhrec (popularity), eur (price), qty, power, rarity")] = None,
        verbose: Annotated[bool, Field(description="False = only name, cost, type and quantity (to scan big result sets cheaply)")] = True,
        limit: Annotated[int, Field(ge=1, le=500)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> dict[str, Any]:
        """Search the cards the user OWNS. One entry per card (all printings merged) with rules text, tags,
        keywords, EDHREC rank, price, total quantity and where each copy is. Paginate with offset."""
        try:
            return await q(library.search_library, query=query, text=text, exclude_decks=exclude_decks,
                           sort=sort, verbose=verbose, limit=limit, offset=offset)
        except QueryError as exc:
            return _err(exc)

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def get_card(
        card: Annotated[str, Field(description="Card name (English or French), Scryfall id or oracle id")],
    ) -> dict[str, Any]:
        """Full details of a card: rules text (EN + FR when owned), faces, legalities, tags, EDHREC rank, price,
        and every owned printing with its location. Works for cards the user does not own too (owned=0)."""
        result = await q(library.get_card, card)
        if result and not result.get("ambiguous"):
            tags = await q(lambda conn: tags_by_oracle(conn, [result.get("oracle_id")]))
            result["tags"] = sorted(tags.get(result.get("oracle_id"), [])) or None
            return {k: v for k, v in result.items() if v is not None}
        if result:
            return result
        try:
            found = await svc.scryfall.named(card)
        except ExternalError as exc:
            return _err(exc)
        if not found:
            return {"found": False, "message": f"Carte introuvable : {card}"}
        annotated = (await annotate([found]))[0]
        annotated["legalities"] = {k: v for k, v in found["legalities"].items() if v != "not_legal"}
        annotated["scryfall_uri"] = found.get("scryfall_uri")
        return annotated

    @server.tool(annotations=READ_ONLY)
    async def get_deck(
        deck: Annotated[str, Field(description="Source id, Mythic id or name of a deck or list (see list_sources)")],
    ) -> dict[str, Any]:
        """Full contents of a synced deck or binder, grouped by board (commander/main/sideboard/maybeboard)
        and card type, with counts, value and deck metadata (format, commander, Mythic bracket). Deck cards carry
        their Mythic collection marker (`collection`: owned, proxy, exact_match, alt_version, in_deck_only, none),
        summed up in `collection_status`; deck_collection_status says where the copies are."""
        result = await q(library.get_source_contents, deck)
        return result or {"found": False, "message": f"Aucun deck ou liste ne correspond à '{deck}'."}

    @server.tool(annotations=READ_ONLY)
    async def deck_collection_status(
        deck: Annotated[str | None, Field(description="Synced deck name/id. Omit for an overview of every deck")] = None,
        statuses: Annotated[list[Literal["owned", "proxy", "exact_match", "alt_version", "in_deck_only", "none"]] | None,
                            Field(description="Only list cards with these markers (the summary still counts all)")] = None,
    ) -> dict[str, Any]:
        """Mythic Tools collection markers of a deck's cards, as shown on the deck page: owned (taken from the
        collection, with the box/binder it came from), proxy, exact_match (a free copy of the same printing is in
        a box/binder), alt_version (a free copy of another printing), in_deck_only (every copy is in other decks,
        named), none (not owned, with price). Says which tool acts on each group. Without `deck`: how many copies
        of each deck have each marker."""
        result = await q(collection.deck_collection_status, deck, statuses)
        return result or {"found": False, "message": f"Aucun deck synchronisé ne correspond à '{deck}' (list_sources)."}

    @server.tool(annotations=READ_ONLY)
    async def check_cards(
        decklist: Annotated[str, Field(description="One card per line, optionally prefixed by a quantity ('1 Sol Ring', '2x Island'). Set codes in parentheses are ignored")],
    ) -> dict[str, Any]:
        """Quick ownership check of a list of cards: owned (and where), missing, ambiguous names."""
        return await q(library.check_cards, decklist.splitlines())

    # --- deck analysis -------------------------------------------------------------------------------

    async def load_deck(deck: str | None, decklist: str | None, commander: str | None, fmt: str,
                        draft_id: int | None = None):
        if draft_id is not None:
            draft = await q(drafts.get, draft_id)
            if not draft:
                return None
            return await svc.analyzer.from_text(draft["decklist"], commander=commander or draft["commander"], fmt=fmt)
        if decklist:
            return await svc.analyzer.from_text(decklist, commander=commander, fmt=fmt)
        if deck:
            return await svc.analyzer.from_source(deck)
        return None

    DECK_HELP = "Indique `deck` (deck synchronisé), `draft_id` (brouillon) ou `decklist` (+ `commander`)."

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def analyze_deck(
        deck: Annotated[str | None, Field(description="A synced deck (name or id from list_sources)")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text (one card per line, '1 Sol Ring'; 'Commander' / 'Sideboard' / 'Maybeboard' header lines or '*CMDR*' markers allowed)")] = None,
        commander: Annotated[str | None, Field(description="Commander name for a decklist ('A + B' for partners)")] = None,
        format: Annotated[str, Field(description="commander (default), brawl, duel, oathbreaker, modern…")] = "commander",
        include_combos: Annotated[bool, Field(description="Query Commander Spellbook for combos (slower)")] = True,
        draft_id: Annotated[int | None, Field(description="Or a saved draft id (see list_drafts)")] = None,
    ) -> dict[str, Any]:
        """Complete analysis of a deck: legality issues, card types, mana curve and average MV, color pips vs.
        mana sources, functional roles (ramp, draw, removal, wipes, tutors…) against typical Commander ranges,
        official Commander bracket estimate with reasons (game changers, mass land denial, extra turns, 2-card
        combos via Commander Spellbook), combos present / one card away, deck value, owned vs. missing cards
        with prices, and cards that are currently in other decks."""
        loaded = await load_deck(deck, decklist, commander, format, draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        result = await svc.analyzer.analyze(loaded, combos=include_combos)
        result["mana_base"] = deckservices.mana_advice(loaded, svc.decks.tags_for(loaded))
        return result

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def find_combos(
        commander: Annotated[str | None, Field(description="Commander name(s), 'A + B' for partners")] = None,
        deck: Annotated[str | None, Field(description="A synced deck to scan")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        use_library: Annotated[bool, Field(description="Scan the whole owned library (within the commander's color identity) instead of a deck")] = False,
        limit: Annotated[int, Field(ge=1, le=50)] = 15,
    ) -> dict[str, Any]:
        """Commander Spellbook combos: combos fully present, and combos one card away (with whether the user owns
        the missing piece, sorted so owned pieces come first). With use_library=true, finds every combo the
        user can assemble from their collection for that commander."""
        commanders = [c.strip() for c in (commander or "").split("+") if c.strip()]
        if use_library:
            if not commanders:
                return {"error": "use_library demande un commandant (pour l'identité couleur)."}
            cmd_deck = await svc.analyzer.from_text("", commander=commander)
            identity = "".join(sorted({ch for e in cmd_deck.commanders if e.card for ch in e.card.get("color_identity") or ""}))
            query = f"id<={identity or 'c'} f:commander"
            res = await q(library.search_library, query=query, verbose=False, limit=500)
            names = [c["name"] for c in res["cards"]]
            if res["total"] > 500:
                more = await q(library.search_library, query=query, verbose=False, limit=500, offset=500)
                names += [c["name"] for c in more["cards"]]
            names = [n for n in names if n.lower() not in {c.lower() for c in commanders}]
            result = await svc.analyzer.combos(commanders, names, limit=limit)
            result["scanned_cards"] = len(names)
            return result
        loaded = await load_deck(deck, decklist, commander, "commander")
        if loaded is None:
            return {"error": "Indique `deck`, `decklist`, ou `commander` avec use_library=true."}
        return await svc.analyzer.combos([e.name for e in loaded.commanders],
                                         [e.name for e in loaded.board("main") if e.card], limit=limit)

    @server.tool(annotations=READ_ONLY)
    async def simulate_deck(
        deck: Annotated[str | None, Field(description="A synced deck")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
        iterations: Annotated[int, Field(ge=500, le=50000)] = 10000,
        on_the_play: bool = True,
    ) -> dict[str, Any]:
        """Monte Carlo goldfish of the deck: lands in opening hands, mulligan rate, ramp in the opening hand,
        chance to hit every land drop, average mana by turn, and when the commander comes down. Plus mana base
        advice (recommended land count and colored sources, Karsten-style). Use it to tune lands and ramp."""
        loaded = await load_deck(deck, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        tags = svc.decks.tags_for(loaded)
        sim = await asyncio.to_thread(deckservices.simulate, loaded, tags, iterations=iterations, on_play=on_the_play)
        return {"simulation": sim, "mana_base": deckservices.mana_advice(loaded, tags)}

    @server.tool(annotations=READ_ONLY)
    async def sample_hands(
        deck: Annotated[str | None, Field(description="A synced deck")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
        hands: Annotated[int, Field(ge=1, le=10)] = 3,
        next_draws: Annotated[int, Field(ge=0, le=10)] = 3,
        seed: Annotated[int | None, Field(description="Same seed = same hands (to discuss them again)")] = None,
    ) -> dict[str, Any]:
        """Deal random opening hands (7 cards) plus the next draws, with French names, costs and roles. Use it to
        coach the user: keep or mulligan, what to play on turns 1-3, how the deck wants to start."""
        loaded = await load_deck(deck, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        tags = svc.decks.tags_for(loaded)
        return deckservices.sample_hands(loaded, tags, hands=hands, next_draws=next_draws, seed=seed)

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def compare_with_edhrec(
        deck: Annotated[str | None, Field(description="A synced deck")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
        theme: Annotated[str | None, Field(description="EDHREC theme slug to compare against")] = None,
    ) -> dict[str, Any]:
        """Compare a deck with EDHREC data for its commander: overlap with the average deck, high-synergy cards
        missing from the deck split into owned (free upgrades) and to buy (with price), and the deck's unusual
        picks (cards EDHREC never suggests: personal choices or cut candidates)."""
        loaded = await load_deck(deck, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        try:
            return await svc.decks.compare_with_edhrec(loaded, theme=theme)
        except ExternalError as exc:
            return _err(exc)

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def suggest_upgrades(
        deck: Annotated[str | None, Field(description="A synced deck")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
        budget_eur: Annotated[float, Field(ge=0, le=5000)] = 20.0,
        max_changes: Annotated[int, Field(ge=1, le=40)] = 10,
        theme: Annotated[str | None, Field(description="EDHREC theme slug")] = None,
    ) -> dict[str, Any]:
        """Upgrade plan: free swaps from the user's collection first, then the best synergy-per-euro purchases
        within the budget, and matching cut candidates."""
        loaded = await load_deck(deck, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        try:
            return await svc.decks.suggest_upgrades(loaded, budget_eur=budget_eur, max_changes=max_changes,
                                                    theme=theme)
        except ExternalError as exc:
            return _err(exc)

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def suggest_commanders(
        color_identity: Annotated[str | None, Field(description="Restrict to commanders within these colors, e.g. 'UR'")] = None,
        limit: Annotated[int, Field(ge=1, le=40)] = 15,
        scan: Annotated[int, Field(ge=5, le=80, description="How many owned commanders to check (EDHREC, cached 24 h)")] = 40,
    ) -> dict[str, Any]:
        """Which commanders the user already owns are the most buildable from their collection: share of the
        EDHREC average deck they own. Great starting point for 'build me a new deck with what I have'."""
        return await svc.decks.suggest_commanders(color_identity=color_identity, limit=limit, scan=scan)

    # --- drafts --------------------------------------------------------------------------------------

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False, openWorldHint=False))
    async def save_draft(
        name: Annotated[str, Field(description="Deck name")],
        decklist: Annotated[str, Field(description="Full decklist, one '1 Card Name' per line, with a 'Commander' section")],
        commander: Annotated[str | None, Field(description="Commander name(s), 'A + B' for partners")] = None,
        notes: Annotated[str | None, Field(description="Game plan, key cards, mulligan advice, purchases (in French)")] = None,
        draft_id: Annotated[int | None, Field(description="Update this draft instead of creating one (old version kept)")] = None,
    ) -> dict[str, Any]:
        """Save a deck you built for the user as a CardBrain draft (shown in the web app with a copy button to
        import it in Mythic Tools, and playable in the practice mode). Save every deck you propose.
        Mythic Tools is the source of truth: a deck that is in Mythic has ONE draft (list_drafts: in_mythic), kept
        in step with Mythic; to change that deck, update that draft (draft_id), never a new one. A deck the user
        does not want in Mythic is not kept: delete its draft when they drop it."""
        try:
            return await q(drafts.save, name=name, decklist=decklist, commander=commander, notes=notes,
                           draft_id=draft_id)
        except ValueError as exc:
            return _err(exc)

    @server.tool(annotations=READ_ONLY)
    async def list_drafts() -> dict[str, Any]:
        """Drafts (id, name, commander, size, last update, in_mythic = the Mythic deck it is the working copy of,
        or null for a deck not created in Mythic yet). Mythic Tools is the source of truth: for a deck in Mythic,
        read the deck itself (get_deck) and change it through its draft."""
        return {"drafts": await q(drafts.list_all)}

    @server.tool(annotations=READ_ONLY)
    async def get_draft(draft_id: int) -> dict[str, Any]:
        """Full decklist and notes of a saved draft."""
        result = await q(drafts.get, draft_id)
        return result or {"found": False}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def delete_draft(draft_id: int) -> dict[str, Any]:
        """Delete a saved draft (only when the user asks)."""
        return {"deleted": await q(drafts.delete, draft_id)}

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def shopping_list(
        deck: Annotated[str | None, Field(description="A synced deck")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
        include_basics: bool = False,
    ) -> dict[str, Any]:
        """Cards to buy to build a deck, with prices and total, ready to paste into Cardmarket. Only free copies in
        binders/boxes count as owned: a card sitting in another deck is to buy (the user never moves cards
        between decks)."""
        loaded = await load_deck(deck, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        return await q(collection.shopping_list, loaded, include_basics)

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def arena_export(
        deck: Annotated[str | None, Field(description="A synced deck")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
        include_missing: Annotated[bool, Field(description="Keep cards that are not on Arena in the text")] = False,
    ) -> dict[str, Any]:
        """Import text for MTG Arena (Decks → Import), checked against Scryfall: cards that do not exist on Arena
        are set aside in `missing` (suggest Arena replacements, e.g. with scryfall_search 'game:arena ...'),
        Historic Brawl bans are in `warnings`. A Commander deck is played as Historic Brawl on Arena. Give the
        user the text in a code block so they can copy it."""
        loaded = await load_deck(deck, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": DECK_HELP}
        try:
            return await arena.export(svc.scryfall, loaded, include_missing)
        except ExternalError as exc:
            return {"error": f"Scryfall injoignable : {exc}"}

    # --- writing to Mythic Tools ----------------------------------------------------------------------

    def can_write() -> bool:
        token = get_access_token()
        return token is None or SCOPE_WRITE in (token.scopes or [])

    NO_WRITE = {"error": "Ce connecteur n'a que la permission de lecture. Dans claude.ai, reconnecte le connecteur "
                         "CardBrain et coche « Créer et modifier des decks dans Mythic Tools » sur la page "
                         "d'autorisation."}

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def mythic_status() -> dict[str, Any]:
        """Whether CardBrain is connected to the user's Mythic Tools account (needed to create or change decks),
        and the latest changes CardBrain made there."""
        try:
            status = await svc.mythic.writer.status()
        except MythicError as exc:
            status = {"connected": False, "message": str(exc)}
        return {**status, "can_write": can_write(), "recent_changes": svc.mythic.journal(10)}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                             openWorldHint=True))
    async def mythic_create_deck(
        draft_id: Annotated[int, Field(description="Saved draft to create in Mythic Tools (see save_draft)")],
        privacy: Annotated[str, Field(description="unlisted (default: link only, lets CardBrain sync it), private or public")] = "unlisted",
        take_from_decks: Annotated[bool, Field(description="Also take cards from the user's other decks (see from_other_decks in the preview). Only when the user asked")] = False,
        confirm: Annotated[bool, Field(description="False = preview only. Set True only after the user approved the preview")] = False,
        request: Annotated[str | None, Field(description="With confirm=true: what the user asked, in their own words (short). Kept in the deck's history")] = None,
        summary: Annotated[str | None, Field(description="With confirm=true: one line saying what this change does, in French (e.g. « 2 removal en trop → 2 terrains de pioche »). Kept in the deck's history")] = None,
    ) -> dict[str, Any]:
        """Create a draft as a real deck in the user's Mythic Tools account (commander, main deck, sideboard and
        maybeboard). First call with confirm=false and show the preview to the user; call again with
        confirm=true only once they agree. The new deck is then synced into CardBrain."""
        if privacy not in ("unlisted", "private", "public"):
            return {"error": "privacy : unlisted, private ou public"}
        try:
            if not confirm:
                return {"preview": await svc.mythic.preview_draft(draft_id, privacy, take_from_decks),
                        "next": "Montre cet aperçu à l'utilisateur et rappelle l'outil avec confirm=true s'il valide."}
            if not can_write():
                return NO_WRITE
            return {"done": await svc.mythic.push_draft(draft_id, privacy, take_from_decks, request=request,
                                                        summary=summary)}
        except MythicError as exc:
            return _err(exc)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                             openWorldHint=True))
    async def mythic_add_cards(
        deck: Annotated[str, Field(description="Synced deck name/id, or a Mythic Tools deck URL")],
        decklist: Annotated[str, Field(description="Cards to add, one '1 Card Name' per line; 'Sideboard' / 'Maybeboard' lines switch board")],
        take_from_decks: Annotated[bool, Field(description="Also take them from the user's other decks (see from_other_decks in the preview). Only when the user asked")] = False,
        confirm: Annotated[bool, Field(description="False = preview only. True only after the user approved")] = False,
        request: Annotated[str | None, Field(description="With confirm=true: what the user asked, in their own words (short). Kept in the deck's history")] = None,
        summary: Annotated[str | None, Field(description="With confirm=true: one line saying what this change does, in French (e.g. « 2 removal en trop → 2 terrains de pioche »). Kept in the deck's history")] = None,
    ) -> dict[str, Any]:
        """Add cards to an existing deck in Mythic Tools (main deck, sideboard or maybeboard), taken from free
        copies in the user's binders when there are some. Preview first (confirm=false), then confirm=true once
        the user agrees. To remove cards from a deck CardBrain created, edit its draft and use
        mythic_update_deck."""
        try:
            if not confirm:
                return {"preview": await svc.mythic.preview_add(deck, decklist, take_from_decks),
                        "next": "Montre cet aperçu à l'utilisateur et rappelle l'outil avec confirm=true s'il valide."}
            if not can_write():
                return NO_WRITE
            return {"done": await svc.mythic.add_cards(deck, decklist, take_from_decks, request=request,
                                                       summary=summary)}
        except MythicError as exc:
            return _err(exc)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False,
                                             openWorldHint=True))
    async def mythic_update_deck(
        draft_id: Annotated[int, Field(description="Draft holding the new content (save_draft)")],
        deck: Annotated[str | None, Field(description="Mythic deck to replace (synced name/id or URL). Default: the deck CardBrain created from this draft")] = None,
        deck_name: Annotated[str | None, Field(description="Exact name of that deck, required with recreate=true when CardBrain did not create it (see the preview)")] = None,
        recreate: Annotated[bool, Field(description="Only to change the commander: delete the deck and recreate it (its link and games are lost). Only after the user agreed")] = False,
        confirm: Annotated[bool, Field(description="False = preview (cards added/removed). True only after the user approved")] = False,
        request: Annotated[str | None, Field(description="With confirm=true: what the user asked, in their own words (short). Kept in the deck's history")] = None,
        summary: Annotated[str | None, Field(description="With confirm=true: one line saying what this change does, in French (e.g. « 2 removal en trop → 2 terrains de pioche »). Kept in the deck's history")] = None,
    ) -> dict[str, Any]:
        """Change a Mythic Tools deck to match a draft, removals included, in place: removed cards go back to the
        box/binder they came from, new cards are imported and taken from free binder copies, the other cards keep
        their collection link, and the deck keeps its link and recorded games. The deck is read again from Mythic
        first; if it changed since the preview, nothing is done and the new changes are returned (show them again).
        A commander change cannot be made in place: the preview says so, then recreate=true. Works on any deck of
        the account. Each change is a new version of the deck (preview: version now → next, and rename_to: the deck
        is renamed in Mythic to carry it, e.g. "Eirdu v5"); pass the user's request and a one-line summary with
        confirm=true, they are kept in deck_history."""
        try:
            if not confirm:
                return {"preview": await svc.mythic.preview_update(draft_id, deck=deck, recreate=recreate),
                        "next": "Montre les ajouts/retraits à l'utilisateur et rappelle l'outil avec confirm=true s'il valide."}
            if not can_write():
                return NO_WRITE
            return {"done": await svc.mythic.update_deck(draft_id, deck=deck, deck_name=deck_name, recreate=recreate,
                                                         request=request, summary=summary)}
        except MythicError as exc:
            return _err(exc)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
    async def mythic_link_collection(
        deck: Annotated[str, Field(description="Synced deck name/id, or a Mythic Tools deck URL")],
        confirm: Annotated[bool, Field(description="False = explain only. True after the user agreed")] = False,
    ) -> dict[str, Any]:
        """Take the cards of an existing deck from the user's collection in Mythic (deck menu → Collection Status
        → apply actions based on collection): every card of the deck (sideboard included) not taken yet takes a
        free copy from a box/binder (same printing first, else another), which leaves the binder for this deck.
        Cards with no free copy stay unowned (to buy); copies in other decks are never taken here."""
        if not confirm:
            return {"preview": {"action": "link_collection", "deck": deck,
                                "effect": "Les cartes du deck non reliées sont prises dans les classeurs (exemplaires libres, "
                                          "n'importe quelle impression). Les cartes des autres decks ne bougent pas."}}
        if not can_write():
            return NO_WRITE
        try:
            return {"done": await svc.mythic.link_collection(deck)}
        except MythicError as exc:
            return _err(exc)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
    async def mythic_take_from_decks(
        deck: Annotated[str, Field(description="Synced deck name/id, or a Mythic Tools deck URL: the deck that receives the cards")],
        cards: Annotated[list[str] | None, Field(description="Only these card names (default: every card of the deck not taken from the collection yet)")] = None,
        confirm: Annotated[bool, Field(description="False = preview (which card comes from which deck). True only after the user approved")] = False,
    ) -> dict[str, Any]:
        """Take cards of a deck from the user's OTHER decks (Mythic "Take from another deck"): each card not yet
        taken from the collection gets the copy sitting in another deck, which keeps the card marked unowned (it
        then shows in that deck's shopping list). Free binder copies are used first by mythic_link_collection.
        Only when the user asks; preview first."""
        try:
            if not confirm:
                return {"preview": await svc.mythic.preview_take(deck, cards),
                        "next": "Montre quelles cartes viennent de quels decks et rappelle l'outil avec confirm=true s'il valide."}
            if not can_write():
                return NO_WRITE
            return {"done": await svc.mythic.take_from_decks(deck, cards)}
        except MythicError as exc:
            return _err(exc)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
    async def mythic_discover(
        add: Annotated[bool, Field(description="False = list what is not synced yet. True = add it all to CardBrain and sync")] = False,
    ) -> dict[str, Any]:
        """Compare CardBrain with the user's Mythic Tools account (private decks included), the source of truth:
        decks and boxes/binders not synced yet (new) and those deleted in Mythic (gone_from_mythic). With add=true
        the new ones are added and synced, and the deleted ones leave CardBrain with their drafts; this also runs
        every day. Sources the user removed from CardBrain are not added back. Changes nothing in Mythic Tools."""
        try:
            return await svc.mythic.discover(apply=add)
        except MythicError as exc:
            return _err(exc)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                             openWorldHint=True))
    async def mythic_delete_deck(
        deck: Annotated[str, Field(description="Deck of the user's Mythic account: synced name/id, or its Mythic Tools URL (even a deck CardBrain does not sync)")],
        deck_name: Annotated[str | None, Field(description="Exact name of the deck, required when CardBrain did not create it (see the preview)")] = None,
        confirm: Annotated[bool, Field(description="Must be True, after the user explicitly asked to delete this deck")] = False,
    ) -> dict[str, Any]:
        """Permanently delete a deck of the user's Mythic Tools account. Its linked cards go back to the
        box/binder they came from; games recorded on it in Mythic are lost; it leaves CardBrain with its draft.
        Only when the user explicitly asks: preview first (name, cards, games), and for a deck CardBrain did not
        create, confirm with its exact name."""
        try:
            if not confirm:
                return {"preview": await svc.mythic.preview_delete(deck),
                        "next": "Montre l'aperçu ; rappelle avec confirm=true (et deck_name si demandé) seulement si "
                                "l'utilisateur confirme la suppression de CE deck."}
            if not can_write():
                return NO_WRITE
            return {"done": await svc.mythic.delete_deck(deck, deck_name=deck_name)}
        except MythicError as exc:
            return _err(exc)

    # --- outside the collection ----------------------------------------------------------------------

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def scryfall_search(
        query: Annotated[str, Field(description="Full Scryfall syntax over ALL Magic cards, e.g. 'otag:ramp id<=gu f:commander usd<2', 'o:\"proliferate\" t:creature'")],
        order: Annotated[str | None, Field(description="edhrec, name, cmc, eur, usd, released, rarity…")] = "edhrec",
        page: Annotated[int, Field(ge=1, le=20)] = 1,
    ) -> dict[str, Any]:
        """Search every Magic card on Scryfall (not only owned ones). Each result carries owned quantity and
        locations from the user's library, tags, EDHREC rank and EUR price. 175 cards per page max."""
        try:
            res = await svc.scryfall.search(query, page=page, order=order)
        except ExternalError as exc:
            return _err(exc)
        cards = await annotate(res["cards"])
        return {"total": res["total"], "page": page, "has_more": res["has_more"], "warnings": res.get("warnings"),
                "owned_in_page": sum(1 for c in cards if c["owned"]), "cards": cards}

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def edhrec_commander(
        commander: Annotated[str, Field(description="Commander name (English)")],
        theme: Annotated[str | None, Field(description="EDHREC theme slug, e.g. 'tokens', 'spellslinger' (see themes in a first call)")] = None,
        budget: Annotated[bool, Field(description="Budget version of the page")] = False,
        owned_only: Annotated[bool, Field(description="Keep only cards the user owns")] = False,
        max_per_category: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> dict[str, Any]:
        """EDHREC data for a commander: popular themes, similar commanders, average type counts, and recommended
        cards per category (high synergy, top cards, creatures, removal…) with synergy and inclusion rate,
        each marked with how many copies the user owns."""
        try:
            data = await svc.edhrec.commander(commander, theme=theme, budget=budget)
        except ExternalError as exc:
            return _err(exc)
        if not data:
            return {"found": False, "message": f"Pas de page EDHREC pour {commander}" + (f" / {theme}" if theme else "")}
        owned = await owned_names([c["name"] for cl in data["lists"] for c in cl["cards"]])
        total = have = 0
        for cl in data["lists"]:
            cards = []
            for c in cl["cards"]:
                c["owned"] = owned.get(c["name"].lower(), 0)
                total += 1
                have += 1 if c["owned"] else 0
                if not owned_only or c["owned"]:
                    cards.append({k: v for k, v in c.items() if v is not None})
            cl["cards"] = cards[:max_per_category]
        data["lists"] = [cl for cl in data["lists"] if cl["cards"]]
        data["owned_summary"] = f"{have}/{total} cartes recommandées sont dans ta bibliothèque"
        return data

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def edhrec_average_deck(
        commander: Annotated[str, Field(description="Commander name (English)")],
        theme: Annotated[str | None, Field(description="Optional EDHREC theme slug")] = None,
    ) -> dict[str, Any]:
        """EDHREC's average decklist for a commander (a solid baseline), each card marked owned or not, with the
        share of the deck the user already owns."""
        try:
            data = await svc.edhrec.average_deck(commander, theme=theme)
        except ExternalError as exc:
            return _err(exc)
        if not data:
            return {"found": False, "message": f"Pas de deck moyen EDHREC pour {commander}"}
        owned = await owned_names([c["name"] for cards in data["sections"].values() for c in cards])
        total = have = 0
        for cards in data["sections"].values():
            for c in cards:
                c["owned"] = owned.get(c["name"].lower(), 0)
                total += c["quantity"]
                have += min(c["owned"], c["quantity"])
        data["owned_summary"] = {"owned": have, "total": total, "missing": total - have}
        return data

    # --- collection management ---------------------------------------------------------------------

    @server.tool(annotations=READ_ONLY)
    async def deck_history(
        deck: Annotated[str, Field(description="Synced deck (name or id) or its Mythic Tools URL")],
        version: Annotated[str | None, Field(description="One version, e.g. 'v3' or 'v5.1': returned with its whole list (decklist), to compare or go back to it")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="How many versions, newest first")] = 10,
    ) -> dict[str, Any]:
        """Versions of a Mythic deck, newest first: v5 = 5th version, made through CardBrain after the user's
        "oui" (the deck's Mythic name carries it: "Eirdu v5"), with what the user asked (request), a one-line
        summary and the cards that came in / went out; v5.1 = changed by hand in Mythic after v5 (seen at a sync);
        the first version CardBrain saw is "start". To go back to a version: read it with `version`, save_draft
        its decklist on the deck's draft, then mythic_update_deck as for any change."""
        def run(conn):
            url = deck.strip().rstrip("/").replace("://www.", "://")
            if not url.startswith("https://"):
                src = library._resolve_source(conn, deck)
                if not src or src["kind"] != "deck":
                    return None
                url = src["url"]
            name = conn.execute("SELECT name FROM sources WHERE url = ?", (url,)).fetchone()
            if version:
                found = versions.get(conn, url, version)
                return {"deck": name["name"] if name else None, "deck_url": url,
                        **(found or {"found": False, "message": f"Pas de version {version} pour ce deck."})}
            return {"deck": name["name"] if name else None, "deck_url": url, **versions.history(conn, url, limit)}

        result = await q(run)
        return result or {"found": False, "message": f"Aucun deck synchronisé ne correspond à '{deck}'."}

    @server.tool(annotations=READ_ONLY)
    async def deck_changes(
        deck: Annotated[str, Field(description="Synced deck or binder (name or id)")],
        steps: Annotated[int, Field(ge=1, le=50, description="Compare with N versions ago (1 = previous sync with changes)")] = 1,
    ) -> dict[str, Any]:
        """What changed in a deck or binder between two synced versions (cards added / removed per board)."""
        result = await q(collection.deck_changes, deck, steps)
        return result or {"found": False, "message": f"Aucun deck ou liste ne correspond à '{deck}'."}

    @server.tool(annotations=READ_ONLY)
    async def collection_changes(
        days: Annotated[int, Field(ge=1, le=3650)] = 30,
    ) -> dict[str, Any]:
        """Cards added to or removed from each deck and binder over the last N days."""
        return await q(collection.collection_changes, days)

    @server.tool(annotations=READ_ONLY)
    async def card_availability(
        cards: Annotated[list[str], Field(description="Card names (English or French)")],
    ) -> dict[str, Any]:
        """For each card, as Mythic counts it: copies owned, copies free in binders, copies a deck took from the
        collection (which deck), and deck slots not linked to the collection (planned_in_decks, not owned)."""
        return {"cards": await q(collection.availability, cards)}

    @server.tool(annotations=READ_ONLY)
    async def plan_deck_build(
        decklist: Annotated[str | None, Field(description="Decklist text")] = None,
        draft_id: Annotated[int | None, Field(description="Or a saved draft")] = None,
        commander: Annotated[str | None, Field(description="Commander for a decklist")] = None,
    ) -> dict[str, Any]:
        """Where to physically take each card of a deck from: free copies in binders first, then other decks
        (named, so the user knows what to dismantle), and what is left to buy (with price)."""
        loaded = await load_deck(None, decklist, commander, "commander", draft_id)
        if loaded is None:
            return {"error": "Indique `decklist` ou `draft_id`."}
        wanted = [(e.name, e.quantity) for e in loaded.playable if e.card and "Basic" not in (e.card.get("type_line") or "")]
        plan = await q(collection.build_plan, wanted)
        prices_by_name = {e.name: (e.card or {}).get("price_eur") for e in loaded.playable}
        for item in plan["to_buy"]:
            item["price_eur"] = prices_by_name.get(item["name"])
        plan["to_buy_total_eur"] = round(sum((i.get("price_eur") or 0) * i["quantity"] for i in plan["to_buy"]), 2)
        plan["note"] = "Terrains de base ignorés."
        return plan

    @server.tool(annotations=READ_ONLY)
    async def deck_game_stats() -> dict[str, Any]:
        """Games, wins, losses and recent games recorded in Mythic Tools for each synced deck (as shared by
        Mythic). Use it to tune decks from real results."""
        return {"decks": await q(collection.deck_stats)}

    # --- wishlist & alerts ---------------------------------------------------------------------------

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True, openWorldHint=True))
    async def wishlist_add(
        card: Annotated[str, Field(description="Card name (English or French)")],
        target_eur: Annotated[float | None, Field(ge=0, description="Notify the user when the price drops to this (EUR)")] = None,
        note: Annotated[str | None, Field(description="Why (deck it is for…)")] = None,
    ) -> dict[str, Any]:
        """Add a card to the user's wishlist, optionally with a target price: the user gets a notification on
        their phone when Cardmarket price reaches it. Use it for the purchases you recommend."""
        found = await q(lambda conn: conn.execute(
            "SELECT * FROM oracle_cards WHERE name = ? COLLATE NOCASE OR name_fr = ? COLLATE NOCASE LIMIT 1",
            (card, card)).fetchone())
        data = dict(found) if found else None
        if not data:
            try:
                data = await svc.scryfall.named(card)
            except ExternalError as exc:
                return _err(exc)
            if not data:
                return {"error": f"Carte introuvable : {card}"}
            await q(lambda conn: upsert_oracle_cards(conn, [data]))
        return await q(alerts.wishlist_add, data, target_eur, note)

    @server.tool(annotations=READ_ONLY)
    async def wishlist() -> dict[str, Any]:
        """The user's wishlist with current price, target price and whether it is below target."""
        return {"wishlist": await q(alerts.wishlist)}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def wishlist_remove(card: Annotated[str, Field(description="Card name or oracle id")]) -> dict[str, Any]:
        """Remove a card from the wishlist (e.g. once bought)."""
        return {"removed": await q(alerts.wishlist_remove, card)}

    @server.tool(annotations=READ_ONLY)
    async def price_alerts(limit: Annotated[int, Field(ge=1, le=100)] = 30) -> dict[str, Any]:
        """Recent notifications (owned cards whose price moved, wishlist targets reached, collection value moves,
        cards a deck or draft misses that just became free in a box/binder) and the current alert thresholds."""
        def run(conn):
            return {"notifications": alerts.notifications(conn, limit=limit), "settings": alerts.get_settings(conn)}
        return await q(run)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True, openWorldHint=False))
    async def set_alert_thresholds(
        card_pct: Annotated[float | None, Field(ge=1, le=500, description="Alert when an owned card moves by this % in a day")] = None,
        card_min_eur: Annotated[float | None, Field(ge=0, le=1000, description="…and is worth at least this (EUR)")] = None,
        value_pct: Annotated[float | None, Field(ge=0.5, le=100, description="Alert when the whole collection moves by this % in a day")] = None,
    ) -> dict[str, Any]:
        """Change the price alert thresholds (only when the user asks)."""
        return await q(alerts.set_settings, alert_card_pct=card_pct, alert_card_min_eur=card_min_eur,
                       alert_value_pct=value_pct)

    # --- prices -----------------------------------------------------------------------------------

    @server.tool(annotations=READ_ONLY)
    async def price_report(
        days: Annotated[int, Field(ge=1, le=365, description="Window for movers (7 = last week, 30 = last month)")] = 7,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> dict[str, Any]:
        """Price overview of the owned library (Cardmarket EUR via Scryfall, one snapshot per day): current value,
        change over 7 and 30 days, biggest gainers and losers over `days` (weighted by owned quantity, foil-aware),
        most valuable copies, valuable cards sleeping in binders, and the daily value series. Use it to advise
        the user: what is rising, what to sell or trade, what to protect, when to buy a missing card."""
        return await q(prices.report, days=days, limit=limit)

    @server.tool(annotations=READ_ONLY)
    async def price_history(
        card: Annotated[str, Field(description="Owned card name (English or French)")],
    ) -> dict[str, Any]:
        """Daily price history (EUR, EUR foil, USD) of each owned printing of a card since tracking started."""
        result = await q(prices.card_history, card)
        return result or {"found": False, "message": f"'{card}' n'est pas dans la bibliothèque."}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True, openWorldHint=True))
    async def trigger_sync(
        deck: Annotated[str | None, Field(description="Only this synced deck or binder (name or id, see list_sources): "
                                                       "~20 s instead of minutes. Omit to sync everything")] = None,
    ) -> dict[str, Any]:
        """Start a fresh sync in the background, followed by a Scryfall data refresh: one deck or binder (`deck`,
        about 20 s: use it after the user changed that deck in Mythic Tools), or every registered Mythic Tools link
        (about 20 s per link). Call get_deck or library_stats afterwards to see the result."""
        if deck is None:
            started = svc.sync.start_background(trigger="mcp")
            return {"started": started,
                    "message": "Synchronisation lancée." if started else "Une synchronisation est déjà en cours."}
        source = await q(library._resolve_source, deck)
        if not source:
            return {"started": False, "message": f"Aucun deck ou classeur synchronisé ne correspond à « {deck} » "
                                                 "(voir list_sources)."}
        svc.sync.start_background([source["id"]], trigger="mcp")
        name = source["name"] or source["url"]
        return {"started": True, "source_id": source["id"],
                "message": f"Synchronisation de « {name} » lancée"
                           + (" (après celle en cours)." if svc.sync.running else ".")}

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host=settings.public_bind,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[settings.public_host_header, "localhost:*", "127.0.0.1:*"],
            allowed_origins=["https://claude.ai", "https://claude.com", settings.public_base_url.rstrip("/")],
        ),
    )
    # The SDK publishes required_scopes (read only) as the resource's scopes_supported, and MCP clients such as
    # claude.ai request exactly those: the write scope was then never asked for, so the consent page could not
    # offer it. Publish every scope; the bearer check still only requires read.
    prm_routes = create_protected_resource_routes(
        resource_url=server.settings.auth.resource_server_url,
        authorization_servers=[server.settings.auth.issuer_url],
        scopes_supported=ALL_SCOPES,
    )
    prm_paths = {route.path for route in prm_routes}
    app.router.routes[:] = prm_routes + [r for r in app.router.routes if getattr(r, "path", None) not in prm_paths]
    app.router.routes.append(Mount("/app/v1", app=build_app_api(svc)))  # the Rangement app's API
    app.router.routes.append(Mount("/app", app=build_webapp()))  # the Rangement web app (after /app/v1)
    app.add_middleware(
        RateLimitMiddleware,
        per_minute=settings.public_rate_limit_per_minute,
        trust_proxy=settings.trust_proxy_headers,
    )
    return app
