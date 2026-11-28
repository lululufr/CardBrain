"""Polite JSON HTTP client for the external services: per-host throttling + SQLite response cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..db import Database

USER_AGENT = "CardBrain/0.2 (+https://github.com/lululufr/CardBrain; self-hosted MTG deckbuilding helper)"

# Minimum delay between two requests to the same host (Scryfall asks for 50-100 ms).
MIN_INTERVAL = {
    "api.scryfall.com": 0.12,
    "json.edhrec.com": 0.5,
    "backend.commanderspellbook.com": 0.3,
}


class ExternalError(RuntimeError):
    """A third-party service failed or rejected the request (message is safe to show)."""


class NotFoundError(ExternalError):
    pass


class HttpClient:
    def __init__(self, db: Database, transport: httpx.AsyncBaseTransport | None = None, throttle: bool = True):
        self.db = db
        self.throttle = throttle
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=10),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
            transport=transport,
        )
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_json(self, url: str, params: dict[str, Any] | None = None, ttl: int | None = None) -> Any:
        return await self._request("GET", url, params=params, ttl=ttl)

    async def post_json(self, url: str, body: Any, ttl: int | None = None) -> Any:
        return await self._request("POST", url, body=body, ttl=ttl)

    # --- internals -----------------------------------------------------------------------------

    def _cache_key(self, method: str, url: str, params: Any, body: Any) -> str:
        raw = json.dumps([method, url, params, body], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _cache_get(self, key: str) -> Any | None:
        with self.db.tx() as conn:
            row = conn.execute("SELECT value FROM http_cache WHERE key = ? AND expires_at > ?", (key, time.time())).fetchone()
        return json.loads(row["value"]) if row else None

    def _cache_put(self, key: str, url: str, value: Any, ttl: int) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO http_cache (key, url, value, expires_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at",
                (key, url[:300], json.dumps(value, ensure_ascii=False), time.time() + ttl),
            )
            if secrets_roll() == 0:
                conn.execute("DELETE FROM http_cache WHERE expires_at < ?", (time.time(),))

    async def _throttle(self, host: str) -> None:
        if not self.throttle:
            return
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            wait = self._last.get(host, 0) + MIN_INTERVAL.get(host, 0.2) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last[host] = time.monotonic()

    async def _request(self, method: str, url: str, *, params: Any = None, body: Any = None, ttl: int | None) -> Any:
        key = self._cache_key(method, url, params, body)
        if ttl:
            cached = self._cache_get(key)
            if cached is not None:
                return cached
        host = urlsplit(url).hostname or ""
        for attempt in range(3):
            await self._throttle(host)
            try:
                resp = await self._client.request(method, url, params=params, json=body)
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise ExternalError(f"{host} injoignable ({exc.__class__.__name__})") from exc
                await asyncio.sleep(1 + attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == 2:
                    raise ExternalError(f"{host} a répondu HTTP {resp.status_code}")
                await asyncio.sleep(float(resp.headers.get("Retry-After", 1 + attempt)))
                continue
            if resp.status_code == 404:
                raise NotFoundError(_error_detail(resp) or f"introuvable sur {host}")
            if resp.status_code >= 400:
                raise ExternalError(f"{host} a refusé la requête (HTTP {resp.status_code}) : {_error_detail(resp)}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise ExternalError(f"{host} a renvoyé une réponse illisible") from exc
            if ttl:
                self._cache_put(key, url, data, ttl)
            return data
        raise ExternalError(f"{host} indisponible")


def _error_detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(data, dict):
        return str(data.get("details") or data.get("detail") or data.get("error") or "")[:300]
    return ""


_counter = 0


def secrets_roll() -> int:
    """Cheap modulo counter: purge expired cache rows every 200 writes."""
    global _counter
    _counter = (_counter + 1) % 200
    return _counter
