"""Admin web UI (keep it behind the bastion): manage links, syncs, access tokens and OAuth consent."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import alerts, arena, buy, collection, drafts, library, prices, store, updates
from .config import Settings
from .external.http import ExternalError
from .db import Database, utcnow
from .mythic.links import InvalidLinkError, parse_link
from .mythic.writer import EXPORT_SNIPPET, MythicError
from .oauth import CardBrainOAuthProvider
from .security import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE, STATIC_TOKEN_PREFIX, constant_time_equals, hash_token, new_token
from .external.scryfall import TAG_LABELS, upsert_oracle_cards
from .query import QueryError
from .services import Services

HERE = Path(__file__).parent
CSRF_COOKIE = "cb_csrf"
SCOPE_LABELS = {SCOPE_READ: "Lire la bibliothèque et les decks", SCOPE_WRITE: "Créer et modifier des decks dans Mythic Tools"}
SYMBOL_URL = "https://svgs.scryfall.io/card-symbols/{}.svg"
LIBRARY_CHIPS = [
    ("Commandants", "is:commander"), ("Accélération", "otag:ramp"), ("Pioche", "otag:draw or otag:card-advantage"),
    ("Retrait", "otag:removal"), ("Destructions", "otag:board-wipe"), ("Contresorts", "otag:counterspell"),
    ("Tuteurs", "otag:tutor"), ("Game changers", "is:gamechanger"), ("Dans un classeur", "in:binder"),
    ("Créatures ≤ 3", "t:creature mv<=3"), ("Terrains", "t:land -t:basic"), ("Plus chères", "order:eur"),
    ("Plus jouées", "order:edhrec"),
]


def _symbol(sym: str) -> str:
    code = re.sub(r"[^A-Z0-9]", "", sym.upper()) or "C"
    return (f'<img class="ms" src="{SYMBOL_URL.format(code)}" alt="{{{escape(sym)}}}" '
            f'title="{{{escape(sym)}}}" loading="lazy" decoding="async">')


def mana_html(cost: str | None) -> Markup:
    """'{2}{U}{R} // {G}' -> official Scryfall mana symbol images."""
    if not cost:
        return Markup("")
    faces = []
    for face in str(cost).split("//"):
        faces.append("".join(_symbol(s) for s in re.findall(r"\{([^}]+)\}", face)))
    return Markup('<span class="cost">' + '<span class="sep">//</span>'.join(f for f in faces if f) + "</span>")


def identity_html(identity: str | None) -> Markup:
    letters = [c for c in (identity or "") if c in "WUBRG"] or ["C"]
    return Markup('<span class="identity">' + "".join(_symbol(c) for c in letters) + "</span>")


TYPE_FR = {
    "Creature": "Créatures", "Planeswalker": "Planeswalkers", "Battle": "Batailles", "Instant": "Éphémères",
    "Sorcery": "Rituels", "Artifact": "Artefacts", "Enchantment": "Enchantements", "Land": "Terrains",
    "Other": "Autres",
}
FR_LABELS = {
    "board": {"commander": "Commandant", "main": "Bibliothèque", "sideboard": "Réserve", "maybeboard": "Peut-être",
              "binder": "Cartes"},
    "trigger": {"manual": "manuelle", "schedule": "planifiée", "add": "ajout", "mcp": "Claude", "test": "test",
                "e2e": "test"},
    "status": {"ok": "réussie", "partial": "partielle", "error": "échec", "running": "en cours"},
}


def thumb_url(url: str | None) -> str | None:
    """Card image -> art crop (Scryfall and Mythic Tools both serve one next to the full image)."""
    if not url:
        return None
    return url.replace("/normal/", "/art_crop/").replace("/large/", "/art_crop/")


def placeholder_color(colors: str | None) -> str:
    """Color identity -> placeholder tint shown when a card has no picture (w/u/b/r/g, m = multicolor, c)."""
    letters = {c for c in (colors or "").upper() if c in "WUBRG"}
    if len(letters) > 1:
        return "m"
    return next(iter(letters)).lower() if letters else "c"


def format_datetime(value: str | None, tz: str) -> str:
    if not value:
        return "—"
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return value
    if dt.tzinfo is not None:
        dt = dt.astimezone(ZoneInfo(tz))
    return dt.strftime("%d/%m/%Y %H:%M")


def format_ago(value: str | None) -> str:
    """ISO date -> 'il y a 3 h' (French, coarse)."""
    from datetime import UTC, datetime

    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return value
    seconds = (datetime.now(UTC) - (dt if dt.tzinfo else dt.replace(tzinfo=UTC))).total_seconds()
    if seconds < 90:
        return "à l'instant"
    if seconds < 3600:
        return f"il y a {round(seconds / 60)} min"
    if seconds < 86400 * 1.5:
        return f"il y a {round(seconds / 3600)} h"
    return f"il y a {round(seconds / 86400)} j"


def format_day(value: str | None) -> str:
    if not value:
        return "—"
    parts = value[:10].split("-")
    return "/".join(reversed(parts)) if len(parts) == 3 else value


def format_eur(value: float | None, sign: bool = False) -> str:
    if value is None:
        return "—"
    text = f"{abs(value):,.2f}".replace(",", " ").replace(".", ",")
    prefix = ("+" if value > 0 else "−" if value < 0 else "") if sign else ("−" if value < 0 else "")
    return f"{prefix}{text} €"


def sparkline(points: list[float], width: int = 300, height: int = 80) -> dict[str, str] | None:
    if len(points) < 2:
        return None
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1
    step = width / (len(points) - 1)
    coords = [(round(i * step, 1), round(height - 4 - (v - lo) / span * (height - 8), 1)) for i, v in enumerate(points)]
    line = " ".join(f"{x},{y}" for x, y in coords)
    return {"line": line, "area": f"0,{height} {line} {width},{height}", "viewbox": f"0 0 {width} {height}"}


def _group_entries(deck) -> list[tuple[str, list]]:
    from .library import TYPE_ORDER, type_category

    groups: dict[str, list] = {}
    for e in deck.playable:
        key = "Commander" if e.board == "commander" else type_category((e.card or {}).get("type_line"))
        groups.setdefault(key, []).append(e)
    order = ["Commander", *TYPE_ORDER, "Other"]
    return [(k, sorted(groups[k], key=lambda e: ((e.card or {}).get("cmc") or 0, e.name))) for k in order if k in groups]


def _json_script(data: Any) -> str:
    """JSON safe to embed in <script type="application/json"> (no '</script>' breakout)."""
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def _export_text(deck) -> str:
    """Plain decklist accepted by Mythic Tools' import (and Moxfield/Archidekt)."""
    lines = ["Commander"] + [f"{e.quantity} {e.name}" for e in deck.commanders]
    lines += ["", "Deck"] + [f"{e.quantity} {e.name}" for e in deck.board("main")]
    for board, title in (("sideboard", "Sideboard"), ("maybeboard", "Maybeboard")):
        cards = deck.board(board)
        if cards:
            lines += ["", title] + [f"{e.quantity} {e.name}" for e in cards]
    return "\n".join(lines)


