"""Write to Mythic Tools by driving the real web app with the user's own session.

Mythic Tools signs its web API calls client-side (its official API needs a key granted by its team), so
CardBrain does not call that API directly: it opens mythic.tools in a headless browser logged in as the user
and clicks through the same screens a person would (create deck → import list → Collection Status…).
The site signs its own requests.

The session comes from the user's browser (Firebase auth record exported with a bookmarklet) and lives
only in a private browser profile under the data directory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout

log = logging.getLogger(__name__)

SITE = "https://mythic.tools"
API = "https://api.mythic.tools"
PRIVACY_LABELS = {"private": "Private", "unlisted": "Unlisted", "shared": "Shared", "public": "Public"}
DECK_URL = re.compile(r"^https://(?:www\.)?mythic\.tools/user/[A-Za-z0-9_-]+/deck/[A-Za-z0-9_-]+/?$")

# Run in the user's browser on mythic.tools: copies the Firebase session record to the clipboard.
EXPORT_SNIPPET = (
    "(()=>{const r=indexedDB.open('firebaseLocalStorageDb');r.onsuccess=()=>{const q=r.result"
    ".transaction('firebaseLocalStorage','readonly').objectStore('firebaseLocalStorage').getAll();"
    "q.onsuccess=async()=>{if(!q.result.length){alert('Pas de session : connecte-toi sur mythic.tools puis relance.');"
    "return}const t=JSON.stringify({cardbrain:'mythic-session',v:2,records:q.result,user:localStorage.getItem('user')});"
    "try{await navigator.clipboard.writeText(t);alert('Session Mythic copiee : colle-la dans CardBrain.')}"
    "catch(e){prompt('Copie ce texte dans CardBrain :',t)}}}})()"
)


class MythicError(RuntimeError):
    """Readable error for the user/Claude."""


class NotLoggedIn(MythicError):
    pass


class _CardGuard:
    """Lets a request of the deck page through only if every deck card it acts on (list_card_id) is one of the card
    CardBrain is acting on, as the page's own read of the deck lists them; anything else is blocked (aborted)."""

    def __init__(self, method: str, ids_of, blocked_text: str) -> None:
        self.method, self.ids_of, self.blocked_text = method, ids_of, blocked_text
        self.allowed: set[int] = set()
        self.blocked: list[list[int]] = []

    def allow(self, ids: set[int]) -> None:
        self.allowed, self.blocked = set(ids), []

    async def handle(self, route) -> None:
        if route.request.method != self.method:
            await route.fallback()
            return
        try:
            ids = [int(i) for i in self.ids_of(route.request.post_data_json or {})]
        except Exception:
            ids = []
        if ids and set(ids) <= self.allowed:
            await route.fallback()
        else:
            self.blocked.append(ids)
            log.warning("blocked %s %s on %s (expected one of %s)", self.method, route.request.url, ids,
                        sorted(self.allowed))
            await route.abort()

    def check(self, name: str) -> None:
        if self.blocked:
            raise MythicError(f"Mythic visait une autre carte que « {name} » : {self.blocked_text}")


def _removal_guard() -> _CardGuard:
    return _CardGuard("POST", lambda body: [c["list_card_id"] for c in body.get("cards") or []],
                      "retrait bloqué, rien n'a été retiré")


def _take_guard() -> _CardGuard:
    return _CardGuard("PUT", lambda body: [c["old"]["list_card_id"] for c in body.get("cards") or []],
                      "prise bloquée, rien n'a été pris")


@dataclass
class ImportResult:
    added: int
    failed: list[str]


# Global lists Mythic creates for every user that do not hold owned cards.
NOT_OWNED_LISTS = {"wants", "recent", "wishlist"}
COLLECTION_STATUS = re.compile(r"^\s*Collection Status\s*$")
LINK_PUT = re.compile(r"/user/lists/\d+/collection(\?|$)")
# The deck's own ⋮ menu (Import, Collection Status, Delete…). Every card row of the deck page has a ⋮ too,
# titled "Actions" (component DeckCardEllipsisMenu): never take one of those for the deck menu.
DECK_MENU = "button:has(svg.fa-ellipsis-vertical):not([title='Actions'])"
REMOVE = re.compile(r"^\s*Remove\s*$")
DELETE = re.compile(r"^\s*Delete\s*$")
CARDS_REMOVE = re.compile(r"/user/lists/\d+/cards/remove(\?|$)")
# The deck page's own read of the deck: GET api.mythic.tools/user/{uid}/deck/{id}?… (lists main/sideboard/maybeboard)
DECK_READ = re.compile(r"^https://api\.mythic\.tools/user/[^/?]+/deck/\d+(\?|$)")
BOARD_TITLES = {"sideboard": "Sideboard", "maybeboard": "Maybeboard"}

# Marks (data-cardbrain-row) the row of the deck page showing one of `names` on `board`: the deepest element whose
# text (or image alt) is the name, then its nearest ancestor holding exactly one card "Actions" button. The deck page
# lists the main deck, then the Sideboard and Maybeboard sections (h3 headers): a row's board is the last such
# header before it. Returns how many rows show the card on that board (0: not shown, e.g. a folded section).
FIND_ROW_JS = """([names, board, titles]) => {
  const wanted = new Set(names.map(n => n.trim().toLowerCase()));
  for (const el of document.querySelectorAll('[data-cardbrain-row]')) el.removeAttribute('data-cardbrain-row');
  for (const el of document.querySelectorAll('[data-cardbrain-hit]')) el.removeAttribute('data-cardbrain-hit');
  const headers = [...document.querySelectorAll('h3')].filter(h => titles[h.textContent.trim()]);
  const boardOf = (row) => {
    let found = 'main';
    for (const h of headers) if (h.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING) found = titles[h.textContent.trim()];
    return found;
  };
  const rows = [], hits = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('[role=dialog], .deck-card-ellipsis-menu')) continue;
    const text = (el.tagName === 'IMG' ? el.getAttribute('alt') || '' : el.textContent || '').trim().toLowerCase();
    if (!wanted.has(text)) continue;
    if (el.tagName !== 'IMG' && [...el.children].some(c => (c.textContent || '').trim().toLowerCase() === text)) continue;
    // Image stacks: the card's own tile, whether or not its ⋮ is shown (only the last tile of a stack and the one
    // brought to the front have one). List view: the closest block holding exactly one ⋮.
    let row = el.closest('.deck-card-stack-item');
    if (!row) {
      row = el.parentElement;
      while (row && row !== document.body && !row.querySelector('button[title="Actions"]')) row = row.parentElement;
      if (!row || row === document.body || row.querySelectorAll('button[title="Actions"]').length !== 1) continue;
    }
    if (!rows.includes(row) && boardOf(row) === board) { rows.push(row); hits.push(el); }
  }
  if (rows.length) { rows[0].setAttribute('data-cardbrain-row', '1'); hits[0].setAttribute('data-cardbrain-hit', '1'); }
  return rows.length;
}"""

