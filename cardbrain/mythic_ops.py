"""Changes made in Mythic Tools on the user's behalf: preview first, then act, always logged."""

from __future__ import annotations

import json
import logging
from typing import Any

from . import drafts, store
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
            return conn.execute("SELECT 1 FROM mythic_writes WHERE action = 'create_deck' AND status = 'ok' "
                                "AND target = ?", (url,)).fetchone() is not None

    # --- helpers -------------------------------------------------------------------------------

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
        }

    async def push_draft(self, draft_id: int, privacy: str = "unlisted") -> dict[str, Any]:
        preview = await self.preview_draft(draft_id, privacy)
        if not preview["ready"]:
            raise MythicError("Impossible de créer le deck : " + " ; ".join(preview["problems"]))
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        text = decklist_text(boards["main"], boards["sideboard"], boards["maybeboard"])
        try:
            result = await self.writer.create_deck(name=draft["name"], commander=preview["commander"],
                                                   privacy=privacy, cards_text=text)
        except MythicError as exc:
            self._log("create_deck", None, "error", {"draft_id": draft_id, "error": str(exc)})
            raise
        self._log("create_deck", result["url"], "ok", {"draft_id": draft_id, **result})
        with self.db.tx() as conn:
            conn.execute("UPDATE drafts SET mythic_url = ? WHERE id = ?", (result["url"], draft_id))
        if privacy != "private":
            source_id = self._register_source(result["url"])
            if source_id:
                self.sync.start_background([source_id], trigger="mythic")
                result["synced_in_cardbrain"] = True
        else:
            result["note"] = "Deck privé : CardBrain ne peut pas le synchroniser (lien non partagé)."
        return result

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
            "note": "Les cartes sont ajoutées (Mythic Tools ne retire rien lors d'un import).",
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
        if preview["source_id"]:
            self.sync.start_background([preview["source_id"]], trigger="mythic")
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
        with self.db.tx() as conn:
            row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
            if row:
                store.delete_source(conn, row["id"])
            conn.execute("UPDATE drafts SET mythic_url = NULL WHERE mythic_url = ?", (url,))
        return result