def _section(path: str) -> str:
    for prefix, name in (("/library", "library"), ("/cards", "library"), ("/prices", "prices"), ("/buy", "buy"),
                         ("/settings", "settings"), ("/access", "settings"), ("/oauth", "settings"),
                         ("/system", "settings"), ("/drafts", "sources"), ("/practice", "sources")):
        if path.startswith(prefix):
            return name
    return "sources"


SETTINGS_BACK = {"back_url": "/settings", "back_label": "Réglages"}


def build_admin_app(svc: Services) -> FastAPI:
    settings, db, provider, sync = svc.settings, svc.db, svc.provider, svc.sync
    app = FastAPI(title="CardBrain admin", docs_url=None, redoc_url=None, openapi_url=None)
    running_version = updates.version()
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    background: set[asyncio.Task] = set()
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["scope_labels"] = SCOPE_LABELS
    templates.env.globals["tag_labels"] = TAG_LABELS
    templates.env.globals["fr"] = FR_LABELS
    templates.env.filters["thumb"] = thumb_url
    templates.env.filters["ph"] = placeholder_color
    templates.env.filters["type_fr"] = lambda t: TYPE_FR.get(t, t)
    templates.env.filters["tag_fr"] = lambda t: TAG_LABELS.get(t, t)
    templates.env.filters["dt"] = lambda v: format_datetime(v, settings.timezone)
    templates.env.filters["day"] = format_day
    templates.env.filters["ago"] = format_ago
    templates.env.filters["eur"] = format_eur
    templates.env.filters["mana"] = mana_html
    templates.env.filters["identity"] = identity_html

    redirect_origins = sorted({
        f"{urlparse(u).scheme}://{urlparse(u).netloc}" for u in settings.redirect_uri_allowlist
    })
    csp = (
        "default-src 'self'; img-src 'self' data: https://*.scryfall.io https://mythictools.io https://*.vinted.net; "
        "style-src 'self'; "
        "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        f"form-action 'self' {' '.join(redirect_origins)}"
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # No login here on purpose: the admin side is only reachable through the bastion.
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        if CSRF_COOKIE not in request.cookies:
            token = getattr(request.state, "csrf", None)
            if token:
                response.set_cookie(CSRF_COOKIE, token, httponly=True, samesite="strict",
                                    secure=settings.admin_base_url.startswith("https"))
        return response

    def csrf_token(request: Request) -> str:
        token = request.cookies.get(CSRF_COOKIE)
        if not token:
            token = getattr(request.state, "csrf", None) or secrets.token_urlsafe(32)
            request.state.csrf = token
        return token

    async def check_csrf(request: Request, csrf: str = Form(...)) -> None:
        cookie = request.cookies.get(CSRF_COOKIE)
        if not cookie or not constant_time_equals(cookie, csrf):
            raise HTTPException(status_code=403, detail="Jeton CSRF invalide, rechargez la page.")

    def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
        ctx.setdefault("ok", request.query_params.get("ok"))
        ctx.setdefault("err", request.query_params.get("err"))
        update_state = (updates.status(settings, log_lines=0)["status"] or {}).get("state")
        with db.tx() as conn:
            unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE read = 0").fetchone()[0]
        return templates.TemplateResponse(
            request, name, {"csrf": csrf_token(request), "settings": settings, "sync_running": sync.running,
                            "app_version": running_version, "update_state": update_state,
                            "active": _section(request.url.path), "unread_alerts": unread, **ctx}
        )

    def back(path: str = "/", **params: str) -> RedirectResponse:
        from urllib.parse import urlencode

        return RedirectResponse(path + (f"?{urlencode(params)}" if params else ""), status_code=303)

    # --- pages ------------------------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        # update.sh waits for this exact version string after a restart.
        return JSONResponse({"status": "ok", "version": running_version.get("commit")})

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        with db.tx() as conn:
            sources = library.list_sources(conn)
            stats = library.library_stats(conn)
            last_run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
            draft_list = drafts.list_all(conn)
            # One picture per source: the commander for decks, the priciest card for binders.
            images = {r["source_id"]: r["image_url"] for r in conn.execute("""
                SELECT e.source_id, COALESCE(o.image_fr, c.image_url, o.image_url) AS image_url FROM entries e
                JOIN cards c ON c.scryfall_id = e.scryfall_id LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id
                WHERE COALESCE(c.image_url, o.image_url) IS NOT NULL
                GROUP BY e.source_id HAVING MAX((e.board = 'commander') * 100000 + COALESCE(c.price_eur, 0))
            """)}
        return render(request, "index.html", sources=sources, stats=stats, last_run=dict(last_run) if last_run else None,
                      images=images, drafts=draft_list, mythic_ready=svc.mythic.writer.configured)

    @app.get("/sources/{source_id}", response_class=HTMLResponse)
    async def source_detail(request: Request, source_id: int):
        with db.tx() as conn:
            contents = library.get_source_contents(conn, source_id, images=True)
        if not contents or contents.get("id") != source_id:
            raise HTTPException(404)
        analysis = deck = None
        if contents["kind"] == "deck":
            try:
                deck = await svc.analyzer.from_source(source_id)
                analysis = await asyncio.wait_for(svc.analyzer.analyze(deck, combos=False), timeout=15)
            except Exception:  # the page must render even if Spellbook/Scryfall are unreachable
                analysis = None
        commander_img = None
        cmd_group = (contents.get("boards") or {}).get("commander") or {}
        for cards in cmd_group.values():
            if cards and cards[0].get("image_url"):
                commander_img = cards[0]["image_url"]
                break
        shopping = linked = None
        with db.tx() as conn:
            changes = collection.deck_changes(conn, source_id)
            stats_row = conn.execute("SELECT stats FROM decks WHERE source_id = ?", (source_id,)).fetchone()
            if contents["kind"] == "deck":
                row = conn.execute("SELECT SUM(quantity) AS n, SUM(COALESCE(linked_qty, 0)) AS l FROM entries "
                                   "WHERE source_id = ? AND board IN ('commander', 'main')", (source_id,)).fetchone()
                linked = {"total": row["n"] or 0, "linked": row["l"] or 0}
                if deck is not None:
                    shopping = collection.shopping_list(conn, deck)
        game_stats = json.loads(stats_row["stats"]) if stats_row and stats_row["stats"] else None
        return render(request, "source.html", src=contents, analysis=analysis, commander_img=commander_img,
                      changes=changes, game_stats=game_stats, shopping=shopping, linked=linked,
                      can_write=svc.mythic.writer.configured, back_url="/", back_label="Decks")

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request, q: str = "", page: int = 0):
        limit = 40
        page = max(page, 0)
        error = None
        result = {"total": 0, "cards": []}
        try:
            with db.tx() as conn:
                result = library.search_library(conn, query=q or None, images=True, limit=limit, offset=page * limit)
        except QueryError as exc:
            error = str(exc)
        template = "library_results.html" if request.query_params.get("partial") == "results" else "library.html"
        return render(request, template, result=result, q=q, page=page, limit=limit, query_error=error,
                      chips=LIBRARY_CHIPS)

    @app.get("/cards/{oracle_id}", response_class=HTMLResponse)
    def card_page(request: Request, oracle_id: str):
        """Card sheet: an HTML fragment for the in-app bottom sheet (?partial=sheet), else a full page."""
        with db.tx() as conn:
            card = library.card_detail(conn, oracle_id)
        if not card:
            raise HTTPException(404)
        if request.query_params.get("partial") == "sheet":
            return render(request, "card_detail.html", c=card, card_title=True)
        return render(request, "card.html", c=card, card_title=True, back_url="/library", back_label="Cartes")

    # --- JSON for the dynamic UI ------------------------------------------------------------------

    @app.get("/api/status")
    def api_status() -> JSONResponse:
        info = updates.status(settings, log_lines=0)
        with db.tx() as conn:
            last = conn.execute("SELECT id, status, finished_at FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
            pending = conn.execute("SELECT COUNT(*) FROM sources WHERE status = 'pending'").fetchone()[0]
        return JSONResponse({
            "sync_running": sync.running or pending > 0,
            "last_run": dict(last) if last else None,
            "update_state": (info["status"] or {}).get("state"),
            "update_pending": info["pending_request"],
            "enrich": svc.enricher.status(),
            "buy_running": svc.buy.running,
        })

    @app.get("/api/prices/value")
    def api_value(days: int = 365) -> JSONResponse:
        with db.tx() as conn:
            series = prices.value_series(conn, days=min(max(days, 1), 3650))
        return JSONResponse([{"day": s["day"], "value": s["value_eur"]} for s in series])

    @app.get("/api/prices/card/{oracle_id}")
    def api_card_prices(oracle_id: str) -> JSONResponse:
        with db.tx() as conn:
            return JSONResponse(prices.oracle_history(conn, oracle_id))

    # --- drafts and practice ------------------------------------------------------------------------

    @app.get("/drafts/{draft_id}", response_class=HTMLResponse)
    async def draft_page(request: Request, draft_id: int):
        with db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        if not draft:
            raise HTTPException(404)
        deck = await svc.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        groups = _group_entries(deck)
        owned = sum(min(e.owned, e.quantity) for e in deck.playable)
        total = sum(e.quantity for e in deck.playable)
        with db.tx() as conn:
            shopping = collection.shopping_list(conn, deck)
        update = None
        if draft.get("mythic_url"):
            try:
                update = await svc.mythic.preview_update(draft_id)
            except MythicError:
                update = None
        return render(request, "draft.html", draft=draft, groups=groups, owned=owned, total=total,
                      unresolved=deck.unresolved, export=_export_text(deck), shopping=shopping, update=update,
                      back_url="/", back_label="Decks")

    @app.post("/drafts", dependencies=[Depends(check_csrf)])
    def draft_create(name: str = Form(...), commander: str = Form(""), decklist: str = Form(...)):
        with db.tx() as conn:
            d = drafts.save(conn, name=name, decklist=decklist, commander=commander.strip() or None)
        return back(f"/drafts/{d['id']}", ok="Brouillon enregistré.")

    @app.post("/drafts/{draft_id}/mythic/delete", dependencies=[Depends(check_csrf)])
    async def draft_mythic_delete(draft_id: int):
        with db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        if not draft or not draft.get("mythic_url"):
            return back(f"/drafts/{draft_id}", err="Ce brouillon n'a pas de deck dans Mythic Tools.")
        try:
            result = await svc.mythic.delete_deck(draft["mythic_url"])
        except MythicError as exc:
            return back(f"/drafts/{draft_id}", err=str(exc))
        where = "remises dans leurs boîtes/classeurs" if result.get("cards_back_in_collection") else "gardées"
        return back(f"/drafts/{draft_id}", ok=f"Deck supprimé de Mythic Tools (cartes {where}).")

    @app.post("/drafts/{draft_id}/mythic/update", dependencies=[Depends(check_csrf)])
    async def draft_mythic_update(draft_id: int):
        try:
            result = await svc.mythic.update_deck(draft_id)
        except MythicError as exc:
            return back(f"/drafts/{draft_id}", err=str(exc))
        return back(f"/drafts/{draft_id}", ok=f"Deck mis à jour dans Mythic Tools : +{len(result['added'])} / "
                                              f"-{len(result['removed'])} lignes, cartes retirées rendues aux classeurs.")

    @app.post("/drafts/{draft_id}/delete", dependencies=[Depends(check_csrf)])
    def draft_delete(draft_id: int):
        with db.tx() as conn:
            drafts.delete(conn, draft_id)
        return back("/", ok="Brouillon supprimé.")

    def _parent_url(kind: str, ref_id: int) -> str:
        return f"/drafts/{ref_id}" if kind == "draft" else f"/sources/{ref_id}"

    async def _deck_for(kind: str, ref_id: int):
        if kind == "draft":
            with db.tx() as conn:
                draft = drafts.get(conn, ref_id)
            if not draft:
                raise HTTPException(404)
            return await svc.analyzer.from_text(draft["decklist"], commander=draft["commander"]), draft["name"]
        if kind == "source":
            deck = await svc.analyzer.from_source(ref_id)
            if deck is None:
                raise HTTPException(404)
            return deck, deck.source["name"]
        raise HTTPException(404)

    @app.get("/arena/{kind}/{ref_id}", response_class=HTMLResponse)
    async def arena_page(request: Request, kind: str, ref_id: int):
        deck, title = await _deck_for(kind, ref_id)
        try:
            result = await arena.export(svc.scryfall, deck)
        except ExternalError as exc:
            return render(request, "message.html", title="MTG Arena",
                          message=f"Scryfall n'a pas pu répondre, réessaie dans un instant ({exc}).")
        return render(request, "arena.html", title=title, arena=result, back_url=_parent_url(kind, ref_id),
                      back_label=title)

    @app.get("/practice/{kind}/{ref_id}", response_class=HTMLResponse)
    async def practice_page(request: Request, kind: str, ref_id: int):
        deck, title = await _deck_for(kind, ref_id)

        def card(e):
            c = e.card or {}
            return {"name": c.get("name_fr") or e.name, "en": e.name, "img": c.get("image_url"),
                    "type": (c.get("type_line") or "").split("//")[0], "cmc": c.get("cmc") or 0,
                    "cost": c.get("mana_cost") or "", "qty": e.quantity}
        data = {"title": title, "commanders": [card(e) for e in deck.commanders],
                "library": [card(e) for e in deck.board("main") if e.card]}
        return render(request, "practice.html", title=title, deck_json=_json_script(data),
                      back_url=_parent_url(kind, ref_id), back_label=title)

    # --- PWA ----------------------------------------------------------------------------------------

    @app.get("/manifest.webmanifest")
    def manifest() -> JSONResponse:
        return JSONResponse({
            "name": "CardBrain", "short_name": "CardBrain", "lang": "fr", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#121211", "theme_color": "#121211",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        }, media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker() -> Response:
        body = (HERE / "static" / "sw.js").read_text(encoding="utf-8").replace("__VERSION__", running_version.get("commit") or "dev")
        return Response(body, media_type="text/javascript", headers={"Service-Worker-Allowed": "/"})

    @app.get("/prices", response_class=HTMLResponse)
    def prices_page(request: Request, days: int = 7):
        days = days if days in (1, 7, 30, 90) else 7
        with db.tx() as conn:
            report = prices.report(conn, days=days, limit=12)
            report["movers"] = prices.movers(conn, days=days, limit=12, images=True)
            report["most_valuable"] = prices.most_valuable(conn, limit=12, images=True)
            report["valuable_in_binders"] = prices.most_valuable(conn, limit=12, binder_only=True, images=True)
            series = [{"day": s["day"], "value": s["value_eur"]} for s in prices.value_series(conn, days=3650)]
            wish = alerts.wishlist(conn)
            notes = alerts.notifications(conn, limit=20)
        return render(request, "prices.html", report=report, days=days, value_series_json=_json_script(series),
                      wishlist=wish, notes=notes)

    @app.get("/access", response_class=HTMLResponse)
    def access_page(request: Request, new_token_value: str | None = None):
        with db.tx() as conn:
            tokens = [dict(r) for r in conn.execute("SELECT * FROM api_tokens ORDER BY revoked, id DESC")]
            clients = [dict(r) for r in conn.execute(
                "SELECT c.client_id, c.client_name, c.created_at, c.revoked, "
                "(SELECT MAX(last_used_at) FROM oauth_tokens t WHERE t.client_id = c.client_id) AS last_used_at, "
                "(SELECT COUNT(*) FROM oauth_tokens t WHERE t.client_id = c.client_id AND t.revoked = 0) AS active "
                "FROM oauth_clients c ORDER BY c.revoked, c.created_at DESC")]
        return render(request, "access.html", tokens=tokens, clients=clients, new_token_value=new_token_value,
                      **SETTINGS_BACK)

    # --- settings ("Réglages" tab: a hub, then one page per topic) --------------------------------------

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        with db.tx() as conn:
            tokens = conn.execute("SELECT COUNT(*) FROM api_tokens WHERE revoked = 0").fetchone()[0]
            clients = conn.execute("SELECT COUNT(*) FROM oauth_clients WHERE revoked = 0").fetchone()[0]
            last_run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
            alert_cfg = alerts.get_settings(conn)
        return render(request, "settings.html", tokens=tokens, clients=clients, mythic=_mythic_state(),
                      last_run=dict(last_run) if last_run else None, devices=svc.push.count(),
                      alert_cfg=alert_cfg, running=running_version)

    @app.get("/settings/mythic", response_class=HTMLResponse)
    def settings_mythic(request: Request):
        return render(request, "settings_mythic.html", mythic=_mythic_state(), journal=svc.mythic.journal(15),
                      snippet=EXPORT_SNIPPET, **SETTINGS_BACK)

    @app.get("/settings/sync", response_class=HTMLResponse)
    def settings_sync(request: Request):
        with db.tx() as conn:
            runs = [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 20")]
        return render(request, "settings_sync.html", runs=runs, mythic_ready=svc.mythic.writer.configured,
                      **SETTINGS_BACK)

    @app.get("/settings/alerts", response_class=HTMLResponse)
    def settings_alerts(request: Request):
        with db.tx() as conn:
            alert_cfg = alerts.get_settings(conn)
            backfilled = conn.execute("SELECT value FROM app_settings WHERE key = 'mtgjson_backfill'").fetchone()
        return render(request, "settings_alerts.html", alert_cfg=alert_cfg, devices=svc.push.count(),
                      backfilled=backfilled[0] if backfilled else None, backfilling=svc.enricher.running_backfill,
                      **SETTINGS_BACK)

    # --- actions ----------------------------------------------------------------------------------

    @app.post("/sources", dependencies=[Depends(check_csrf)])
    async def add_source(url: str = Form(...)):
        try:
            link = parse_link(url)
        except InvalidLinkError as exc:
            return back(err=str(exc))
        with db.tx() as conn:
            source_id, created = store.add_source(conn, link)
        sync.start_background([source_id], trigger="add")
        return back(ok="Lien ajouté, synchronisation lancée." if created else "Ce lien existe déjà, resynchronisation lancée.")

    @app.post("/sources/{source_id}/sync", dependencies=[Depends(check_csrf)])
    async def sync_source(source_id: int):
        sync.start_background([source_id], trigger="manual")
        return back(ok="Synchronisation lancée.")

    @app.post("/sources/{source_id}/delete", dependencies=[Depends(check_csrf)])
    def delete_source(source_id: int):
        with db.tx() as conn:
            row = conn.execute("SELECT url FROM sources WHERE id = ?", (source_id,)).fetchone()
            store.delete_source(conn, source_id)
        if row:
            svc.mythic.ignore_source(row["url"])  # the automatic discovery will not add it back
        return back(ok="Source retirée (elle ne sera pas réajoutée par la découverte automatique).")

    @app.post("/sources/{source_id}/link", dependencies=[Depends(check_csrf)])
    async def source_link(source_id: int):
        try:
            result = await svc.mythic.link_collection(str(source_id))
        except MythicError as exc:
            return back(f"/sources/{source_id}", err=str(exc))
        msg = "Cartes prises dans tes classeurs (exemplaires libres) : synchronisation en cours."
        if result.get("pull_list_url"):
            msg += " Liste des cartes à sortir des classeurs disponible dans Mythic."
        return back(f"/sources/{source_id}", ok=msg)

    @app.post("/discover", dependencies=[Depends(check_csrf)])
    async def discover():
        try:
            result = await svc.mythic.discover(apply=True)
        except MythicError as exc:
            return back(err=str(exc))
        if result.get("warning"):
            return back(err=result["warning"])
        names = ", ".join(x["name"] for x in result["new"][:8])
        if not result["added"]:
            return back(ok=f"Rien de nouveau : {result['already_tracked']} decks et classeurs déjà suivis.")
        return back(ok=f"{result['added']} ajouté(s) : {names}. Synchronisation en cours ; la découverte se fera "
                       "ensuite chaque jour.")

    @app.post("/sync", dependencies=[Depends(check_csrf)])
    async def sync_all(from_page: str = Form("")):
        started = sync.start_background(trigger="manual")
        target = "/settings/sync" if from_page == "settings" else "/"
        return back(target, ok="Synchronisation complète lancée.") if started else \
            back(target, err="Une synchronisation est déjà en cours.")

    @app.post("/tokens", dependencies=[Depends(check_csrf)])
    def create_token(request: Request, name: str = Form(...), allow_write: bool = Form(False)):
        token = new_token(STATIC_TOKEN_PREFIX)
        scopes = [SCOPE_READ] + ([SCOPE_WRITE] if allow_write else [])
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO api_tokens (name, token_hash, prefix, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                (name.strip()[:80] or "token", hash_token(token), token[:8], " ".join(scopes), utcnow()),
            )
        # Shown once, never stored in clear.
        return access_page(request, new_token_value=token)

    @app.post("/tokens/{token_id}/revoke", dependencies=[Depends(check_csrf)])
    def revoke_token(token_id: int):
        with db.tx() as conn:
            conn.execute("UPDATE api_tokens SET revoked = 1 WHERE id = ?", (token_id,))
        return back("/access", ok="Token révoqué.")

    @app.post("/clients/{client_id}/revoke", dependencies=[Depends(check_csrf)])
    def revoke_client(client_id: str):
        with db.tx() as conn:
            conn.execute("UPDATE oauth_clients SET revoked = 1 WHERE client_id = ?", (client_id,))
            conn.execute("UPDATE oauth_tokens SET revoked = 1 WHERE client_id = ?", (client_id,))
        return back("/access", ok="Client OAuth révoqué : il devra se reconnecter.")

    @app.get("/system", response_class=HTMLResponse)
    def system_page(request: Request):
        info = updates.status(settings)
        busy = info["pending_request"] or (info["status"] or {}).get("state") in updates.BUSY_STATES
        return render(request, "system.html", info=info, busy=busy, running=running_version,
                      enrich=svc.enricher.status(), **SETTINGS_BACK)

    @app.post("/system/enrich", dependencies=[Depends(check_csrf)])
    async def system_enrich():
        async def run():
            await svc.enricher.enrich_library(max_age_days=0)
            await svc.enricher.snapshot_prices()
            await svc.enricher.fetch_french(limit=5000)
            await svc.enricher.refresh_tags(force=True)
        task = asyncio.create_task(run())
        background.add(task)
        task.add_done_callback(background.discard)
        return back("/system", ok="Rafraîchissement Scryfall lancé (quelques minutes pour les tags).")

    @app.post("/system/update", dependencies=[Depends(check_csrf)])
    def system_update(action: str = Form("update")):
        try:
            updates.request(settings, "check" if action == "check" else "update")
        except RuntimeError as exc:
            return back("/system", err=str(exc))
        msg = ("Recherche de mises à jour lancée." if action == "check"
               else "Mise à jour lancée : le service va redémarrer, recharge la page dans une minute.")
        return back("/system", ok=msg)

    # --- wishlist, alerts, push -------------------------------------------------------------------

    @app.post("/wishlist", dependencies=[Depends(check_csrf)])
    async def wishlist_add(card: str = Form(...), target: str = Form("")):
        target_eur = float(target.replace(",", ".")) if target.strip() else None
        with db.tx() as conn:
            row = conn.execute("SELECT * FROM oracle_cards WHERE name = ? COLLATE NOCASE OR name_fr = ? COLLATE NOCASE "
                               "LIMIT 1", (card.strip(), card.strip())).fetchone()
        data = dict(row) if row else None
        if not data:
            try:
                data = await svc.scryfall.named(card.strip())
            except Exception:
                data = None
            if not data:
                return back("/prices", err=f"Carte introuvable : {card}")
            with db.tx() as conn:
                upsert_oracle_cards(conn, [data])
        with db.tx() as conn:
            alerts.wishlist_add(conn, data, target_eur, None)
        return back("/prices", ok=f"{data.get('name_fr') or data['name']} ajoutée à la liste de souhaits.")

    @app.post("/wishlist/{wish_id}/delete", dependencies=[Depends(check_csrf)])
    def wishlist_delete(wish_id: int):
        with db.tx() as conn:
            alerts.wishlist_remove(conn, str(wish_id))
        return back("/prices", ok="Retirée de la liste de souhaits.")

    @app.post("/alerts/settings", dependencies=[Depends(check_csrf)])
    def alert_settings(card_pct: float = Form(...), card_min_eur: float = Form(...), value_pct: float = Form(...)):
        with db.tx() as conn:
            alerts.set_settings(conn, alert_card_pct=card_pct, alert_card_min_eur=card_min_eur, alert_value_pct=value_pct)
        return back("/settings/alerts", ok="Seuils d'alerte enregistrés.")

    @app.post("/alerts/read", dependencies=[Depends(check_csrf)])
    def alerts_read():
        with db.tx() as conn:
            alerts.mark_read(conn)
        return back("/prices")

    @app.post("/alerts/test", dependencies=[Depends(check_csrf)])
    async def alerts_test():
        note = {"title": "CardBrain", "body": "Les notifications fonctionnent sur cet appareil.", "url": "/prices"}
        sent = await asyncio.to_thread(svc.push.send, [note])
        return back("/settings/alerts", ok=f"Notification de test envoyée à {sent} appareil(s).") if sent else \
            back("/settings/alerts", err="Aucun appareil abonné : active d'abord les notifications.")

    @app.post("/prices/backfill", dependencies=[Depends(check_csrf)])
    async def prices_backfill():
        task = asyncio.create_task(svc.enricher.backfill_history(settings.data_dir))
        background.add(task)
        task.add_done_callback(background.discard)
        return back("/settings/alerts", ok="Import de l'historique lancé (quelques minutes).")

    @app.get("/api/push/key")
    def push_key() -> JSONResponse:
        return JSONResponse({"key": svc.push.public_key()})

    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request) -> JSONResponse:
        cookie = request.cookies.get(CSRF_COOKIE)
        header = request.headers.get("x-csrf-token", "")
        if not cookie or not constant_time_equals(cookie, header):
            raise HTTPException(status_code=403, detail="Jeton CSRF invalide")
        try:
            svc.push.subscribe(await request.json())
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "devices": svc.push.count()})

    # --- purchase watch ("Achat": Vinted) -------------------------------------------------------------

    BUY_BACK = {"back_url": "/buy", "back_label": "Achat"}

    @app.get("/buy", response_class=HTMLResponse)
    def buy_page(request: Request):
        with db.tx() as conn:
            deals = buy.results(conn, "deal")
            needs = buy.results(conn, "need")
            scans = buy.scans(conn, 12)
            skipped = buy.skipped_summary(conn)
            criteria = buy.get_criteria(conn)
        state = svc.buy.status()
        watch = state["watch"] or {}
        # How often each targeted search comes round with the current budget (general searches go first).
        per_scan = max(1, criteria["requests_per_scan"] - min(len(criteria["broad_queries"]),
                                                              max(1, criteria["requests_per_scan"] // 2)))
        cycle_hours = -(-(watch.get("queries") or 0) // per_scan) * criteria["interval_hours"]
        return render(request, "buy.html", deals=deals, needs=needs, scans=scans, skipped=skipped,
                      criteria=criteria, state=state, cycle_hours=cycle_hours, langs=buy.LANGS)

    @app.get("/buy/criteria", response_class=HTMLResponse)
    def buy_criteria_page(request: Request):
        with db.tx() as conn:
            criteria = buy.get_criteria(conn)
        return render(request, "buy_criteria.html", criteria=criteria, langs=buy.LANGS, conditions=buy.MIN_CONDITIONS,
                      intervals=buy.INTERVALS, **BUY_BACK)

    @app.post("/buy/criteria", dependencies=[Depends(check_csrf)])
    async def buy_criteria_save(request: Request):
        form = await request.form()
        values = {key: form.get(key) for key in (
            "interval_hours", "requests_per_scan", "min_price", "max_price", "min_condition", "shipping_eur",
            "min_margin_eur", "min_margin_pct", "need_tolerance_pct", "broad_queries")}
        values.update({key: key in form for key in (
            "enabled", "allow_unknown_lang", "watch_decks", "watch_wishlist", "notify")})
        values["languages"] = form.getlist("languages")
        with db.tx() as conn:
            criteria = buy.set_criteria(conn, values)
        svc.buy.reevaluate_background()  # local only: no Vinted request
        msg = "Critères enregistrés, annonces déjà vues réévaluées."
        if criteria["enabled"]:
            msg += f" Recherche automatique toutes les {criteria['interval_hours']} h."
        return back("/buy/criteria", ok=msg)

    @app.post("/buy/scan", dependencies=[Depends(check_csrf)])
    async def buy_scan():  # async: the scan task needs the server's event loop
        started, message = svc.buy.start_background("manual")
        return back("/buy", ok=message) if started else back("/buy", err=message)

    @app.post("/buy/{listing_id}/dismiss", dependencies=[Depends(check_csrf)])
    def buy_dismiss(listing_id: int):
        svc.buy.dismiss(listing_id)
        return back("/buy", ok="Annonce masquée.")

    # --- Mythic Tools connection (writes) -------------------------------------------------------------

    def _mythic_state() -> dict[str, Any]:
        with db.tx() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'mythic_status'").fetchone()
        state = json.loads(row["value"]) if row else {}
        state["configured"] = svc.mythic.writer.configured
        return state

    def _save_mythic_state(status: dict[str, Any]) -> None:
        with db.tx() as conn:
            conn.execute("INSERT INTO app_settings (key, value) VALUES ('mythic_status', ?) "
                         "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                         (json.dumps({**status, "checked_at": utcnow()}, ensure_ascii=False),))

    @app.post("/mythic/session", dependencies=[Depends(check_csrf)])
    async def mythic_session(session: str = Form(...)):
        try:
            status = await svc.mythic.writer.import_session(session)
        except MythicError as exc:
            return back("/settings/mythic", err=str(exc))
        _save_mythic_state(status)
        if status.get("connected"):
            return back("/settings/mythic", ok=f"Connecté à Mythic Tools en tant que {status.get('username')}.")
        return back("/settings/mythic", err=status.get("message") or "Connexion à Mythic Tools non confirmée.")

    @app.post("/mythic/check", dependencies=[Depends(check_csrf)])
    async def mythic_check():
        try:
            status = await svc.mythic.writer.status()
        except MythicError as exc:
            status = {"connected": False, "message": str(exc)}
        _save_mythic_state(status)
        return back("/settings/mythic", ok=f"Connecté en tant que {status.get('username')}.") if status.get("connected") \
            else back("/settings/mythic", err=status.get("message") or "Non connecté.")

    @app.post("/mythic/forget", dependencies=[Depends(check_csrf)])
    def mythic_forget():
        svc.mythic.writer.forget()
        _save_mythic_state({"connected": False, "message": "Session supprimée."})
        return back("/settings/mythic", ok="Session Mythic Tools supprimée de CardBrain.")

    @app.post("/drafts/{draft_id}/mythic", dependencies=[Depends(check_csrf)])
    async def draft_to_mythic(draft_id: int, privacy: str = Form("unlisted")):
        if privacy not in ("unlisted", "private", "public"):
            privacy = "unlisted"
        try:
            result = await svc.mythic.push_draft(draft_id, privacy)
        except MythicError as exc:
            return back(f"/drafts/{draft_id}", err=str(exc))
        failed = result.get("failed_cards") or []
        msg = f"Deck créé dans Mythic Tools ({result.get('added', 0)} cartes importées, prises dans tes classeurs)."
        if result.get("warning"):
            msg += " " + result["warning"]
        if failed:
            msg += f" Non reconnues par Mythic : {', '.join(failed[:5])}."
        return back(f"/drafts/{draft_id}", ok=msg)

    # --- OAuth consent ------------------------------------------------------------------------------

    @app.get("/oauth/consent", response_class=HTMLResponse)
    def consent_page(request: Request):
        request_id = request.query_params.get("request", "")
        pending = provider.get_pending(request_id)
        if not pending:
            return render(request, "message.html", title="Demande expirée",
                          message="Cette demande d'autorisation est introuvable ou expirée. Relancez la connexion depuis Claude.")
        client, params = pending
        return render(request, "consent.html", request_id=request_id, client=client,
                      scopes=provider.requested_scopes(client, params),
                      redirect_host=urlparse(str(params.redirect_uri)).netloc)

    @app.post("/oauth/consent", dependencies=[Depends(check_csrf)])
    def consent_submit(request_id: str = Form(...), decision: str = Form(...), allow_write: bool = Form(False)):
        granted = [SCOPE_READ] + ([SCOPE_WRITE] if allow_write else [])
        target = provider.resolve_pending(request_id, approved=decision == "approve", granted_scopes=granted)
        if not target:
            return back(err="Demande d'autorisation expirée.")
        return RedirectResponse(target, status_code=303)

    return app


__all__ = ["build_admin_app", "ALL_SCOPES"]
