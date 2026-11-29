"""Changes made in Mythic Tools on the user's behalf: preview first, then act, always logged."""

from __future__ import annotations

import json
import logging
from typing import Any

from . import collection, drafts, store
from .analysis import Deck, DeckAnalyzer, parse_decklist
from .db import Database, utcnow
from .mythic.links import InvalidLinkError, parse_link
from .mythic.writer import DECK_URL, MythicError, MythicWriter, decklist_text
from .sync import SyncService

log = logging.getLogger(__name__)


class MythicOps:
    def __init__(self, db: Database, writer: MythicWriter, analyzer: DeckAnalyzer, sync: SyncService):
        self.db = db
        self.writer = writer
        self.analyzer = analyzer
        self.sync = sync

    # --- journal -------------------------------------------------------------------------------

    def _log(self, action: str, target: str | None, status: str, details: dict[str, Any]) -> None:
        with self.db.tx() as conn:
            conn.execute("INSERT INTO mythic_writes (at, action, target, status, details) VALUES (?, ?, ?, ?, ?)",
                         (utcnow(), action, target, status, json.dumps(details, ensure_ascii=False)[:8000]))

    def journal(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.db.tx() as conn:
            rows = conn.execute("SELECT * FROM mythic_writes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "details": json.loads(r["details"]) if r["details"] else None} for r in rows]

    def _created_by_cardbrain(self, url: str) -> bool:
        with self.db.tx() as conn:
            return conn.execute("SELECT 1 FROM mythic_writes WHERE action = 'create_deck' AND status IN "
                                "('ok', 'partial') AND target = ?", (url,)).fetchone() is not None

    async def _decks_named(self, name: str) -> list[str]:
        """Decks of the Mythic account with this name (a failed earlier attempt may have left one)."""
        try:
            found = await self.writer.discover()
        except MythicError as exc:
            log.warning("duplicate check skipped: %s", exc)
            return []
        key = name[:100].strip().casefold()
        return [d["url"] for d in found["decks"] if d["name"].strip().casefold() == key]

    # --- helpers -------------------------------------------------------------------------------

    def _setting(self, key: str, default: Any = None) -> Any:
        with self.db.tx() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def _set_setting(self, key: str, value: Any) -> None:
        with self.db.tx() as conn:
            conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))

    def ignore_source(self, url: str) -> None:
        """A source the user removed from CardBrain is not added back by the discovery."""
        ignored = set(self._setting("discovery_ignored", []))
        ignored.add(url.rstrip("/"))
        self._set_setting("discovery_ignored", sorted(ignored))

    @staticmethod
    def _counts(deck: Deck) -> dict[tuple[str, str], int]:
        out: dict[tuple[str, str], int] = {}
        for board in ("commander", "main", "sideboard", "maybeboard"):
            for e in deck.board(board):
                out[(board, e.name)] = out.get((board, e.name), 0) + e.quantity
        return out

    def _synced_counts(self, source_id: int) -> dict[tuple[str, str], int]:
        with self.db.tx() as conn:
            rows = conn.execute("SELECT e.board, c.name, SUM(e.quantity) AS q FROM entries e "
                                "JOIN cards c ON c.scryfall_id = e.scryfall_id WHERE e.source_id = ? "
                                "GROUP BY e.board, c.name", (source_id,)).fetchall()
        return {(r["board"], r["name"]): r["q"] for r in rows}

    @staticmethod
    def _boards(deck: Deck) -> dict[str, list[tuple[int, str]]]:
        return {board: [(e.quantity, e.name) for e in deck.board(board)]
                for board in ("commander", "main", "sideboard", "maybeboard")}

    def _register_source(self, url: str) -> int | None:
        try:
            link = parse_link(url)
        except InvalidLinkError:
            return None
        with self.db.tx() as conn:
            source_id, _ = store.add_source(conn, link)
        return source_id

    def _deck_url(self, target: str) -> tuple[str, int | None]:
        """A synced deck (name or id) or a Mythic deck URL -> (url, source_id)."""
        target = target.strip()
        if DECK_URL.match(target):
            with self.db.tx() as conn:
                row = conn.execute("SELECT id FROM sources WHERE url = ?", (target.rstrip("/"),)).fetchone()
            return target.rstrip("/"), row["id"] if row else None
        from .library import _resolve_source

        with self.db.tx() as conn:
            src = _resolve_source(conn, target)
        if not src or src["kind"] != "deck":
            raise MythicError(f"Aucun deck synchronisé ne correspond à « {target} ».")
        return src["url"], src["id"]

    # --- create a deck from a draft ------------------------------------------------------------

    async def preview_draft(self, draft_id: int, privacy: str = "unlisted") -> dict[str, Any]:
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        if not draft:
            raise MythicError(f"Brouillon {draft_id} introuvable.")
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        problems = []
        if deck.unresolved:
            problems.append("cartes non reconnues : " + ", ".join(deck.unresolved))
        if len(boards["commander"]) != 1:
            problems.append("il faut exactement un commandant (les partenaires ne sont pas encore gérés)")
        if draft.get("mythic_url"):
            problems.append("ce brouillon est déjà dans Mythic Tools : utilise la mise à jour (mythic_update_deck)")
        return {
            "action": "create_deck",
            "draft_id": draft_id,
            "name": draft["name"],
            "commander": boards["commander"][0][1] if boards["commander"] else None,
            "privacy": privacy,
            "counts": {b: sum(q for q, _ in cards) for b, cards in boards.items()},
            "already_in_mythic": draft.get("mythic_url"),
            "problems": problems,
            "ready": not problems,
            "collection": "Les cartes sont prises dans tes boîtes/classeurs (exemplaires libres uniquement) ; "
                          "les cartes déjà dans un autre deck n'y sont pas touchées.",
            "shopping": self._shopping(deck),
        }

    def _shopping(self, deck: Deck) -> dict[str, Any]:
        with self.db.tx() as conn:
            shop = collection.shopping_list(conn, deck)
        return {"count": shop["count"], "total_eur": shop["total_eur"],
                "cards": [f"{c['quantity']} {c['name']}" for c in shop["cards"]][:40]}

    async def push_draft(self, draft_id: int, privacy: str = "unlisted") -> dict[str, Any]:
        preview = await self.preview_draft(draft_id, privacy)
        if not preview["ready"]:
            raise MythicError("Impossible de créer le deck : " + " ; ".join(preview["problems"]))
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        text = decklist_text(boards["main"], boards["sideboard"], boards["maybeboard"])
        same_name = await self._decks_named(draft["name"])
        if same_name:
            raise MythicError(
                f"Un deck « {draft['name']} » existe déjà dans Mythic Tools ({', '.join(same_name)}), sans doute "
                "laissé par une tentative précédente : supprime-le dans Mythic ou renomme le brouillon (save_draft "
                "avec un autre nom), puis relance.")
        try:
            result = await self.writer.create_deck(name=draft["name"], commander=preview["commander"],
                                                   privacy=privacy, cards_text=text)
        except MythicError as exc:
            self._log("create_deck", None, "error", {"draft_id": draft_id, "error": str(exc)})
            raise
        self._log("create_deck", result["url"], self._write_status(result),
                  {"draft_id": draft_id, "decklist": draft["decklist"], **result})
        with self.db.tx() as conn:
            conn.execute("UPDATE drafts SET mythic_url = ? WHERE id = ?", (result["url"], draft_id))
        self._after_write(result)
        return result

    @staticmethod
    def _write_status(result: dict[str, Any]) -> str:
        return "partial" if result.get("error_after_create") else "ok"

    def _after_write(self, result: dict[str, Any], source_id: int | None = None) -> None:
        source_id = source_id or self._register_source(result["url"])
        if source_id:
            self.sync.start_background([source_id], trigger="mythic")
            result["synced_in_cardbrain"] = True
        if result.get("error_after_create"):
            result["warning"] = (f"Deck créé dans Mythic Tools ({result['url']}), mais l'étape suivante a échoué "
                                 f"({result['error_after_create']}). Ne relance pas la création : vérifie le deck "
                                 "dans Mythic, complète-le avec mythic_add_cards et relie-le avec "
                                 "mythic_link_collection.")
        elif (result.get("collection") or {}).get("linked_to_collection") is False:
            result["warning"] = ("Deck écrit, mais la liaison avec la collection a échoué "
                                 f"({result['collection'].get('error') or 'raison inconnue'}) : relance-la "
                                 "(mythic_link_collection) ou fais « Update to Match Collection » dans Mythic.")

    # --- update a deck CardBrain created from its draft ------------------------------------------

    async def preview_update(self, draft_id: int, privacy: str | None = None) -> dict[str, Any]:
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        if not draft:
            raise MythicError(f"Brouillon {draft_id} introuvable.")
        url = draft.get("mythic_url")
        problems = []
        if not url:
            problems.append("ce brouillon n'est pas encore dans Mythic Tools : crée-le d'abord (mythic_create_deck)")
        elif not self._created_by_cardbrain(url):
            problems.append("ce deck n'a pas été créé par CardBrain")
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        if deck.unresolved:
            problems.append("cartes non reconnues : " + ", ".join(deck.unresolved))
        if len(boards["commander"]) != 1:
            problems.append("il faut exactement un commandant")
        old: dict[tuple[str, str], int] = {}
        if url:
            with self.db.tx() as conn:
                row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
                logged = conn.execute("SELECT details FROM mythic_writes WHERE target = ? AND status IN ('ok', 'partial') AND "
                                      "action IN ('create_deck', 'update_deck') ORDER BY id DESC LIMIT 1",
                                      (url,)).fetchone()
            if row:  # what Mythic really holds, if it has been synced
                old = self._synced_counts(row["id"])
            if not old and logged and json.loads(logged["details"]).get("decklist"):
                old = self._counts(await self.analyzer.from_text(json.loads(logged["details"])["decklist"]))
            if privacy is None and logged:
                privacy = json.loads(logged["details"]).get("privacy")
        diff = collection._diff(old, self._counts(deck))
        return {
            "action": "update_deck", "draft_id": draft_id, "deck_url": url, "name": draft["name"],
            "commander": boards["commander"][0][1] if boards["commander"] else None,
            "privacy": privacy or "unlisted",
            "added": [f"{x['quantity']} {x['name']} ({x['board']})" for x in diff["added"]],
            "removed": [f"{x['quantity']} {x['name']} ({x['board']})" for x in diff["removed"]],
            "problems": problems, "ready": not problems and bool(diff["added"] or diff["removed"]),
            "how": "Mythic Tools ne sait pas retirer des cartes par import : le deck est supprimé en remettant ses "
                   "cartes dans leurs boîtes/classeurs d'origine, puis recréé avec la nouvelle liste et relié à la "
                   "collection. Le lien du deck change et ses parties enregistrées dans Mythic sont perdues.",
            "shopping": self._shopping(deck),
        }

    async def update_deck(self, draft_id: int, privacy: str | None = None) -> dict[str, Any]:
        preview = await self.preview_update(draft_id, privacy)
        if not preview["ready"]:
            raise MythicError("Mise à jour impossible : " + (" ; ".join(preview["problems"]) or "aucun changement"))
        old_url = preview["deck_url"]
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        text = decklist_text(boards["main"], boards["sideboard"], boards["maybeboard"])
        try:
            deleted = await self.writer.delete_deck(old_url)
        except MythicError as exc:
            self._log("update_deck", old_url, "error", {"step": "delete", "error": str(exc)})
            raise
        self._log("delete_deck", old_url, "ok", {**deleted, "reason": "update", "draft_id": draft_id})
        self._forget_deck(old_url)
        try:
            result = await self.writer.create_deck(name=draft["name"], commander=preview["commander"],
                                                   privacy=preview["privacy"], cards_text=text)
        except MythicError as exc:
            self._log("update_deck", old_url, "error", {"step": "create", "error": str(exc), "draft_id": draft_id})
            raise MythicError(f"L'ancien deck a été supprimé (cartes rendues à la collection) mais la recréation a "
                              f"échoué : {exc}. Le brouillon est intact : relance mythic_create_deck.") from exc
        details = {"draft_id": draft_id, "decklist": draft["decklist"], "replaces": old_url, **result}
        self._log("create_deck", result["url"], self._write_status(result), details)
        self._log("update_deck", result["url"], self._write_status(result),
                  {**details, "added": preview["added"], "removed": preview["removed"]})
        with self.db.tx() as conn:
            conn.execute("UPDATE drafts SET mythic_url = ? WHERE id = ?", (result["url"], draft_id))
        self._after_write(result)
        result.update(replaces=old_url, added=preview["added"], removed=preview["removed"],
                      cards_back_in_collection=deleted.get("cards_back_in_collection"))
        return result

    def _forget_deck(self, url: str) -> None:
        with self.db.tx() as conn:
            row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
            if row:
                store.delete_source(conn, row["id"])
            conn.execute("UPDATE drafts SET mythic_url = NULL WHERE mythic_url = ?", (url,))

    # --- link a deck to the collection -----------------------------------------------------------

    async def link_collection(self, target: str) -> dict[str, Any]:
        url, source_id = self._deck_url(target)
        try:
            result = await self.writer.link_collection(url)
        except MythicError as exc:
            self._log("link_collection", url, "error", {"error": str(exc)})
            raise
        self._log("link_collection", url, "ok", result)
        if source_id:
            self.sync.start_background([source_id], trigger="mythic")
        return result

    # --- discover the user's decks and binders ---------------------------------------------------

    async def discover(self, apply: bool = False) -> dict[str, Any]:
        found = await self.writer.discover()
        ignored = set(self._setting("discovery_ignored", []))
        with self.db.tx() as conn:
            tracked = {r["url"] for r in conn.execute("SELECT url FROM sources")}
        items = [{**x, "kind": "deck"} for x in found["decks"]] + found["lists"]
        new = [x for x in items if x["url"] not in tracked and x["url"] not in ignored]
        result = {
            "decks": len(found["decks"]), "binders_and_boxes": len(found["lists"]),
            "new": [{"name": x["name"], "kind": x["kind"], "url": x["url"]} for x in new],
            "already_tracked": sum(1 for x in items if x["url"] in tracked),
            "ignored": sorted(x["name"] for x in items if x["url"] in ignored),
            "responses": found["responses"],
        }
        if not items:
            result["warning"] = "Rien trouvé : la page Decks/Collection de Mythic a peut-être changé."
        if apply:
            ids = [sid for sid in (self._register_source(x["url"]) for x in new) if sid]
            if ids:
                self.sync.start_background(ids, trigger="discovery")
            result["added"] = len(ids)
            self._set_setting("discovery_auto", True)
            self._log("discover", None, "ok", {"added": [x["name"] for x in new]})
        return result

    @property
    def discovery_auto(self) -> bool:
        return bool(self._setting("discovery_auto", False))

    # --- add cards to an existing deck ---------------------------------------------------------

    async def preview_add(self, target: str, decklist: str) -> dict[str, Any]:
        url, source_id = self._deck_url(target)
        deck = await self.analyzer.from_text(decklist)
        boards = self._boards(deck)
        boards["main"] = boards["commander"] + boards["main"]  # a 'Commander' header here just means cards
        return {
            "action": "add_cards", "deck_url": url, "source_id": source_id,
            "cards": {b: [f"{q} {n}" for q, n in boards[b]] for b in ("main", "sideboard", "maybeboard") if boards[b]},
            "count": sum(q for b in ("main", "sideboard", "maybeboard") for q, _ in boards[b]),
            "problems": ["cartes non reconnues : " + ", ".join(deck.unresolved)] if deck.unresolved else [],
            "ready": not deck.unresolved and bool(parse_decklist(decklist)),
            "note": "Les cartes sont ajoutées puis reliées à la collection (exemplaires libres de tes classeurs). "
                    "Pour retirer des cartes d'un deck créé par CardBrain : modifie son brouillon puis mythic_update_deck.",
        }

    async def add_cards(self, target: str, decklist: str) -> dict[str, Any]:
        preview = await self.preview_add(target, decklist)
        if not preview["ready"]:
            raise MythicError("Ajout impossible : " + (" ; ".join(preview["problems"]) or "liste vide"))
        deck = await self.analyzer.from_text(decklist)
        boards = self._boards(deck)
        text = decklist_text(boards["commander"] + boards["main"], boards["sideboard"], boards["maybeboard"])
        try:
            result = await self.writer.add_cards(preview["deck_url"], text)
        except MythicError as exc:
            self._log("add_cards", preview["deck_url"], "error", {"error": str(exc), "cards": preview["cards"]})
            raise
        self._log("add_cards", preview["deck_url"], "ok", {**result, "cards": preview["cards"]})
        self._after_write(result, preview["source_id"])
        return result

    # --- delete a deck CardBrain created ----------------------------------------------------------

    async def delete_deck(self, url: str) -> dict[str, Any]:
        url = url.strip().rstrip("/")
        if not self._created_by_cardbrain(url):
            raise MythicError("Par sécurité, CardBrain ne supprime que les decks qu'il a lui-même créés.")
        try:
            result = await self.writer.delete_deck(url)
        except MythicError as exc:
            self._log("delete_deck", url, "error", {"error": str(exc)})
            raise
        self._log("delete_deck", url, "ok", result)
        self._forget_deck(url)
        return result