# Mythic shows the card under the mouse in its preview panel (DeckCardPreview, stays on the last card hovered): the
# hover is sent to the card's own row/tile, from the outside in, as a browser would, without moving the pointer.
HOVER_JS = """() => {
  const row = document.querySelector('[data-cardbrain-row]');
  let el = document.querySelector('[data-cardbrain-hit]') || row;
  const chain = [];
  while (el) { chain.unshift(el); if (el === row) break; el = el.parentElement; }
  for (const e of chain) e.dispatchEvent(new MouseEvent('mouseenter', {bubbles: false}));
  if (chain.length) chain[chain.length - 1].dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
}"""

# The preview's "In deck only" status button, only if the preview's title names this card.
STATUS_JS = """([names]) => {
  for (const el of document.querySelectorAll('[data-cardbrain-status]')) el.removeAttribute('data-cardbrain-status');
  const seen = [];
  for (const span of document.querySelectorAll('span')) {
    if (span.textContent.trim() !== 'In deck only' || !span.parentElement) continue;
    const button = [...span.parentElement.children].find(c => c.tagName === 'BUTTON');
    if (!button) continue;
    let box = span.parentElement;
    while (box && box !== document.body && !box.querySelector('h3')) box = box.parentElement;
    const title = box && box !== document.body ? box.querySelector('h3').textContent.trim().toLowerCase() : '';
    if (names.some(n => title.includes(n))) { button.setAttribute('data-cardbrain-status', '1'); return {ok: true}; }
    seen.push(title);
  }
  return {ok: false, seen};
}"""


def deck_card_ids(payload: Any) -> dict[str, list[tuple[set[str], set[int]]]]:
    """Per board (main, sideboard, maybeboard), each card of the deck as Mythic sends it to its deck page: the names it
    may be shown under (English, printed, each face; lower case) and its list_card_ids. The commander is on main."""
    def ids(card: dict[str, Any]) -> set[int]:
        out = set()
        for v in [card.get("list_card_id"), *(card.get("list_card_ids") or [])]:
            v = v.get("list_card_id") if isinstance(v, dict) else v
            try:
                out.add(int(v))
            except (TypeError, ValueError):
                pass
        return out

    boards: dict[str, list[tuple[set[str], set[int]]]] = {}
    lists = payload.get("lists") if isinstance(payload, dict) else None
    for board in ("main", "sideboard", "maybeboard"):
        data = (lists or {}).get(board) if isinstance(lists, dict) else None
        if not isinstance(data, dict):
            continue
        cards = [c for g in data.get("grouped_cards") or [] if isinstance(g, dict) for c in g.get("cards") or []]
        cards += [c for c in data.get("cards") or []]
        for card in cards:
            if not isinstance(card, dict):
                continue
            names = set()
            for n in (card.get("name"), card.get("printed_name")):
                if isinstance(n, str) and n.strip():
                    names.add(n.strip().lower())
                    names.update(x.strip().lower() for x in n.split(" // ") if x.strip())
            found = ids(card)
            if names and found:
                boards.setdefault(board, []).append((names, found))
    return boards


def _watch_deck_read(page: Page) -> dict[str, Any]:
    """Keeps the deck page's latest read of the deck (deck_card_ids) in the returned dict, under "cards"."""
    read: dict[str, Any] = {}

    async def on_read(r) -> None:
        if r.request.method == "GET" and DECK_READ.match(r.url) and r.ok:
            try:
                read["cards"] = deck_card_ids(await r.json())
            except Exception:
                log.warning("unreadable deck payload %s", r.url)

    page.on("response", lambda r: asyncio.ensure_future(on_read(r)))
    return read


async def _deck_card(page: Page, read: dict[str, Any], item: dict[str, Any], board: str | None,
                     refused: str) -> tuple[str, set[int], list[str]]:
    """This card in the deck page's read of the deck: (board, its list_card_ids, every name it may be shown under).
    `board` None: the first board holding it (main first)."""
    for _ in range(40):  # the deck page reads the deck right after loading
        if "cards" in read:
            break
        await page.wait_for_timeout(250)
    if "cards" not in read:
        raise MythicError(f"contenu du deck illisible sur sa page : {refused} par sécurité")
    wanted = {n.strip().lower() for n in item.get("names") or [item["name"]] if n and n.strip()}
    wanted |= {n.split(" // ")[0] for n in wanted}
    for name in [board] if board else ["main", "sideboard", "maybeboard"]:
        mine = [(names, ids) for names, ids in read["cards"].get(name, []) if names & wanted]
        if mine:
            shown = sorted({n for names, _ in mine for n in names} | wanted)
            return name, {i for _, ids in mine for i in ids}, shown
    raise MythicError("carte introuvable dans le deck lu sur Mythic Tools")


async def _appears(locator, timeout_ms: int = 5000) -> bool:
    try:
        await locator.first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except PlaywrightTimeout:
        return False


