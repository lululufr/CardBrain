"""Admin web UI (keep it behind the bastion): manage links, syncs, access tokens and OAuth consent."""

from __future__ import annotations

import base64
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import library, store, updates
from .config import Settings
from .db import Database, utcnow
from .mythic.links import InvalidLinkError, parse_link
from .oauth import CardBrainOAuthProvider
from .security import ALL_SCOPES, SCOPE_READ, SCOPE_WRITE, STATIC_TOKEN_PREFIX, constant_time_equals, hash_token, new_token
from .sync import SyncService

HERE = Path(__file__).parent
CSRF_COOKIE = "cb_csrf"
SCOPE_LABELS = {SCOPE_READ: "Lire la bibliothèque et les decks", SCOPE_WRITE: "Modifier les decks (à venir)"}


def build_admin_app(
    settings: Settings, db: Database, provider: CardBrainOAuthProvider, sync: SyncService
) -> FastAPI:
    app = FastAPI(title="CardBrain admin", docs_url=None, redoc_url=None, openapi_url=None)
    running_version = updates.version()
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals["scope_labels"] = SCOPE_LABELS

    redirect_origins = sorted({
        f"{urlparse(u).scheme}://{urlparse(u).netloc}" for u in settings.redirect_uri_allowlist
    })
    csp = (
        "default-src 'self'; img-src 'self' data: https://*.scryfall.io https://mythictools.io; "
        "style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        f"form-action 'self' {' '.join(redirect_origins)}"
    )

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if settings.admin_password and request.url.path != "/healthz":
            if not _basic_auth_ok(request.headers.get("authorization"), settings.admin_password):
                return Response(
                    "Authentification requise", status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="CardBrain", charset="UTF-8"'},
                )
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
                            "app_version": running_version, "update_state": update_state, **ctx}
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
    def source_detail(request: Request, source_id: int):
        with db.tx() as conn:
            contents = library.get_source_contents(conn, source_id)
        if not contents or contents.get("id") != source_id:
            raise HTTPException(404)
        return render(request, "source.html", src=contents)

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request, q: str = "", identity: str = "", type: str = "", page: int = 0):
        limit = 60
        with db.tx() as conn:
            result = library.search_library(
                conn, text=q or None, type_contains=type or None,
                color_identity_within=identity if identity else None, limit=limit, offset=max(page, 0) * limit,
            )
        return render(request, "library.html", result=result, q=q, identity=identity, type=type,
                      page=max(page, 0), limit=limit)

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
        return render(request, "system.html", info=info, busy=busy, running=running_version)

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


def _basic_auth_ok(header: str | None, password: str) -> bool:
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        user, _, given = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    return constant_time_equals(user, "admin") & constant_time_equals(given, password)


__all__ = ["build_admin_app", "ALL_SCOPES"]
