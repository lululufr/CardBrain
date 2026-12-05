"""Load a Mythic Tools page in headless Chromium and capture the JSON the web app itself requests.

Why a browser: api.mythic.tools rejects callers that are not the official web app, and share
links use short codes that only the app resolves to numeric ids. Letting the real page run and
reading its own API responses is the most robust approach and needs no undocumented credentials.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.async_api import Browser, Page, Playwright, Request, Response, Route, async_playwright

from .links import MythicLink

log = logging.getLogger(__name__)

API_HOST = "api.mythic.tools"
_DECK_API = re.compile(r"^/user/(\d+)/deck/(\d+)$")
_LIST_API = re.compile(r"^/user/(\d+)/list/(\d+)$")
_ROUTE_PATTERN = re.compile(r"^https://api\.mythic\.tools/user/\d+/(deck|list)/\d+(\?.*)?$")
LIST_PAGE_SIZE = 1000
MAX_LIST_PAGES = 50


class FetchError(RuntimeError):
    pass


@dataclass
class FetchResult:
    payload: dict[str, Any]
    formats: dict[str, Any] | None
    api_url: str


def _with_query(url: str, **overrides: Any) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({k: str(v) for k, v in overrides.items()})
    return urlunsplit(parts._replace(query=urlencode(query)))


def _without(url: str, *names: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in names]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _api_kind(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.hostname != API_HOST:
        return None
    if _DECK_API.match(parts.path):
        return "deck"
    if _LIST_API.match(parts.path):
        return "list"
    return None


class MythicFetcher:
    def __init__(self, headless: bool = True, timeout_seconds: int = 45):
        self.headless = headless
        self.timeout_seconds = timeout_seconds
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._browser:
            return
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=self.headless)

    async def stop(self) -> None:
        if self._browser:
            await self._browser.close()
            self._browser = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None

    async def fetch(self, link: MythicLink) -> FetchResult:
        # One page at a time: keeps the load on mythic.tools low and the memory footprint small.
        async with self._lock:
            await self.start()
            assert self._browser
            context = await self._browser.new_context(locale="en-US")
            try:
                page = await context.new_page()
                return await self._capture(page, link)
            finally:
                await context.close()

    async def _capture(self, page: Page, link: MythicLink) -> FetchResult:
        loop = asyncio.get_running_loop()
        main: asyncio.Future[tuple[Response, Any]] = loop.create_future()
        formats: dict[str, Any] = {}

        async def widen_request(route: Route) -> None:
            # Ask the app's own request for everything at once (all cards, basic lands included).
            url = route.request.url
            kind = _api_kind(url)
            if kind == "list":
                url = _with_query(url, page=1, limit=LIST_PAGE_SIZE, ignore_basic_lands="false")
            elif kind == "deck":
                # Collection markers (owned, free in a binder, in another deck…) are only sent without
                # ignore_collection, which a display setting of the app can turn on.
                url = _without(_with_query(url, ignore_basic_lands="false"), "ignore_collection")
            await route.continue_(url=url)

        async def on_response(response: Response) -> None:
            parts = urlsplit(response.url)
            if parts.hostname != API_HOST or response.request.method != "GET":
                return
            try:
                if parts.path == "/formats" and response.ok:
                    formats["payload"] = await response.json()
                    return
                kind = _api_kind(response.url)
                if kind != link.kind or main.done():
                    return
                if not response.ok:
                    main.set_exception(FetchError(_status_message(response.status)))
                    return
                main.set_result((response, await response.json()))
            except Exception as exc:  # body unreadable, invalid JSON...
                if not main.done():
                    main.set_exception(FetchError(f"Réponse illisible de Mythic Tools : {exc}"))

        await page.route(_ROUTE_PATTERN, widen_request)
        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))

        try:
            await page.goto(link.url, wait_until="domcontentloaded", timeout=self.timeout_seconds * 1000)
            response, payload = await asyncio.wait_for(main, timeout=self.timeout_seconds)
        except TimeoutError as exc:
            raise FetchError(
                "Mythic Tools n'a renvoyé aucune donnée pour ce lien (lien privé, supprimé, ou site indisponible)."
            ) from exc

        if link.kind == "list":
            payload = await self._fetch_remaining_pages(page, response.request, payload)

        # Give the /formats call a brief chance to land; it is optional.
        if link.kind == "deck" and "payload" not in formats:
            await asyncio.sleep(0.5)
        return FetchResult(payload=payload, formats=formats.get("payload"), api_url=response.url)

    async def _fetch_remaining_pages(self, page: Page, first: Request, payload: dict[str, Any]) -> dict[str, Any]:
        data = payload.get("list") or {}
        pagination = data.get("pagination") or {}
        page_no = 1
        while pagination.get("has_next") and page_no < MAX_LIST_PAGES:
            page_no += 1
            url = _with_query(first.url, page=page_no)
            resp = await page.request.get(url, headers=await first.all_headers())
            if not resp.ok:
                raise FetchError(f"Page {page_no} de la liste : {_status_message(resp.status)}")
            nxt = (await resp.json()).get("list") or {}
            data.setdefault("cards", []).extend(nxt.get("cards") or [])
            pagination = nxt.get("pagination") or {}
        return payload


def _status_message(status: int) -> str:
    if status in (401, 403):
        return f"Accès refusé par Mythic Tools (HTTP {status}) : le deck ou la liste n'est probablement pas partagé."
    if status == 404:
        return "Deck ou liste introuvable sur Mythic Tools (HTTP 404)."
    return f"Mythic Tools a répondu HTTP {status}."