def _walk(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def parse_discovery(user_id: int, captured: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decks and boxes/binders found in the app's own listing responses (/user/decks, /user/collection)."""
    from .links import link_for

    decks: dict[int, dict[str, Any]] = {}
    lists: dict[int, dict[str, Any]] = {}
    shapes = []
    for url, payload in captured:
        found = 0
        for d in _walk(payload):
            ident, name = d.get("id"), d.get("name")
            if not isinstance(ident, int) or not isinstance(name, str) or d.get("deleted") is True:
                continue
            owner = d.get("created_by") or d.get("owner_userid") or user_id
            if owner != user_id:
                continue
            if "formatid" in d or "commander" in d:
                if d.get("active") is False or d.get("is_archived") is True:
                    continue
                decks.setdefault(ident, {"name": name, "url": link_for("deck", user_id, ident).url, "id": ident})
                found += 1
            elif "/collection" in url and d.get("type") in (1, 2) and name.strip().lower() not in NOT_OWNED_LISTS:
                lists.setdefault(ident, {"name": name, "url": link_for("list", user_id, ident).url, "id": ident,
                                         "kind": "binder" if d.get("type") == 1 else "box"})
                found += 1
        top = list(payload)[:12] if isinstance(payload, dict) else f"list[{len(payload)}]"
        shapes.append({"api": url.replace(API, "").split("?")[0], "keys": top, "items": found})
    from .links import encode_id

    return {"decks": sorted(decks.values(), key=lambda x: x["name"].lower()),
            "lists": sorted(lists.values(), key=lambda x: x["name"].lower()), "responses": shapes,
            "user_code": encode_id(int(user_id))}


def parse_session(raw: str) -> list[dict[str, Any]]:
    """Validate the text pasted from the export snippet; returns the Firebase auth records."""
    return parse_export(raw)["records"]


def parse_export(raw: str) -> dict[str, Any]:
    """Firebase auth records + the app's persisted 'user' state (needed: the app checks token AND userData)."""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise MythicError("Texte invalide : colle exactement ce que le code a copié.") from exc
    user = data.get("user") if isinstance(data, dict) else None
    if user is not None:
        try:
            user_data = (json.loads(user) or {}).get("userData")
        except (ValueError, AttributeError) as exc:
            raise MythicError("Texte invalide : données utilisateur Mythic illisibles.") from exc
        if not (isinstance(user_data, dict) and user_data.get("id")):
            raise MythicError("Données utilisateur Mythic absentes : recharge mythic.tools connecté, puis relance le code.")
    return {"records": _records(data), "user": user}


def _records(data: Any) -> list[dict[str, Any]]:
    records = data.get("records") if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise MythicError("Texte invalide : session Mythic introuvable.")
    users = [r for r in records if isinstance(r, dict) and str(r.get("fbase_key", "")).startswith("firebase:authUser:")
             and isinstance(r.get("value"), dict)
             and (r["value"].get("stsTokenManager") or {}).get("refreshToken")]
    if not users:
        raise MythicError("Aucune session connectée dans ce texte : connecte-toi d'abord à mythic.tools.")
    return users


def decklist_text(main: list[tuple[int, str]], sideboard: list[tuple[int, str]] | None = None,
                  maybeboard: list[tuple[int, str]] | None = None) -> str:
    """Text accepted by Mythic's import box (a 'Sideboard'/'Maybeboard' line switches the target board)."""
    lines = [f"{q} {n}" for q, n in main]
    for title, cards in (("Sideboard", sideboard), ("Maybeboard", maybeboard)):
        if cards:
            lines += [title] + [f"{q} {n}" for q, n in cards]
    return "\n".join(lines)


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


class MythicWriter:
    def __init__(self, profile_dir: Path, headless: bool = True, timeout_seconds: int = 45, context_hook=None):
        self.profile_dir = profile_dir
        self.context_hook = context_hook  # tests: route mythic.tools to a local fake
        self.headless = headless
        self.timeout = timeout_seconds * 1000
        self._lock = asyncio.Lock()

    # --- browser lifecycle ---------------------------------------------------------------------

    async def _run(self, fn, desktop: bool = False):
        """Open the private profile, run `fn(page)`, close. One operation at a time.

        `desktop`: a wide, mouse-driven window, for screens Mythic only offers there (the card hover preview)."""
        async with self._lock:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            pw: Playwright = await async_playwright().start()
            ctx: BrowserContext | None = None
            screen = ({"viewport": {"width": 1440, "height": 1000}, "is_mobile": False, "has_touch": False} if desktop
                      else {"viewport": {"width": 430, "height": 932}, "is_mobile": True, "has_touch": True})
            try:
                ctx = await pw.chromium.launch_persistent_context(
                    str(self.profile_dir), headless=self.headless, locale="en-US", **screen,
                )
                if self.context_hook:
                    await self.context_hook(ctx)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                page.set_default_timeout(self.timeout)
                return await fn(page)
            except PlaywrightTimeout as exc:
                raise MythicError(f"Mythic Tools n'a pas répondu à temps ({_first_line(exc)}).") from exc
            except MythicError:
                raise
            except Exception as exc:  # the MCP layer hides unexpected errors: give the user the real reason
                log.exception("Mythic Tools browser operation failed")
                raise MythicError(f"Erreur inattendue en pilotant Mythic Tools ({type(exc).__name__} : "
                                  f"{_first_line(exc)}).") from exc
            finally:
                if ctx:
                    await ctx.close()
                await pw.stop()

    @property
    def configured(self) -> bool:
        return self.profile_dir.exists() and any(self.profile_dir.iterdir())

    def forget(self) -> None:
        shutil.rmtree(self.profile_dir, ignore_errors=True)

    # --- session -------------------------------------------------------------------------------

    async def import_session(self, raw: str) -> dict[str, Any]:
        exported = parse_export(raw)
        records, user = exported["records"], exported["user"]
        if user is None:
            raise MythicError("Ce texte vient de l'ancien code d'export : recopie le code affiché dans CardBrain "
                              "(il copie aussi ton identifiant Mythic) et recommence.")

        async def run(page: Page):
            await page.goto(f"{SITE}/faq", wait_until="domcontentloaded")
            await page.evaluate("""async (records) => {
                await new Promise((resolve, reject) => {
                    const req = indexedDB.open('firebaseLocalStorageDb', 1);
                    req.onupgradeneeded = () => req.result.createObjectStore('firebaseLocalStorage', {keyPath: 'fbase_key'});
                    req.onerror = () => reject(req.error);
                    req.onsuccess = () => {
                        const tx = req.result.transaction('firebaseLocalStorage', 'readwrite');
                        const store = tx.objectStore('firebaseLocalStorage');
                        for (const r of records) store.put(r);
                        tx.oncomplete = resolve; tx.onerror = () => reject(tx.error);
                    };
                });
            }""", records)
            await page.evaluate("(user) => localStorage.setItem('user', user)", user)
            return await self._status(page)
        return await self._run(run)

    async def status(self) -> dict[str, Any]:
        if not self.configured:
            return {"connected": False, "message": "Aucune session Mythic Tools enregistrée."}
        return await self._run(self._status)

    async def _status(self, page: Page) -> dict[str, Any]:
        logs: list[str] = []
        google: list[str] = []  # Google token service answers (status + error code, never the token)

        def on_console(m) -> None:
            if "onIdTokenChanged" in m.text or "firebase" in m.text.lower() or "cold start" in m.text:
                logs.append(m.text[:200])

        async def on_response(r) -> None:
            if "securetoken.googleapis.com" in r.url or "identitytoolkit.googleapis.com" in r.url:
                code = None
                if r.status >= 400:
                    try:
                        code = ((await r.json()).get("error") or {}).get("message")
                    except Exception:
                        code = None
                google.append(f"{r.url.split('?')[0].split('/')[-1]} HTTP {r.status}" + (f" {code}" if code else ""))

        page.on("console", on_console)
        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
        await page.goto(f"{SITE}/dashboard", wait_until="networkidle")
        await page.wait_for_timeout(2000)
        if "/login" in page.url:
            joined = " ".join(google)
            if any(code in joined for code in ("INVALID_REFRESH_TOKEN", "TOKEN_EXPIRED")):
                reason = "Google a refusé la session (révoquée ou expirée côté Mythic Tools)"
            elif "USER_DISABLED" in joined or "USER_NOT_FOUND" in joined:
                reason = "Le compte a été désactivé ou n'existe plus"
            elif google:
                reason = "Google n'a pas renouvelé la session"
            elif any("cold start" in line or "fire: null" in line for line in logs):
                reason = "La session copiée n'a pas été lue par le site (mauvais texte ou mauvaise clé)"
            else:
                reason = "Session expirée ou invalide"
            log.info("mythic status: login page; google=%s app=%s", google, logs[-5:])
            return {"connected": False, "message": f"{reason} : reconnecte CardBrain à Mythic Tools.",
                    "diagnostic": google + logs[-4:]}
        user = await page.evaluate("() => { try { return JSON.parse(localStorage.getItem('user') || '{}').userData || null } catch { return null } }")
        if not user:
            # The app fills its local state shortly after auth: give it a moment.
            await page.wait_for_timeout(2000)
            user = await page.evaluate("() => { try { return JSON.parse(localStorage.getItem('user') || '{}').userData || null } catch { return null } }")
        if not user:
            return {"connected": False, "message": "Connexion à Mythic Tools non confirmée."}
        return {"connected": True, "username": user.get("username"), "user_code": user.get("code")}

    async def _ensure_logged(self, page: Page) -> None:
        if "/login" in page.url:
            raise NotLoggedIn("Session Mythic Tools expirée : reconnecte CardBrain depuis l'interface (Réglages → Mythic Tools).")

    # --- authenticated reading -----------------------------------------------------------------

    async def fetch_many(self, links: list) -> dict[str, Any]:
        """Read decks/lists as the logged-in user (private ones included), in one browser session.
        Returns {url: FetchResult | Exception}. Raises NotLoggedIn if the session no longer works."""
        from .fetcher import MythicFetcher

        capturer = MythicFetcher(timeout_seconds=max(self.timeout // 1000, 30))

        async def run(page: Page):
            await page.goto(f"{SITE}/dashboard", wait_until="networkidle")
            await page.wait_for_timeout(1000)
            if "/login" in page.url:
                raise NotLoggedIn("Session Mythic Tools expirée : lecture anonyme des liens partagés à la place.")
            results: dict[str, Any] = {}
            for link in links:
                tab = await page.context.new_page()
                try:
                    results[link.url] = await capturer._capture(tab, link)
                except Exception as exc:  # one bad deck must not stop the others
                    results[link.url] = exc
                finally:
                    await tab.close()
            return results
        return await self._run(run)

    async def discover(self) -> dict[str, Any]:
        """List the user's decks and boxes/binders (private ones included) as the app shows them."""
        async def run(page: Page):
            captured: list[tuple[str, Any]] = []
            pending: list[asyncio.Future] = []
            pattern = re.compile(r"/user/(decks|collection)(\?|$)|/user/\d+/(deckslist|collection)(\?|$)")

            async def grab(r) -> None:
                try:
                    captured.append((r.url, await r.json()))
                except Exception:
                    pass

            def on_response(r) -> None:
                if r.request.method == "GET" and r.url.startswith(API) and pattern.search(r.url) and r.ok:
                    pending.append(asyncio.ensure_future(grab(r)))

            page.on("response", on_response)
            for path in ("/decks", "/collection"):
                await page.goto(f"{SITE}{path}", wait_until="networkidle")
                await self._ensure_logged(page)
                await page.wait_for_timeout(1500)
                if pending:
                    await asyncio.gather(*pending)
            user = await page.evaluate("() => { try { return JSON.parse(localStorage.getItem('user') || '{}').userData || null } catch { return null } }")
            if not user or not user.get("id"):
                raise NotLoggedIn("Session Mythic Tools expirée : reconnecte CardBrain depuis l'interface (Réglages → Mythic Tools).")
            return parse_discovery(int(user["id"]), captured)
        return await self._run(run)

    # --- deck operations -----------------------------------------------------------------------

    async def create_deck(self, *, name: str, commander: str | None, format_id: int = 6, privacy: str = "unlisted",
                          cards_text: str = "", link_collection: bool = True) -> dict[str, Any]:
        async def run(page: Page):
            await page.goto(f"{SITE}/decks/create", wait_until="networkidle")
            await self._ensure_logged(page)
            await page.locator("select:has(option[value='21'])").first.select_option(str(format_id))
            if commander:
                box = page.get_by_placeholder(re.compile("commander name", re.I))
                await box.fill(commander)
                choice = page.get_by_text(commander, exact=True).first
                try:
                    await choice.click(timeout=15000)
                except PlaywrightTimeout as exc:
                    raise MythicError(f"Commandant introuvable dans Mythic Tools : {commander}") from exc
            await page.get_by_placeholder("Deck Name").fill(name[:100])
            label = PRIVACY_LABELS.get(privacy, "Unlisted")
            current = page.locator("button").filter(has_text=re.compile(r"^\s*(PUBLIC|PRIVATE|UNLISTED|SHARED)\s*$"))
            if await current.count():
                text = (await current.first.inner_text()).strip().lower()
                if text != privacy:
                    await current.first.click()
                    await page.get_by_text(label, exact=True).first.click()
            async with page.expect_response(lambda r: r.url == f"{API}/deck" and r.request.method == "POST") as resp_info:
                await page.locator("button:has-text('Create Deck')").last.click()
            resp = await resp_info.value
            if not resp.ok:
                raise MythicError(f"Mythic Tools a refusé la création du deck (HTTP {resp.status}).")
            try:  # the app navigates right away: the body may already be gone (the URL is what matters)
                data = await resp.json()
                deck_id = ((data.get("decks") or [{}])[0]).get("id")
            except Exception:
                deck_id = None
            try:
                await page.wait_for_url(re.compile(r"/user/[^/]+/deck/[^/]+"), timeout=self.timeout)
            except PlaywrightTimeout as exc:
                raise MythicError("Le deck a été créé dans Mythic Tools mais la page du deck ne s'est pas ouverte : "
                                  "vérifie tes decks dans Mythic avant de relancer (risque de doublon).") from exc
            url = page.url.split("?")[0]
            result: dict[str, Any] = {"url": url, "deck_id": deck_id, "name": name, "privacy": privacy}
            # From here the deck exists: whatever fails next, its URL must reach the journal and the draft,
            # otherwise a retry creates a duplicate.
            try:
                if cards_text.strip():
                    imported = await self._import(page, cards_text)
                    result.update(added=imported.added, failed_cards=imported.failed)
                if link_collection:
                    result["collection"] = await self._link_collection_safe(page)
            except Exception as exc:
                log.exception("deck %s created, a later step failed", url)
                result["error_after_create"] = f"{type(exc).__name__} : {_first_line(exc)}"
            return result
        return await self._run(run)

    async def add_cards(self, deck_url: str, cards_text: str, link_collection: bool = True) -> dict[str, Any]:
        if not DECK_URL.match(deck_url):
            raise MythicError("Lien de deck Mythic Tools invalide.")

        async def run(page: Page):
            await page.goto(deck_url, wait_until="networkidle")
            await self._ensure_logged(page)
            imported = await self._import(page, cards_text)
            result = {"url": deck_url, "added": imported.added, "failed_cards": imported.failed}
            if link_collection:
                result["collection"] = await self._link_collection_safe(page)
            return result
        return await self._run(run)

    async def update_deck(self, deck_url: str, removals: list[dict[str, Any]], cards_text: str = "",
                          link_collection: bool = True) -> dict[str, Any]:
        """Change a deck in place, as a person would on its page: remove cards (each removal {name, names?, board,
        quantity}; a copy linked to the collection goes back to its box/binder, never out of the collection), then
        import the new cards and link them to the collection. The deck keeps its link, its games and every card it
        already holds with its collection link."""
        if not DECK_URL.match(deck_url):
            raise MythicError("Lien de deck Mythic Tools invalide.")

        async def run(page: Page):
            read = _watch_deck_read(page)
            guard = _removal_guard()
            await page.route(CARDS_REMOVE, guard.handle)
            await page.goto(deck_url, wait_until="networkidle")
            await self._ensure_logged(page)
            removed, failed = [], []
            for item in removals:  # removals first: a Commander deck refuses an import past 100 cards
                wanted = max(1, int(item.get("quantity") or 1))
                done = {"name": item["name"], "board": item.get("board", "main"), "quantity": 0,
                        "back_in_collection": 0}
                try:
                    for _ in range(wanted):  # one dialog usually removes them all; a direct removal takes one
                        step = await self._remove_once(page, item, wanted - done["quantity"], read, guard)
                        done["quantity"] += step["quantity"]
                        done["back_in_collection"] += step["quantity"] if step["restored"] else 0
                        if done["quantity"] >= wanted:
                            break
                except Exception as exc:  # one card must not stop the others; the page is reset
                    if not isinstance(exc, (MythicError, PlaywrightTimeout)):
                        log.exception("removal failed for %s", item["name"])
                    failed.append({"name": item["name"], "board": done["board"],
                                   "quantity": wanted - done["quantity"], "error": _first_line(exc)})
                    await page.goto(deck_url, wait_until="networkidle")
                if done["quantity"]:
                    removed.append(done)
            result: dict[str, Any] = {"url": deck_url, "removed": removed, "failed_removals": failed}
            if cards_text.strip():
                try:
                    imported = await self._import(page, cards_text)
                    result.update(added=imported.added, failed_cards=imported.failed)
                except Exception as exc:  # the removals are done: report, never hide them behind an error
                    log.exception("import failed during the update of %s", deck_url)
                    result["import_error"] = f"{type(exc).__name__} : {_first_line(exc)}"
                    await page.goto(deck_url, wait_until="networkidle")
            if link_collection:  # a fresh page: no import dialog or toast left over the deck menu
                await page.goto(deck_url, wait_until="networkidle")
                result["collection"] = await self._link_collection_safe(page)
            return result
        return await self._run(run, desktop=True)

    async def _card_row(self, page: Page, item: dict[str, Any]):
        """The row of the deck page showing this card on its board (a folded Sideboard/Maybeboard is opened)."""
        names = [n for n in dict.fromkeys(item.get("names") or [item["name"], item["name"].split(" // ")[0]]) if n]
        board = item.get("board") or "main"
        titles = {v: k for k, v in BOARD_TITLES.items()}
        found = await page.evaluate(FIND_ROW_JS, [names, board, titles])
        if not found and board in BOARD_TITLES:
            title = page.locator("h3").filter(has_text=re.compile(rf"^\s*{BOARD_TITLES[board]}\s*$"))
            header = page.locator("button").filter(has=title)
            if await header.count():
                await header.first.click()
                await page.wait_for_timeout(800)
                found = await page.evaluate(FIND_ROW_JS, [names, board, titles])
        if not found:
            raise MythicError("carte introuvable sur la page du deck" + ("" if board == "main" else f" ({board})"))
        return page.locator("[data-cardbrain-row]").first

    async def _remove_once(self, page: Page, item: dict[str, Any], quantity: int, read: dict[str, Any],
                           guard: _CardGuard) -> dict[str, Any]:
        """Card ⋮ (Actions) → Remove. Mythic removes an unlinked single copy at once; otherwise it opens its
        "Delete Card" dialog (quantity, and "Restore cards into collection…" for a linked copy, which must stay
        checked: unchecked, Mythic deletes the copy from the collection).

        The deck page may show cards as overlapping image stacks, where only the stack's last tile and the tile
        brought to the front have a ⋮ (2026-12-13: removing Thriving Heath removed Phyrexian Tower, the last tile of
        its stack). So the card's own tile is brought to the front first, buttons are clicked without the pointer,
        and the removal request is only let through if every list_card_id it names belongs to this card, as the
        deck page's own read of the deck lists them; anything else is blocked."""
        board = "main" if (item.get("board") or "main") == "commander" else item.get("board") or "main"
        board, ids, shown = await _deck_card(page, read, item, board, "retrait annulé")
        guard.allow(ids)
        target = {**item, "names": [*(item.get("names") or []), *shown]}
        row = await self._card_row(page, target)
        if not await row.locator("button[title='Actions']").count():
            # A tile inside an image stack has no ⋮ of its own: a click brings it to the front (Mythic's stack), then
            # its ⋮ appears. 2026-12-13: without this, the ⋮ found was the one of the stack's last card.
            await row.dispatch_event("click")
            await page.wait_for_timeout(300)
            row = await self._card_row(page, target)
            try:
                await row.locator("button[title='Actions']").first.wait_for(state="attached", timeout=4000)
            except PlaywrightTimeout as exc:
                raise MythicError("menu ⋮ de la carte introuvable sur la page du deck") from exc
        responses: list = []

        def on_response(r) -> None:
            if r.request.method == "POST" and CARDS_REMOVE.search(r.url):
                responses.append(r)

        page.on("response", on_response)
        try:
            await row.scroll_into_view_if_needed()
            await row.locator("button[title='Actions']").first.dispatch_event("click")  # this card's own button
            menu = page.locator(".deck-card-ellipsis-menu")
            try:
                await menu.first.wait_for(state="visible", timeout=4000)
                entry = menu.first.locator("button.menu-item").filter(has_text=REMOVE)
            except PlaywrightTimeout:  # image view: the menu opens inside the card tile
                entry = row.locator("button").filter(has_text=REMOVE)
            try:
                await entry.first.wait_for(state="attached", timeout=10000)
            except PlaywrightTimeout as exc:
                raise MythicError("action « Remove » absente du menu de la carte") from exc
            await entry.first.dispatch_event("click")
            dialog = page.locator("[role=dialog][aria-labelledby=delete-card-modal-title]")
            for _ in range(60):  # up to ~15 s: direct removal, or Mythic's dialog
                if responses or guard.blocked or (await dialog.count() and await dialog.first.is_visible()):
                    break
                await page.wait_for_timeout(250)
            guard.check(item["name"])
            if responses:
                resp, count, linked = responses[0], 1, False
            elif await dialog.count():
                dialog = dialog.first
                text = (await dialog.inner_text()).lower()
                if not any(n in text for n in shown):  # the dialog names the card it deletes
                    await dialog.locator("button").filter(has_text=re.compile(r"^\s*Cancel\s*$")).first.click()
                    raise MythicError("la fenêtre de suppression de Mythic visait une autre carte : rien n'a été retiré")
                qty = dialog.locator("input[type=number]")
                count = 1
                if await qty.count():
                    most = int(await qty.first.get_attribute("max") or 1)
                    count = max(1, min(quantity, most))
                    await qty.first.fill(str(count))
                keep = dialog.locator("input[type=checkbox]")
                linked = bool(await keep.count())
                if linked and not await keep.first.is_checked():
                    await keep.first.check()
                if linked and not await keep.first.is_checked():
                    await dialog.locator("button").filter(has_text=re.compile(r"^\s*Cancel\s*$")).first.click()
                    raise MythicError("case « Restore cards into collection » impossible à cocher : carte laissée "
                                      "dans le deck pour ne pas la perdre")
                await dialog.locator("button").filter(has_text=DELETE).last.dispatch_event("click")
                for _ in range(60):
                    if responses or guard.blocked:
                        break
                    await page.wait_for_timeout(250)
                guard.check(item["name"])
                if not responses:
                    raise MythicError("Mythic Tools n'a pas confirmé le retrait")
                resp = responses[0]
            else:
                raise MythicError("Mythic n'a ni retiré la carte ni ouvert sa fenêtre de suppression")
        finally:
            page.remove_listener("response", on_response)
        if not resp.ok:
            raise MythicError(f"retrait refusé par Mythic Tools (HTTP {resp.status})")
        restored = "keep_cards=true" in resp.url
        if linked and not restored:
            log.warning("linked card %s removed without keep_cards: %s", item["name"], resp.url)
        await page.wait_for_timeout(600)  # the list refreshes from the answer
        return {"quantity": count, "linked": linked, "restored": restored}

    async def link_collection(self, deck_url: str) -> dict[str, Any]:
        if not DECK_URL.match(deck_url):
            raise MythicError("Lien de deck Mythic Tools invalide.")

        async def run(page: Page):
            await page.goto(deck_url, wait_until="networkidle")
            await self._ensure_logged(page)
            return {"url": deck_url, **await self._link_collection(page)}
        return await self._run(run)

    async def take_from_decks(self, deck_url: str, moves: list[dict[str, Any]],
                              source_mode: str = "unlink") -> dict[str, Any]:
        """Give cards of this deck the copies sitting in other decks: for each move {name, names?, from_deck,
        quantity}, Collection Status of the card → Take from another deck → the copy in `from_deck`. The slot
        in the other deck is left unowned ("unlink", it shows there as to buy) or as a proxy ("leave_proxy")."""
        if not DECK_URL.match(deck_url):
            raise MythicError("Lien de deck Mythic Tools invalide.")
        if source_mode not in ("unlink", "leave_proxy"):
            raise MythicError("source_mode : unlink ou leave_proxy")

        async def run(page: Page):
            read = _watch_deck_read(page)
            guard = _take_guard()
            await page.route(LINK_PUT, guard.handle)
            await page.goto(deck_url, wait_until="networkidle")
            await self._ensure_logged(page)
            taken, failed = [], []
            for move in moves:
                for _ in range(max(1, int(move.get("quantity") or 1))):
                    item = {"name": move["name"], "from_deck": move["from_deck"]}
                    try:
                        await self._take_one(page, move, source_mode, read, guard)
                        taken.append(item)
                    except Exception as exc:  # one card must not stop the others; the page is reset
                        if not isinstance(exc, (MythicError, PlaywrightTimeout)):
                            log.exception("take from deck failed for %s", move["name"])
                        failed.append({**item, "error": _first_line(exc)})
                        await page.goto(deck_url, wait_until="networkidle")
                        break
            return {"url": deck_url, "taken": taken, "failed": failed, "source_mode": source_mode}
        return await self._run(run, desktop=True)

    async def _take_one(self, page: Page, move: dict[str, Any], source_mode: str, read: dict[str, Any],
                        guard: _CardGuard) -> None:
        """The card's Collection Status (from Mythic's preview of the card) → Take from another deck → the copy in
        `from_deck`. Like a removal (2026-12-13, image stacks), nothing relies on the pointer: the card's own tile is
        "hovered" by events, the preview must name the card before its status is opened, the copy chosen must name
        the card and the deck, and the request is only let through for this card's own list_card_ids."""
        board, ids, shown = await _deck_card(page, read, move, None, "prise annulée")
        guard.allow(ids)
        await self._card_row(page, {**move, "names": [*(move.get("names") or []), *shown], "board": board})
        await page.evaluate(HOVER_JS)
        status: dict[str, Any] = {}
        for _ in range(32):  # ~8 s for the preview of the card
            status = await page.evaluate(STATUS_JS, [shown])
            if status.get("ok"):
                break
            await page.wait_for_timeout(250)
        if not status.get("ok"):
            if status.get("seen"):
                raise MythicError("l'aperçu de Mythic montre une autre carte : rien n'a été pris")
            raise MythicError("statut « In deck only » absent (carte déjà prise dans la collection, ou aucun "
                              "exemplaire dans un autre deck)")
        await page.locator("[data-cardbrain-status]").first.dispatch_event("click")
        modal = page.locator("[role=dialog][aria-labelledby=collection-tracker-modal-title]")
        scope = modal.first if await _appears(modal) else page
        await scope.locator("button:has(input[name=main_option][value=use_from_deck])").first.click(timeout=10000)
        deck_name = re.compile(r"^\s*" + re.escape(move["from_deck"]) + r"\s*$")
        card_name = re.compile("|".join(re.escape(n) for n in shown), re.I)
        tile = scope.locator("div.cursor-pointer.rounded-lg").filter(
            has=page.locator("div", has_text=deck_name)).filter(has_text=card_name)
        try:
            await tile.first.click(timeout=15000)
        except PlaywrightTimeout as exc:
            raise MythicError(f"aucun exemplaire proposé dans le deck « {move['from_deck']} »") from exc
        await scope.locator(f"input[name=source_mode][value={source_mode}]").first.check()
        responses: list = []

        def on_response(r) -> None:
            if r.request.method == "PUT" and LINK_PUT.search(r.url):
                responses.append(r)

        page.on("response", on_response)
        try:
            await scope.locator("button:not([disabled])").filter(
                has_text=re.compile(r"^\s*Save\s*$")).last.dispatch_event("click")
            for _ in range(60):
                if responses or guard.blocked:
                    break
                await page.wait_for_timeout(250)
        finally:
            page.remove_listener("response", on_response)
        guard.check(move["name"])
        if not responses:
            raise MythicError("Mythic Tools n'a pas confirmé la prise")
        if not responses[0].ok:
            raise MythicError(f"refusé par Mythic Tools (HTTP {responses[0].status})")

    async def _link_collection_safe(self, page: Page) -> dict[str, Any]:
        """The deck exists at this point: a failed link must not hide that, report it instead."""
        try:
            return await self._link_collection(page)
        except (MythicError, PlaywrightTimeout) as exc:
            log.warning("collection link failed: %s", exc)
            return {"linked_to_collection": False, "error": _first_line(exc)}
        except Exception as exc:
            log.exception("collection link crashed")
            return {"linked_to_collection": False, "error": f"{type(exc).__name__} : {_first_line(exc)}"}

    async def _link_collection(self, page: Page) -> dict[str, Any]:
        """Deck ⋮ → Collection Status (Mythic's FetchCardsFromCollectionModal) → "Apply actions based on collection",
        owned cards: "Fetch any printing", others: "Do nothing", Sideboard included. Every card of the deck not taken
        from the collection yet takes a free copy from the user's boxes/binders (same printing first, else another),
        which leaves its binder for this deck; cards with no free copy are left as they are (copies sitting in other
        decks are never taken). PUT /user/lists/{id}/collection per board.

        Not "Update to Match Collection": checked on the real site (2026-12-13), it only switches the deck's printings
        to ones the user owns and links nothing."""
        await page.locator(DECK_MENU).first.click()
        try:
            await page.locator("button").filter(has_text=COLLECTION_STATUS).first.click(timeout=10000)
        except PlaywrightTimeout as exc:
            raise MythicError("Action « Collection Status » introuvable dans le menu du deck Mythic Tools.") from exc
        modal = page.locator("[role=dialog][aria-labelledby=fetch-cards-modal-title]").first
        await modal.wait_for(state="visible", timeout=10000)
        await modal.locator("label").filter(has=page.locator("input[type=radio][value=collection_based]")).first.click()
        sideboard = modal.locator("label").filter(has_text=re.compile(r"Include sideboard", re.I))
        if await sideboard.count():
            box = sideboard.first.locator("input[type=checkbox]")
            if not await box.is_checked():
                await box.check()
        await modal.locator("button:not([disabled])").filter(has_text=re.compile(r"^\s*Next\s*$")).first.click()
        selects = modal.locator("select")
        await selects.nth(1).wait_for(timeout=10000)
        await selects.nth(0).select_option("fetch_any_printing")
        await selects.nth(1).select_option("keep_unowned")
        responses: list = []

        def on_response(r) -> None:
            if r.request.method == "PUT" and LINK_PUT.search(r.url):
                responses.append(r)

        page.on("response", on_response)
        try:
            await modal.locator("button:not([disabled])").filter(has_text=re.compile(r"^\s*Apply\s*$")).first.click()
            try:  # Mythic closes the dialog once every board is done (it stays open on an error)
                await modal.wait_for(state="hidden", timeout=max(self.timeout, 90000))
            except PlaywrightTimeout as exc:
                raise MythicError("« Collection Status » n'a pas abouti dans Mythic Tools (fenêtre restée ouverte).") from exc
        finally:
            page.remove_listener("response", on_response)
        refused = [r for r in responses if not r.ok]
        if refused:
            raise MythicError(f"Mythic Tools a refusé la prise dans les classeurs (HTTP {refused[0].status}).")
        taken = 0
        for r in responses:
            try:
                taken += len((r.request.post_data_json or {}).get("cards") or [])
            except Exception:
                pass
        return {"linked_to_collection": True, "cards_taken": taken}

    async def rename_deck(self, deck_url: str, new_name: str, expected_name: str | None = None) -> dict[str, Any]:
        """Rename a deck through its edit page (/decks/<id>/edit, the deck form of the real app, read 2026-12-13:
        "Deck Name" field, save button with the floppy-disk icon, PUT /deck/<id>). With `expected_name`, the form
        must show that name first, otherwise nothing is changed. Only the name is touched: the form sends back the
        rest of the deck as it loaded it."""
        if not DECK_URL.match(deck_url):
            raise MythicError("Lien de deck Mythic Tools invalide.")
        new_name = new_name.strip()[:100]
        if not new_name:
            raise MythicError("Nouveau nom de deck vide.")
        deck_key = deck_url.rstrip("/").rsplit("/", 1)[1]

        async def run(page: Page):
            await page.goto(f"{SITE}/decks/{deck_key}/edit", wait_until="networkidle")
            await self._ensure_logged(page)
            box = page.get_by_placeholder("Deck Name").first
            try:  # the form is filled once the deck is read
                await page.wait_for_function(
                    "() => { const i = document.querySelector('input[placeholder=\"Deck Name\"]');"
                    " return !!i && i.value.trim().length > 0; }", timeout=20000)
            except PlaywrightTimeout as exc:
                raise MythicError("La page de modification du deck ne s'est pas chargée : nom inchangé.") from exc
            shown = (await box.input_value()).strip()
            if expected_name and shown.casefold() != expected_name[:100].strip().casefold():
                raise MythicError(f"La page ouverte est le deck « {shown} », pas « {expected_name} » : "
                                  "renommage annulé.")
            if shown == new_name:
                return {"url": deck_url, "name": new_name, "previous_name": shown, "changed": False}
            await box.fill(new_name)
            save = page.locator("button:has(svg.fa-floppy-disk):visible")
            async with page.expect_response(lambda r: r.request.method == "PUT" and re.match(
                    rf"^{re.escape(API)}/deck/[^/?]+(\?|$)", r.url) is not None) as info:
                await save.last.click()
            resp = await info.value
            if not resp.ok:
                raise MythicError(f"Mythic Tools a refusé le renommage du deck (HTTP {resp.status}).")
            return {"url": deck_url, "name": new_name, "previous_name": shown, "changed": True}
        return await self._run(run)

    async def delete_deck(self, deck_url: str, expected_name: str | None = None) -> dict[str, Any]:
        """Delete a deck, its linked cards going back to their boxes/binders. With `expected_name`, the deck page
        must carry that name (page title "<name> | Mythic Tools"), otherwise nothing is deleted."""
        if not DECK_URL.match(deck_url):
            raise MythicError("Lien de deck Mythic Tools invalide.")

        async def run(page: Page):
            await page.goto(deck_url, wait_until="networkidle")
            await self._ensure_logged(page)
            if expected_name:
                try:  # the app first shows a generic "Deck | Mythic Tools" title, then the deck's name
                    await page.wait_for_function(
                        "() => / \\| Mythic Tools$/.test(document.title) && !document.title.startsWith('Deck |')",
                        timeout=15000)
                except PlaywrightTimeout:
                    pass
                shown = (await page.title()).rsplit(" | Mythic Tools", 1)[0].strip()
                if shown.casefold() != expected_name[:100].strip().casefold():
                    raise MythicError(f"La page ouverte est le deck « {shown} », pas « {expected_name} » : "
                                      "suppression annulée.")
            await page.locator(DECK_MENU).first.click()
            await page.locator("button").filter(has_text=re.compile(r"^\s*Delete\s*$")).first.click()
            await page.get_by_placeholder(re.compile("to confirm", re.I)).fill("delete")
            restore = page.locator("label").filter(has_text=re.compile("Restore cards into collection", re.I))
            if await restore.count():
                box = restore.first.locator("input[type=checkbox]")
                if await box.count() and not await box.first.is_checked():
                    await box.first.check()
            async with page.expect_response(lambda r: "/permanently" in r.url and r.request.method == "DELETE") as info:
                await page.locator("button").filter(has_text=re.compile(r"^\s*Delete\s*$")).last.click()
            resp = await info.value
            if not resp.ok:
                raise MythicError(f"Suppression refusée par Mythic Tools (HTTP {resp.status}).")
            return {"deleted": True, "url": deck_url, "cards_back_in_collection": "keep_cards=true" in resp.url}
        return await self._run(run)

    async def _import(self, page: Page, cards_text: str) -> ImportResult:
        await page.locator(DECK_MENU).first.click()
        await page.locator("button").filter(has_text=re.compile(r"^\s*Import\s*$")).first.click()
        await page.locator("textarea").first.fill(cards_text)
        await page.locator("button:has-text('Import Preview')").first.click()
        duplicates = page.get_by_text("Add all cards (including duplicates)")
        try:  # adding to a deck that already has some of these cards: keep every requested copy
            await duplicates.first.click(timeout=2500)
        except PlaywrightTimeout:
            pass
        async with page.expect_response(
            lambda r: re.search(r"/user/lists/\d+/cards", r.url) is not None and r.request.method == "POST"
        ) as info:
            await page.locator("button").filter(has_text=re.compile(r"^\s*Import Cards\s*$")).first.click()
        resp = await info.value
        if not resp.ok:
            raise MythicError(f"Import refusé par Mythic Tools (HTTP {resp.status}).")
        try:  # the app may refresh right away and drop the body: the import itself has succeeded
            payload = await resp.json()
        except Exception as exc:
            log.warning("import response unreadable: %s", _first_line(exc))
            payload = None
        result = payload.get("result") if isinstance(payload, dict) else None
        result = result if isinstance(result, dict) else {}
        failed = [str(f.get("name") if isinstance(f, dict) else f) for f in result.get("failed_cards") or []]
        # Only a courtesy wait: the import already succeeded. The dialog says "Import Completed" and a toast
        # "Import completed" (2026-12-13: two matches made a strict locator fail, so the deck was never linked).
        try:
            await page.get_by_text("Import Completed").first.wait_for(timeout=15000)
        except Exception as exc:
            log.info("no import confirmation shown: %s", _first_line(exc))
        added = result.get("added")
        if isinstance(added, (list, dict)):
            added = len(added)
        try:
            added = int(added or 0)
        except (TypeError, ValueError):
            added = 0
        return ImportResult(added=added, failed=failed)
