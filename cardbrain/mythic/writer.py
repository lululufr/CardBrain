"""Write to Mythic Tools by driving the real web app with the user's own session.

Mythic Tools signs its web API calls client-side (its official API needs a key granted by its team), so
CardBrain does not call that API directly: it opens mythic.tools in a headless browser logged in as the user
and clicks through the same screens a person would (create deck → import list → update to match collection…).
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


@dataclass
class ImportResult:
    added: int
    failed: list[str]


# Global lists Mythic creates for every user that do not hold owned cards.
NOT_OWNED_LISTS = {"wants", "recent", "wishlist"}
MATCH = re.compile(r"^\s*Update to Match Collection\s*$")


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
    return {"decks": sorted(decks.values(), key=lambda x: x["name"].lower()),
            "lists": sorted(lists.values(), key=lambda x: x["name"].lower()), "responses": shapes}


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
            await page.goto(deck_url, wait_until="networkidle")
            await self._ensure_logged(page)
            taken, failed = [], []
            for move in moves:
                for _ in range(max(1, int(move.get("quantity") or 1))):
                    item = {"name": move["name"], "from_deck": move["from_deck"]}
                    try:
                        await self._take_one(page, move, source_mode)
                        taken.append(item)
                    except Exception as exc:  # one card must not stop the others; the page is reset
                        if not isinstance(exc, (MythicError, PlaywrightTimeout)):
                            log.exception("take from deck failed for %s", move["name"])
                        failed.append({**item, "error": _first_line(exc)})
                        await page.goto(deck_url, wait_until="networkidle")
                        break
            return {"url": deck_url, "taken": taken, "failed": failed, "source_mode": source_mode}
        return await self._run(run, desktop=True)

    async def _take_one(self, page: Page, move: dict[str, Any], source_mode: str) -> None:
        names = [n for n in dict.fromkeys(move.get("names") or [move["name"]]) if n]
        name_re = re.compile(r"^\s*(?:" + "|".join(re.escape(n) for n in names) + r")\s*$")
        await page.get_by_text(name_re).first.hover()
        try:  # the hover preview shows the card's collection status; "In deck only" opens Collection Status
            await page.locator("div:has(> span:text-is('In deck only')) > button").first.click(timeout=8000)
        except PlaywrightTimeout as exc:
            raise MythicError("statut « In deck only » absent (carte déjà prise dans la collection, ou aucun "
                              "exemplaire dans un autre deck)") from exc
        await page.locator("button:has(input[name=main_option][value=use_from_deck])").first.click(timeout=10000)
        deck_name = re.compile(r"^\s*" + re.escape(move["from_deck"]) + r"\s*$")
        tile = page.locator("div.cursor-pointer.rounded-lg").filter(has=page.locator("div", has_text=deck_name))
        try:
            await tile.first.click(timeout=15000)
        except PlaywrightTimeout as exc:
            raise MythicError(f"aucun exemplaire proposé dans le deck « {move['from_deck']} »") from exc
        await page.locator(f"input[name=source_mode][value={source_mode}]").first.check()
        async with page.expect_response(
            lambda r: re.search(r"/user/lists/\d+/collection(\?|$)", r.url) is not None and r.request.method == "PUT"
        ) as info:
            await page.locator("button:not([disabled])").filter(has_text=re.compile(r"^\s*Save\s*$")).last.click()
        resp = await info.value
        if not resp.ok:
            raise MythicError(f"refusé par Mythic Tools (HTTP {resp.status})")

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
        """⋮ → Update to Match Collection: Mythic links every card of the deck that is not linked yet to a free
        copy from the user's boxes/binders (any printing), so the card leaves the binder for this deck."""
        await page.locator("button:has(svg.fa-ellipsis-vertical)").first.click()
        try:
            await page.locator("button").filter(has_text=MATCH).first.click(timeout=10000)
        except PlaywrightTimeout as exc:
            raise MythicError("Action « Update to Match Collection » introuvable dans Mythic Tools.") from exc
        modal = page.locator("div:has(> h3:text-is('Update Deck to Match Collection'))").last
        async with page.expect_response(
            lambda r: re.search(r"/user/lists/\d+/collection/update", r.url) is not None and r.request.method == "PUT"
        ) as info:
            await modal.locator("button").filter(has_text=MATCH).last.click()
        resp = await info.value
        if not resp.ok:
            raise MythicError(f"Mythic Tools a refusé la liaison à la collection (HTTP {resp.status}).")
        pull_list = None
        try:
            data = await resp.json()
            file = data.get("file") or (data.get("lists") or {}).get("file") or (data.get("list") or {}).get("file")
            pull_list = file.get("url") if isinstance(file, dict) else None
        except Exception:
            pass
        return {"linked_to_collection": True, "pull_list_url": pull_list}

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
            await page.locator("button:has(svg.fa-ellipsis-vertical)").first.click()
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
        await page.locator("button:has(svg.fa-ellipsis-vertical)").first.click()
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
        try:
            await page.get_by_text("Import Completed").wait_for(timeout=15000)
        except PlaywrightTimeout:
            pass
        added = result.get("added")
        if isinstance(added, (list, dict)):
            added = len(added)
        try:
            added = int(added or 0)
        except (TypeError, ValueError):
            added = 0
        return ImportResult(added=added, failed=failed)
