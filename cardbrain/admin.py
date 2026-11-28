"""Admin web UI (keep it behind the bastion): manage links, syncs, access tokens and OAuth consent."""

from __future__ import annotations

import asyncio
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

from . import library, store, updates
from .config import Settings
from .db import Database, utcnow
from .mythic.links import InvalidLinkError, parse_link
from .oauth import CardBrainOAuthProvider
from .security import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE, STATIC_TOKEN_PREFIX, constant_time_equals, hash_token, new_token
from .external.scryfall import TAGS
from .query import QueryError
from .services import Services

HERE = Path(__file__).parent
CSRF_COOKIE = "cb_csrf"
SCOPE_LABELS = {SCOPE_READ: "Lire la bibliothèque et les decks", SCOPE_WRITE: "Modifier les decks (à venir)"}
SYMBOL_URL = "https://svgs.scryfall.io/card-symbols/{}.svg"
LIBRARY_CHIPS = [
    ("Commandants", "is:commander"), ("Ramp", "otag:ramp"), ("Pioche", "otag:draw or otag:card-advantage"),
    ("Removal", "otag:removal"), ("Wipes", "otag:board-wipe"), ("Contresorts", "otag:counterspell"),
    ("Tuteurs", "otag:tutor"), ("Game changers", "is:gamechanger"), ("Dans un classeur", "in:binder"),
    ("Créatures ≤ 3", "t:creature mv<=3"), ("Terrains", "t:land -t:basic"), ("Les plus jouées", "order:edhrec"),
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


def _section(path: str) -> str:
    for prefix, name in (("/library", "library"), ("/access", "access"), ("/oauth", "access"), ("/system", "system")):
        if path.startswith(prefix):
            return name
    return "sources"


def build_admin_app(svc: Services) -> FastAPI:
    settings, db, provider, sync = svc.settings, svc.db, svc.provider, svc.sync
    app = FastAPI(title="CardBrain admin", docs_url=None, redoc_url=None, openapi_url=None)
    running_version = updates.version()
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["scope_labels"] = SCOPE_LABELS
    templates.env.globals["tag_labels"] = TAGS
    templates.env.filters["mana"] = mana_html
    templates.env.filters["identity"] = identity_html

    redirect_origins = sorted({
        f"{urlparse(u).scheme}://{urlparse(u).netloc}" for u in settings.redirect_uri_allowlist
    })
    csp = (
        "default-src 'self'; img-src 'self' data: https://*.scryfall.io https://mythictools.io; "
        "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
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
        return templates.TemplateResponse(
            request, name, {"csrf": csrf_token(request), "settings": settings, "sync_running": sync.running,
                            "app_version": running_version, "update_state": update_state,
                            "active": _section(request.url.path), **ctx}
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
            runs = [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 8")]
        return render(request, "index.html", sources=sources, stats=stats, runs=runs)

    @app.get("/sources/{source_id}", response_class=HTMLResponse)
    async def source_detail(request: Request, source_id: int):
        with db.tx() as conn:
            contents = library.get_source_contents(conn, source_id, images=True)
        if not contents or contents.get("id") != source_id:
            raise HTTPException(404)
        analysis = None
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
        return render(request, "source.html", src=contents, analysis=analysis, commander_img=commander_img)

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
        return render(request, "library.html", result=result, q=q, page=page, limit=limit, query_error=error,
                      chips=LIBRARY_CHIPS)

    @app.get("/access", response_class=HTMLResponse)
    def access_page(request: Request, new_token_value: str | None = None):
        with db.tx() as conn:
            tokens = [dict(r) for r in conn.execute("SELECT * FROM api_tokens ORDER BY revoked, id DESC")]
            clients = [dict(r) for r in conn.execute(
                "SELECT c.client_id, c.client_name, c.created_at, c.revoked, "
                "(SELECT MAX(last_used_at) FROM oauth_tokens t WHERE t.client_id = c.client_id) AS last_used_at, "
                "(SELECT COUNT(*) FROM oauth_tokens t WHERE t.client_id = c.client_id AND t.revoked = 0) AS active "
                "FROM oauth_clients c ORDER BY c.revoked, c.created_at DESC")]
        return render(request, "access.html", tokens=tokens, clients=clients, new_token_value=new_token_value)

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
            store.delete_source(conn, source_id)
        return back(ok="Source supprimée.")

    @app.post("/sync", dependencies=[Depends(check_csrf)])
    async def sync_all():
        started = sync.start_background(trigger="manual")
        return back(ok="Synchronisation complète lancée.") if started else back(err="Une synchronisation est déjà en cours.")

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
                      enrich=svc.enricher.status())

    background: set[asyncio.Task] = set()

    @app.post("/system/enrich", dependencies=[Depends(check_csrf)])
    async def system_enrich():
        async def run():
            await svc.enricher.enrich_library(max_age_days=0)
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
