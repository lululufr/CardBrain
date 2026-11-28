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

from . import library
from .config import Settings
from .db import Database
from .oauth import CardBrainOAuthProvider
from .ratelimit import RateLimitMiddleware
from .security import ALL_SCOPES, SCOPE_READ
from .sync import SyncService

INSTRUCTIONS = """\
CardBrain gives you read access to the user's Magic: The Gathering cards, synced from Mythic Tools
(decks and collection lists the user registered). The user plays mostly Commander and writes in French.

- "Library" = every card found in the synced sources. A card can sit in a binder (kind=list, board=binder)
  or inside a deck (board commander/main/sideboard/maybeboard). Quantities are summed across sources and
  each result lists where the copies are, so you can tell the user which deck to pull a card from.
- To build a deck: call library_stats / list_sources to get the picture, then search_library with
  color_identity_within set to the commander's identity and legal_in="commander", then validate your
  final list with check_cards before presenting it. Prefer cards the user owns; flag anything missing.
- Card names are stored in English (name) and in the printed language (printed_name, usually French);
  both are searchable.
- Data is as fresh as the last sync (see last_sync); call trigger_sync if the user says they just changed
  something in Mythic Tools.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def build_public_app(settings: Settings, db: Database, provider: CardBrainOAuthProvider, sync: SyncService) -> Starlette:
    server = MCPServer(
        name="CardBrain",
        instructions=INSTRUCTIONS,
        auth_server_provider=provider,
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

    @server.tool(annotations=READ_ONLY)
    async def library_stats() -> dict[str, Any]:
        """Overview of the user's library: unique cards, copies, value, breakdown by color identity and
        card type, number of synced sources and the last sync run."""
        return await q(library.library_stats)

    @server.tool(annotations=READ_ONLY)
    async def list_sources() -> dict[str, Any]:
        """List the synced Mythic Tools decks and collection lists (binders) with format, commander,
        colors, card count and sync status."""
        return {"sources": await q(library.list_sources)}

    @server.tool(annotations=READ_ONLY)
    async def search_library(
        text: Annotated[str | None, Field(description="Full-text search over names, type lines and rules text (EN + FR), e.g. 'draw a card', 'treasure', 'flying'")] = None,
        name: Annotated[str | None, Field(description="Substring of the card name (English or printed name)")] = None,
        type_contains: Annotated[str | None, Field(description="Substring of the type line, e.g. 'Creature', 'Legendary', 'Elf', 'Equipment'")] = None,
        color_identity_within: Annotated[str | None, Field(description="Only cards whose color identity fits inside these colors (Commander rule), e.g. 'UR'. Use '' for colorless only")] = None,
        colors_include: Annotated[str | None, Field(description="Card colors must include all of these letters (WUBRG)")] = None,
        cmc_min: float | None = None,
        cmc_max: float | None = None,
        legal_in: Annotated[str | None, Field(description="Format key that must be legal, e.g. 'commander', 'modern', 'pauper'")] = None,
        rarity: Annotated[str | None, Field(description="common, uncommon, rare or mythic")] = None,
        source_id: Annotated[int | None, Field(description="Restrict to one source (see list_sources)")] = None,
        exclude_decks: Annotated[bool, Field(description="Only count copies in binders/lists, not ones already in decks")] = False,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> dict[str, Any]:
        """Search the cards the user owns. Results are grouped per card (all printings together) with the
        total quantity and where each copy is. Combine filters freely; paginate with offset."""
        return await q(
            library.search_library, text=text, name=name, type_contains=type_contains,
            color_identity_within=color_identity_within, colors_include=colors_include, cmc_min=cmc_min,
            cmc_max=cmc_max, legal_in=legal_in, rarity=rarity, source_id=source_id,
            exclude_decks=exclude_decks, limit=limit, offset=offset,
        )

    @server.tool(annotations=READ_ONLY)
    async def get_card(
        card: Annotated[str, Field(description="Card name (English or French), Scryfall id or oracle id")],
    ) -> dict[str, Any]:
        """Full details of one owned card: rules text in English and French, faces, legalities, every
        owned printing with its location and price."""
        result = await q(library.get_card, card)
        return result or {"found": False, "message": f"'{card}' n'est pas dans la bibliothèque."}

    @server.tool(annotations=READ_ONLY)
    async def get_deck(
        deck: Annotated[str, Field(description="Source id, Mythic id or name of a deck or list (see list_sources)")],
    ) -> dict[str, Any]:
        """Full contents of a synced deck or binder, grouped by board (commander/main/sideboard/maybeboard)
        and card type, with counts, value and deck metadata (format, commander, bracket)."""
        result = await q(library.get_source_contents, deck)
        return result or {"found": False, "message": f"Aucun deck ou liste ne correspond à '{deck}'."}

    @server.tool(annotations=READ_ONLY)
    async def check_cards(
        decklist: Annotated[str, Field(description="One card per line, optionally prefixed by a quantity ('1 Sol Ring', '2x Island'). Set codes in parentheses are ignored")],
    ) -> dict[str, Any]:
        """Check a decklist against the library: which cards the user owns (and where), which are missing
        or not owned in sufficient quantity, and which names are ambiguous."""
        return await q(library.check_cards, decklist.splitlines())

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True, openWorldHint=True))
    async def trigger_sync() -> dict[str, Any]:
        """Start a fresh sync of every registered Mythic Tools link (runs in the background, ~10 s per link).
        Call library_stats afterwards to see the result."""
        started = sync.start_background(trigger="mcp")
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
