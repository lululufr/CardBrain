"""Vinted catalog, read anonymously: the public search page, the same one any visitor gets.

No account, no login, no private API: one GET of https://www.vinted.fr/catalog?... returns up to 96 listings,
server-rendered as JSON in the page (Next.js "flight" data). Requests are spaced by several seconds and a refusal
(403/429) stops everything until the caller's pause is over.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx

from .http import USER_AGENT, ExternalError

log = logging.getLogger(__name__)

# Loisirs et collections > Cartes à collectionner > Cartes à collectionner à l'unité.
SINGLE_CARDS_CATALOG = 4875
PER_PAGE = 96

_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_ITEM = re.compile(r'"productItem"\s*:\s*\{')
_PAGINATION = re.compile(r'"pagination"\s*:\s*(\{[^{}]*\})')


class VintedBlocked(ExternalError):
    """Vinted refused the request (rate limit or bot protection): stop and wait."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Listing:
    id: int
    title: str
    url: str
    price_eur: float
    total_eur: float  # price + Vinted buyer protection fee (shipping not included)
    currency: str
    photo_url: str | None = None
    brand: str | None = None
    condition: str | None = None
    seller_id: int | None = None
    favourites: int = 0


@dataclass
class SearchPage:
    listings: list[Listing] = field(default_factory=list)
    total_entries: int | None = None
    total_pages: int | None = None


def _amount(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        return float(value) if value not in (None, "", "$undefined") else None
    except (TypeError, ValueError):
        return None


def _photo(item: dict[str, Any]) -> str | None:
    if isinstance(item.get("thumbnailUrl"), str):
        return item["thumbnailUrl"]
    for photo in item.get("photos") or []:
        if isinstance(photo, dict) and isinstance(photo.get("url"), str):
            return photo["url"]
    return None


def _flight(html: str) -> str:
    """The page's Next.js data: the concatenated `self.__next_f.push([1, "..."])` strings (or the raw RSC text)."""
    chunks = _CHUNK.findall(html)
    if not chunks:
        return html
    out = []
    for chunk in chunks:
        try:
            out.append(json.loads(chunk))
        except ValueError:
            continue
    return "".join(out)


def parse_catalog(html: str, host: str) -> SearchPage:
    """Listings of a Vinted catalog page. Raises ExternalError when the page has no recognizable data."""
    flight = _flight(html)
    decoder = json.JSONDecoder()
    page = SearchPage()
    seen: set[int] = set()
    for m in _ITEM.finditer(flight):
        try:
            item, _ = decoder.raw_decode(flight, m.end() - 1)
        except ValueError:
            continue
        try:
            item_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        price = _amount(item.get("price"))
        if item_id in seen or price is None or not item.get("title") or not item.get("url"):
            continue
        seen.add(item_id)
        currency = (item.get("price") or {}).get("currencyCode") or "EUR"
        box = item.get("itemBox") if isinstance(item.get("itemBox"), dict) else {}
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        path = str(item["url"])
        page.listings.append(Listing(
            id=item_id,
            title=str(item["title"]).strip(),
            url=path if path.startswith("http") else f"https://{host}{path}",
            price_eur=price,
            total_eur=_amount(item.get("totalItemPrice")) or price,
            currency=currency,
            photo_url=_photo(item),
            brand=box.get("firstLine") if isinstance(box.get("firstLine"), str) else None,
            condition=box.get("secondLine") if isinstance(box.get("secondLine"), str) else None,
            seller_id=user.get("id") if isinstance(user.get("id"), int) else None,
            favourites=item.get("favouriteCount") if isinstance(item.get("favouriteCount"), int) else 0,
        ))
    m = _PAGINATION.search(flight)
    if m:
        try:
            info = json.loads(m.group(1))
            page.total_entries = info.get("total_entries")
            page.total_pages = info.get("total_pages")
        except ValueError:
            pass
    if not page.listings and page.total_entries is None:
        raise ExternalError("page Vinted illisible (le site a peut-être changé de format)")
    return page


class Vinted:
    """Anonymous reader of Vinted search pages, one request at a time, spaced by `min_interval` seconds."""

    def __init__(self, host: str = "www.vinted.fr", transport: httpx.AsyncBaseTransport | None = None,
                 throttle: bool = True, min_interval: float = 6.0):
        self.host = host
        self.throttle = throttle
        self.min_interval = min_interval
        self.requests = 0  # since start, for the status page
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=10),
            # An honest client name: CardBrain does not pretend to be a browser.
            headers={"User-Agent": USER_AGENT, "Accept": "text/html", "Accept-Language": "fr-FR,fr;q=0.9"},
            follow_redirects=True,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def search_url(self, query: str, *, page: int = 1, price_from: float | None = None,
                   price_to: float | None = None, catalog: int | None = SINGLE_CARDS_CATALOG) -> str:
        params: list[tuple[str, Any]] = [("search_text", query)]
        if catalog:
            params.append(("catalog[]", catalog))
        if price_from:
            params.append(("price_from", f"{price_from:g}"))
        if price_to:
            params.append(("price_to", f"{price_to:g}"))
        params.append(("order", "newest_first"))
        if page > 1:
            params.append(("page", page))
        return f"https://{self.host}/catalog?{urlencode(params)}"

    async def search(self, query: str, **kwargs: Any) -> SearchPage:
        url = self.search_url(query, **kwargs)
        async with self._lock:
            if self.throttle:
                wait = self._last + self.min_interval + random.uniform(0, 3) - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                resp = await self._client.get(url)
            except httpx.HTTPError as exc:
                raise ExternalError(f"Vinted injoignable ({exc.__class__.__name__})") from exc
            finally:
                self._last = time.monotonic()
                self.requests += 1
        if resp.status_code in (401, 403, 429):
            retry = resp.headers.get("Retry-After")
            try:
                retry_after = float(retry) if retry else None
            except ValueError:
                retry_after = None
            raise VintedBlocked(f"Vinted a refusé la requête (HTTP {resp.status_code})", retry_after)
        if resp.status_code >= 400:
            raise ExternalError(f"Vinted a répondu HTTP {resp.status_code}")
        page = parse_catalog(resp.text, self.host)
        log.info("vinted %r page %s: %s annonces", query, kwargs.get("page", 1), len(page.listings))
        return page
