"""JSON API of the iPhone app (Rangement), served on the public listener next to MCP, under /app/v1.

Auth: `Authorization: Bearer <token>`, a static token made in the admin (Claude → « Connecter l'app iPhone »: scopes
read + storage). Reading needs cardbrain:read; describing the storage (types, containers) needs cardbrain:storage.
Nothing here writes to Mythic Tools. CORS is open: the API takes a bearer token only, never a cookie.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import storage, updates
from .security import SCOPE_READ, SCOPE_STORAGE
from .services import Services

API_VERSION = 1
MAX_BODY = 64 * 1024


def _error(status: int, error: str, message: str) -> JSONResponse:
    return JSONResponse({"error": error, "message": message}, status_code=status)


def build_app_api(svc: Services) -> Starlette:
    db = svc.db

    def endpoint(scope: str, fn: Callable[..., Any], body: bool = False) -> Callable[[Request], Awaitable[Response]]:
        """Check the bearer token for `scope`, then run `fn(conn, request[, data])` in a worker thread and
        answer its result as JSON (None → 404). Storage refusals → 400, unknown ids → 404."""
        async def handler(request: Request) -> Response:
            header = request.headers.get("authorization", "")
            token = header[7:].strip() if header[:7].lower() == "bearer " else ""
            access = await svc.provider.load_access_token(token) if token else None
            if access is None:
                return _error(401, "unauthorized", "Jeton absent ou révoqué : reconnecte l'app depuis l'admin.")
            if scope not in access.scopes:
                return _error(403, "forbidden", "Ce jeton ne permet pas de modifier le rangement : crée le jeton "
                                                "depuis « Connecter l'app iPhone » dans l'admin.")
            data = None
            if body:
                raw = await request.body()
                if len(raw) > MAX_BODY:
                    return _error(413, "too_large", "Requête trop grosse.")
                try:
                    data = json.loads(raw or b"{}")
                except ValueError:
                    return _error(400, "invalid_json", "JSON invalide.")
                if not isinstance(data, dict):
                    return _error(400, "invalid_json", "Un objet JSON est attendu.")

            def run() -> Any:
                with db.tx() as conn:
                    args = (conn, request, data) if body else (conn, request)
                    return fn(*args, access=access)
            try:
                result = await asyncio.to_thread(run)
            except storage.StorageError as exc:
                return _error(400, "invalid", str(exc))
            except LookupError:
                return _error(404, "not_found", "Introuvable.")
            if result is None:
                return _error(404, "not_found", "Introuvable.")
            return JSONResponse(result)
        return handler

    def _id(request: Request, key: str = "id") -> int:
        try:
            return int(request.path_params[key])
        except (KeyError, ValueError):
            raise LookupError(key) from None

    # --- reading ---------------------------------------------------------------------------------------------

    def me(conn, request, access):
        last = conn.execute("SELECT finished_at FROM sync_runs WHERE status != 'running' "
                            "ORDER BY id DESC LIMIT 1").fetchone()
        return {"server": "CardBrain", "api": API_VERSION, "version": updates.version().get("commit"),
                "can_edit": SCOPE_STORAGE in access.scopes, "last_sync": last["finished_at"] if last else None}

    def plan(conn, request, access):
        return storage.plan(conn)

    def options(conn, request, access):
        return storage.options()

    def types(conn, request, access):
        return {"types": storage.list_types(conn)}

    def container(conn, request, access):
        return storage.container_detail(conn, _id(request))

    def route(conn, request, access):
        return storage.build_route(conn, _id(request))

    def put_away(conn, request, access):
        return storage.put_away(conn, _id(request))

    def cards(conn, request, access):
        query = (request.query_params.get("q") or "").strip()[:80]
        return {"query": query, "cards": storage.where_is(conn, query)}

    # --- describing the storage ------------------------------------------------------------------------------

    def create_type(conn, request, data, access):
        return storage.save_type(conn, data)

    def update_type(conn, request, data, access):
        return storage.save_type(conn, data, _id(request))

    def delete_type(conn, request, data, access):
        storage.delete_type(conn, _id(request))
        return {"deleted": True}

    def create_container(conn, request, data, access):
        return storage.container_detail(conn, storage.save_container(conn, data))

    def update_container(conn, request, data, access):
        return storage.container_detail(conn, storage.save_container(conn, data, _id(request)))

    def delete_container(conn, request, data, access):
        storage.delete_container(conn, _id(request))
        return {"deleted": True}

    def move_container(conn, request, data, access):
        try:
            position = int(data.get("position"))
        except (TypeError, ValueError):
            raise storage.StorageError("Position : un nombre.") from None
        storage.move_container(conn, _id(request), position)
        return storage.plan(conn)

    read, write = SCOPE_READ, SCOPE_STORAGE
    routes = [
        Route("/me", endpoint(read, me)),
        Route("/plan", endpoint(read, plan)),
        Route("/options", endpoint(read, options)),
        Route("/types", endpoint(read, types)),
        Route("/types", endpoint(write, create_type, body=True), methods=["POST"]),
        Route("/types/{id}", endpoint(write, update_type, body=True), methods=["PUT"]),
        Route("/types/{id}", endpoint(write, delete_type, body=True), methods=["DELETE"]),
        Route("/containers", endpoint(write, create_container, body=True), methods=["POST"]),
        Route("/containers/{id}", endpoint(read, container)),
        Route("/containers/{id}", endpoint(write, update_container, body=True), methods=["PUT"]),
        Route("/containers/{id}", endpoint(write, delete_container, body=True), methods=["DELETE"]),
        Route("/containers/{id}/move", endpoint(write, move_container, body=True), methods=["POST"]),
        Route("/decks/{id}/route", endpoint(read, route)),
        Route("/decks/{id}/put-away", endpoint(read, put_away)),
        Route("/cards", endpoint(read, cards)),
    ]
    return Starlette(routes=routes, middleware=[Middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"], max_age=600)])
