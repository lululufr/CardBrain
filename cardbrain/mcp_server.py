"""The public side: MCP tools + OAuth endpoints, served as one Starlette app."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import library, prices
from .analysis import ownership, tags_by_oracle
from .external.http import ExternalError
from .external.scryfall import TAGS, upsert_oracle_cards
from .query import QueryError
from .ratelimit import RateLimitMiddleware
from .security import ALL_SCOPES, SCOPE_READ
from .services import Services

INSTRUCTIONS = """\
CardBrain gives you the user's Magic: The Gathering collection (synced from Mythic Tools) plus deckbuilding
tools backed by Scryfall, Commander Spellbook and EDHREC. The user plays mostly Commander and writes in French.

Library: every card found in the synced Mythic Tools decks and binders. Each result says how many copies the
user owns and where they are (binder, or deck + board), so you can say which deck to pull a card from.

Searching (never read the whole library card by card):
- search_library takes Scryfall syntax over the OWNED cards: `otag:removal id<=ur f:commander`,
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

Prices: price_report gives the library value over time, gainers/losers and valuable cards sitting in binders
(daily Cardmarket snapshots, history starts when tracking began); price_history gives one card's curve.
Names: results carry name_fr (French name) when known; answer with French card names when the user does. Data is as fresh as the last sync;
call trigger_sync if the user just changed something in Mythic Tools.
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
                        f"SUM(e.quantity) AS qty FROM cards c JOIN entries e ON e.scryfall_id = c.scryfall_id "
                        f"WHERE lower(c.name) IN ({marks}) OR lower(substr(c.name, 1, instr(c.name || ' //', ' //') - 1)) "
                        f"IN ({marks}) GROUP BY c.name", batch + batch,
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
        and card type, with counts, value and deck metadata (format, commander, Mythic bracket)."""
        result = await q(library.get_source_contents, deck)
        return result or {"found": False, "message": f"Aucun deck ou liste ne correspond à '{deck}'."}

    @server.tool(annotations=READ_ONLY)
    async def check_cards(
        decklist: Annotated[str, Field(description="One card per line, optionally prefixed by a quantity ('1 Sol Ring', '2x Island'). Set codes in parentheses are ignored")],
    ) -> dict[str, Any]:
        """Quick ownership check of a list of cards: owned (and where), missing, ambiguous names."""
        return await q(library.check_cards, decklist.splitlines())

    # --- deck analysis -------------------------------------------------------------------------------

    async def load_deck(deck: str | None, decklist: str | None, commander: str | None, fmt: str):
        if decklist:
            return await svc.analyzer.from_text(decklist, commander=commander, fmt=fmt)
        if deck:
            return await svc.analyzer.from_source(deck)
        return None

    @server.tool(annotations=READ_ONLY_EXTERNAL)
    async def analyze_deck(
        deck: Annotated[str | None, Field(description="A synced deck (name or id from list_sources)")] = None,
        decklist: Annotated[str | None, Field(description="Or a decklist text (one card per line, '1 Sol Ring'; 'Commander' / 'Sideboard' / 'Maybeboard' header lines or '*CMDR*' markers allowed)")] = None,
        commander: Annotated[str | None, Field(description="Commander name for a decklist ('A + B' for partners)")] = None,
        format: Annotated[str, Field(description="commander (default), brawl, duel, oathbreaker, modern…")] = "commander",
        include_combos: Annotated[bool, Field(description="Query Commander Spellbook for combos (slower)")] = True,
    ) -> dict[str, Any]:
        """Complete analysis of a deck: legality issues, card types, mana curve and average MV, color pips vs.
        mana sources, functional roles (ramp, draw, removal, wipes, tutors…) against typical Commander ranges,
        official Commander bracket estimate with reasons (game changers, mass land denial, extra turns, 2-card
        combos via Commander Spellbook), combos present / one card away, deck value, owned vs. missing cards
        with prices, and cards that are currently in other decks."""
        loaded = await load_deck(deck, decklist, commander, format)
        if loaded is None:
            return {"error": "Indique `deck` (deck synchronisé) ou `decklist` (texte)."}
        return await svc.analyzer.analyze(loaded, combos=include_combos)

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
    async def trigger_sync() -> dict[str, Any]:
        """Start a fresh sync of every registered Mythic Tools link (background, ~5-10 s per link), followed by a
        Scryfall data refresh. Call library_stats afterwards to see the result."""
        started = svc.sync.start_background(trigger="mcp")
        return {"started": started, "message": "Synchronisation lancée." if started else "Une synchronisation est déjà en cours."}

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
    app.add_middleware(
        RateLimitMiddleware,
        per_minute=settings.public_rate_limit_per_minute,
        trust_proxy=settings.trust_proxy_headers,
    )
    return app
