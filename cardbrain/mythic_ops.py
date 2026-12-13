"""Changes made in Mythic Tools on the user's behalf: preview first, then act, always logged."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from . import collection, drafts, store, versions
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

    def _resync(self, source_ids: list[int]) -> None:
        """A write moves physical copies, so the collection markers of every deck may change (a free binder copy
        now used, a slot left unowned…): resync everything. If a full sync is already running, at least the
        decks touched are synced after it."""
        if not self.sync.start_background(None, trigger="mythic") and source_ids:
            self.sync.start_background(source_ids, trigger="mythic")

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

    async def _deck_identity(self, target: str) -> dict[str, Any]:
        """URL, CardBrain source and name of a deck of the user's Mythic account: a synced deck (name, id, URL),
        or any URL of the account (found by the discovery, e.g. a deck CardBrain lost track of)."""
        target = target.strip()
        if DECK_URL.match(target):
            url = target.rstrip("/").replace("://www.", "://")
            with self.db.tx() as conn:
                row = conn.execute("SELECT id, name FROM sources WHERE url = ?", (url,)).fetchone()
            if row and row["name"]:
                return {"url": url, "source_id": row["id"], "name": row["name"]}
            with self.db.tx() as conn:  # created by CardBrain, not synced yet: the journal knows its name
                logged = conn.execute("SELECT details FROM mythic_writes WHERE action = 'create_deck' AND target = ? "
                                      "AND status IN ('ok', 'partial') ORDER BY id DESC LIMIT 1", (url,)).fetchone()
            if logged and (json.loads(logged["details"]) or {}).get("name"):
                return {"url": url, "source_id": row["id"] if row else None,
                        "name": json.loads(logged["details"])["name"]}
            found = await self.writer.discover()
            match = next((d for d in found["decks"] if d["url"].rstrip("/") == url), None)
            if not match:
                raise MythicError("Ce deck n'est pas dans ton compte Mythic Tools (ou il a déjà été supprimé).")
            return {"url": url, "source_id": row["id"] if row else None, "name": match["name"]}
        url, source_id = self._deck_url(target)
        with self.db.tx() as conn:
            name = conn.execute("SELECT name FROM sources WHERE id = ?", (source_id,)).fetchone()["name"]
        return {"url": url, "source_id": source_id, "name": name}

    def _check_name(self, url: str, name: str | None, deck_name: str | None, action: str) -> None:
        """Deleting a deck CardBrain did not create needs its exact name back: no wrong deck from a bad link."""
        if self._created_by_cardbrain(url):
            return
        if not name or not deck_name or deck_name.strip().casefold() != name.strip().casefold():
            raise MythicError(f"Ce deck n'a pas été créé par CardBrain : pour {action}, rappelle l'outil avec "
                              f"deck_name = « {name or '?'} » (son nom exact), après l'accord explicite de "
                              "l'utilisateur.")

    # --- create a deck from a draft ------------------------------------------------------------

    async def preview_draft(self, draft_id: int, privacy: str = "unlisted",
                            take_from_decks: bool = False) -> dict[str, Any]:
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        if not draft:
            raise MythicError(f"Brouillon {draft_id} introuvable.")
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        from_decks = self._moves_plan(self._wanted(deck))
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
            "collection": "Les cartes sont prises dans tes boîtes/classeurs (exemplaires libres uniquement)"
                          + (" puis dans tes autres decks (voir from_other_decks)." if take_from_decks else
                             " ; les cartes déjà dans un autre deck n'y sont pas touchées (take_from_decks=true pour "
                             "les y prendre, voir from_other_decks)."),
            "take_from_decks": take_from_decks,
            "from_other_decks": from_decks,
            "shopping": self._shopping(deck, from_decks["moves"] if take_from_decks else None),
            "version": {"now": None, "next": versions.first(draft["name"])["next"]},
        }

    def _shopping(self, deck: Deck, moved: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with self.db.tx() as conn:
            shop = collection.shopping_list(conn, deck)
        taken: dict[str, int] = {}
        for m in moved or []:
            taken[m["name"]] = taken.get(m["name"], 0) + m["quantity"]
        cards, total = [], 0.0
        for c in shop["cards"]:
            qty = c["quantity"] - min(c["quantity"], taken.get(c["name"], 0))
            if qty:
                cards.append(f"{qty} {c['name']}")
                total += (c.get("price_eur") or 0) * qty
        return {"count": sum(int(x.split(" ", 1)[0]) for x in cards), "total_eur": round(total, 2), "cards": cards[:40]}

    # --- take cards from the user's other decks ------------------------------------------------------

    TAKE_EFFECT = ("Chaque carte est prise dans le deck indiqué (« Take from another deck » de Mythic) : ce deck "
                   "garde la carte, marquée non possédée, et elle apparaît dans sa liste d'achat.")

    @staticmethod
    def _wanted(deck: Deck) -> list[tuple[str, int]]:
        out: dict[str, int] = {}
        for e in deck.board("commander", "main", "sideboard"):
            if e.card and "Basic" not in (e.card.get("type_line") or ""):
                out[e.name] = out.get(e.name, 0) + e.quantity
        return list(out.items())

    def _moves_plan(self, wanted: list[tuple[str, int]], for_source: int | None = None) -> dict[str, Any]:
        with self.db.tx() as conn:
            return collection.deck_moves(conn, wanted, for_source)

    def _with_names(self, moves: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The deck page may show a card under its French (printed) name: give the writer every name."""
        out = []
        with self.db.tx() as conn:
            for m in moves:
                rows = conn.execute(
                    "SELECT c.printed_name, o.name_fr FROM cards c LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id "
                    "WHERE c.name = ? COLLATE NOCASE", (m["name"],)).fetchall()
                names = [m["name"], m["name"].split(" // ")[0]]
                names += [x for r in rows for x in (r["printed_name"], r["name_fr"]) if x]
                out.append({**m, "names": list(dict.fromkeys(names))})
        return out

    def _deck_ids(self, names: list[str]) -> list[int]:
        if not names:
            return []
        with self.db.tx() as conn:
            marks = ", ".join("?" * len(names))
            return [r["id"] for r in conn.execute(
                f"SELECT id FROM sources WHERE kind = 'deck' AND name IN ({marks})", names)]

    async def _take(self, url: str, moves: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            result = await self.writer.take_from_decks(url, self._with_names(moves), source_mode="unlink")
        except MythicError as exc:
            self._log("take_from_decks", url, "error", {"error": str(exc), "moves": moves})
            raise
        status = "ok" if not result["failed"] else ("partial" if result["taken"] else "error")
        self._log("take_from_decks", url, status, result)
        touched = self._deck_ids(sorted({m["from_deck"] for m in result["taken"]}))
        if touched:  # the decks that gave a copy now show it as unowned
            self._resync(touched)
        return result

    async def preview_take(self, target: str, cards: list[str] | None = None) -> dict[str, Any]:
        url, source_id = self._deck_url(target)
        if not source_id:
            raise MythicError("Ce deck n'est pas encore synchronisé dans CardBrain : lance trigger_sync, puis réessaie.")
        with self.db.tx() as conn:
            marked = collection.status_moves(conn, source_id, cards)
            wanted = collection.unlinked_cards(conn, source_id)
        if marked is not None:  # Mythic's own markers say which cards offer "Take from another deck", and from where
            return {"action": "take_from_decks", "deck_url": url, "source_id": source_id, **marked,
                    "effect": self.TAKE_EFFECT, "ready": bool(marked["moves"])}
        if cards:
            keep = {c.strip().casefold() for c in cards if c.strip()}
            wanted = [(n, q) for n, q in wanted if n.casefold() in keep or n.split(" // ")[0].casefold() in keep]
        plan = self._moves_plan(wanted, source_id)
        return {"action": "take_from_decks", "deck_url": url, "source_id": source_id,
                "unlinked_cards": sum(q for _, q in wanted), **plan, "effect": self.TAKE_EFFECT,
                "ready": bool(plan["moves"])}

    async def take_from_decks(self, target: str, cards: list[str] | None = None) -> dict[str, Any]:
        preview = await self.preview_take(target, cards)
        if not preview["ready"]:
            raise MythicError("Aucune carte de ce deck n'est disponible dans tes autres decks (reliée à la collection).")
        result = await self._take(preview["deck_url"], preview["moves"])
        self._resync([preview["source_id"]])
        return result

    async def push_draft(self, draft_id: int, privacy: str = "unlisted", take_from_decks: bool = False,
                         request: str | None = None, summary: str | None = None) -> dict[str, Any]:
        preview = await self.preview_draft(draft_id, privacy, take_from_decks)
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
                  {"draft_id": draft_id, "decklist": draft["decklist"], "request": request, "summary": summary,
                   **result})
        first = versions.first(draft["name"])
        with self.db.tx() as conn:
            drafts.link(conn, draft_id, result["url"])
            versions.expect(conn, result["url"], major=first["major"], name=draft["name"], request=request,
                            summary=summary)
        result["version"] = {"version": first["next"]}
        moves = preview["from_other_decks"]["moves"]
        if take_from_decks and moves and not result.get("error_after_create"):
            await self._take_after_write(result, moves)
        self._after_write(result)
        return result

    async def _take_after_write(self, result: dict[str, Any], moves: list[dict[str, Any]]) -> None:
        """The deck is written: a failure here is reported, never raised (the deck must not look lost)."""
        try:
            result["from_other_decks"] = await self._take(result["url"], moves)
        except MythicError as exc:
            result["from_other_decks"] = {"taken": [], "failed": moves, "error": str(exc)}

    @staticmethod
    def _write_status(result: dict[str, Any]) -> str:
        return "partial" if result.get("error_after_create") else "ok"

    def _after_write(self, result: dict[str, Any], source_id: int | None = None) -> None:
        source_id = source_id or self._register_source(result["url"])
        if source_id:
            self._resync([source_id])
            result["synced_in_cardbrain"] = True
        if result.get("error_after_create"):
            result["warning"] = (f"Deck créé dans Mythic Tools ({result['url']}), mais l'étape suivante a échoué "
                                 f"({result['error_after_create']}). Ne relance pas la création : vérifie le deck "
                                 "dans Mythic, complète-le avec mythic_add_cards et relie-le avec "
                                 "mythic_link_collection.")
        elif (result.get("collection") or {}).get("linked_to_collection") is False:
            result["warning"] = ("Deck écrit, mais la liaison avec la collection a échoué "
                                 f"({result['collection'].get('error') or 'raison inconnue'}) : relance-la "
                                 "(mythic_link_collection) ou, dans Mythic, ⋮ → Collection Status → Apply actions based on collection.")

    # --- versions (cardbrain/versions.py) --------------------------------------------------------------

    def _upcoming(self, url: str | None, name: str | None) -> dict[str, Any]:
        with self.db.tx() as conn:
            return versions.upcoming(conn, url, name)

    @staticmethod
    def _version_preview(up: dict[str, Any]) -> dict[str, Any]:
        out = {"now": up["now"], "next": up["next"]}
        if up.get("new_name") and up["new_name"] != up.get("name"):
            out["rename_to"] = up["new_name"]
        return out

    async def _new_version(self, url: str, name: str | None, request: str | None,
                           summary: str | None) -> dict[str, Any]:
        """A change was just made to this deck through CardBrain: it becomes the deck's next version (recorded by the
        sync that follows, with the user's request), and the deck is renamed in Mythic to carry it ("Eirdu v5"). A
        failed renaming is reported, never raised: the change itself is done."""
        with self.db.tx() as conn:
            up = versions.upcoming(conn, url, name)
            versions.expect(conn, url, major=up["major"], name=up["new_name"], request=request, summary=summary)
        out: dict[str, Any] = {"version": up["next"], "previous_version": up["now"]}
        if not name or not up["new_name"] or up["new_name"] == name:
            return out
        try:
            renamed = await self.writer.rename_deck(url, up["new_name"], expected_name=name)
        except MythicError as exc:
            self._log("rename_deck", url, "error", {"from": name, "to": up["new_name"], "error": str(exc)})
            out["rename_error"] = (f"Deck pas renommé « {up['new_name']} » dans Mythic ({exc}) : renomme-le à la "
                                   "main, ou il le sera au prochain changement.")
            return out
        self._log("rename_deck", url, "ok", {"from": name, "to": up["new_name"]})
        out["renamed"] = renamed["name"]
        return out

    # --- change a deck to match a draft (removals included) ---------------------------------------------

    IN_PLACE = ("Le deck est modifié sur place dans Mythic Tools, comme à la main : les cartes retirées qui étaient "
                "prises dans la collection retournent dans leur boîte/classeur d'origine, les nouvelles sont importées "
                "puis prises dans tes classeurs (exemplaires libres). Les autres cartes ne bougent pas et gardent leur "
                "lien avec la collection ; le lien du deck et ses parties enregistrées sont conservés.")
    RECREATE = ("Le commandant change : le deck est supprimé (ses cartes retournent dans leurs boîtes/classeurs), "
                "puis recréé avec la nouvelle liste et relié à la collection. Le lien du deck change, ses parties "
                "enregistrées dans Mythic sont perdues et les impressions choisies à la main peuvent changer.")

    def _synced_at(self, source_id: int) -> str | None:
        with self.db.tx() as conn:
            row = conn.execute("SELECT last_synced_at FROM sources WHERE id = ?", (source_id,)).fetchone()
        return row["last_synced_at"] if row else None

    def _logged_write(self, url: str) -> dict[str, Any] | None:
        with self.db.tx() as conn:
            row = conn.execute("SELECT details FROM mythic_writes WHERE target = ? AND status IN ('ok', 'partial') AND "
                               "action IN ('create_deck', 'update_deck') ORDER BY id DESC LIMIT 1", (url,)).fetchone()
        return json.loads(row["details"]) if row and row["details"] else None

    async def _current(self, url: str, source_id: int | None, max_age: int | None) -> dict[str, Any]:
        """What the Mythic deck holds now, by board. Read again from Mythic when CardBrain's copy is older than
        `max_age` seconds (None: never), or missing; else the last sync; else the list CardBrain last wrote."""
        if source_id is None and max_age is not None:
            source_id = self._register_source(url)  # a deck of the account CardBrain did not sync yet
        read_error = None
        if source_id:
            before = self._synced_at(source_id)
            old = before and datetime.fromisoformat(before) < datetime.now(UTC) - timedelta(seconds=max_age or 0)
            if max_age is not None and (not before or old):
                await self.sync.run([source_id], trigger="mythic")
                if self._synced_at(source_id) == before:
                    with self.db.tx() as conn:
                        row = conn.execute("SELECT last_error FROM sources WHERE id = ?", (source_id,)).fetchone()
                    read_error = (row["last_error"] if row else None) or "lecture impossible"
            counts = self._synced_counts(source_id)
            if counts:
                return {"counts": counts, "source_id": source_id, "read_at": self._synced_at(source_id),
                        "read_error": read_error, "source": "mythic"}
        logged = self._logged_write(url)
        if logged and logged.get("decklist"):
            return {"counts": self._counts(await self.analyzer.from_text(logged["decklist"])), "source_id": source_id,
                    "read_at": None, "read_error": read_error, "source": "journal"}
        return {"counts": {}, "source_id": source_id, "read_at": None, "read_error": read_error, "source": None}

    async def preview_update(self, draft_id: int, privacy: str | None = None, deck: str | None = None,
                             recreate: bool = False, max_age: int | None = 600) -> dict[str, Any]:
        """Changes that make the Mythic deck match the draft. `max_age`: read the deck again from Mythic when
        CardBrain's copy is older than that (seconds); None reads nothing (fast, for a page)."""
        plan = await self._plan_update(draft_id, privacy, deck, recreate, max_age)
        return {k: v for k, v in plan.items() if not k.startswith("_")}

    async def _plan_update(self, draft_id: int, privacy: str | None, deck: str | None, recreate: bool,
                           max_age: int | None) -> dict[str, Any]:
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        if not draft:
            raise MythicError(f"Brouillon {draft_id} introuvable.")
        url, current_name, source_id = draft.get("mythic_url"), None, None
        if deck:  # any deck of the account, e.g. one the user built: the draft becomes its new content
            ident = await self._deck_identity(deck)
            url, current_name, source_id = ident["url"], ident["name"], ident["source_id"]
        elif url:
            with self.db.tx() as conn:
                row = conn.execute("SELECT id, name FROM sources WHERE url = ?", (url,)).fetchone()
            current_name, source_id = (row["name"], row["id"]) if row else (None, None)
        problems = []
        if not url:
            problems.append("ce brouillon n'est pas encore dans Mythic Tools : crée-le (mythic_create_deck) ou "
                            "indique le deck Mythic à modifier (deck)")
        new = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(new)
        if new.unresolved:
            problems.append("cartes non reconnues : " + ", ".join(new.unresolved))
        if len(boards["commander"]) != 1:
            problems.append("il faut exactement un commandant")
        current = await self._current(url, source_id, max_age) if url else {
            "counts": {}, "source_id": None, "read_at": None, "read_error": None, "source": None}
        old = current["counts"]
        if url and not current_name and current["source_id"]:
            with self.db.tx() as conn:
                row = conn.execute("SELECT name FROM sources WHERE id = ?", (current["source_id"],)).fetchone()
            current_name = row["name"] if row else None
        logged = self._logged_write(url) if url else None
        if privacy is None and logged:
            privacy = logged.get("privacy")
        diff = collection._diff(old, self._counts(new))
        old_cmd = sorted(n for b, n in old if b == "commander")
        new_cmd = sorted(n for _, n in boards["commander"])
        commander_change = bool(old) and old_cmd != new_cmd
        if url and not old:
            problems.append("contenu actuel du deck inconnu (" + (current["read_error"] or "jamais lu") + ") : lance "
                            "trigger_sync sur ce deck, puis réessaie")
        if commander_change and not recreate:
            problems.append(f"le commandant change ({' + '.join(old_cmd) or '?'} → {' + '.join(new_cmd)}) : Mythic ne "
                            "permet pas de le changer sur place. Si l'utilisateur accepte que le deck soit supprimé "
                            "puis recréé (lien et parties perdus), rappelle avec recreate=true")
        created = self._created_by_cardbrain(url) if url else None
        method = "recreate" if recreate else "in_place"
        if current["source_id"] or source_id:  # the copies this deck already took from the collection are owned
            new.source = {"id": current["source_id"] or source_id}
        preview = {
            "action": "update_deck", "draft_id": draft_id, "deck_url": url, "name": draft["name"],
            "deck": current_name, "replaces_deck": current_name, "created_by_cardbrain": created, "method": method,
            "confirm_with": {"deck_name": current_name} if recreate and url and not created else None,
            "commander": boards["commander"][0][1] if boards["commander"] else None,
            "privacy": privacy or "unlisted",
            "current_from": {"mythic": f"Mythic Tools, lu le {current['read_at']}",
                             "journal": "dernière liste écrite par CardBrain (deck pas encore relu)"}.get(current["source"]),
            "added": [f"{x['quantity']} {x['name']} ({x['board']})" for x in diff["added"]],
            "removed": [f"{x['quantity']} {x['name']} ({x['board']})" for x in diff["removed"]],
            "problems": problems, "ready": not problems and bool(diff["added"] or diff["removed"]),
            "how": self.RECREATE if recreate else self.IN_PLACE,
            "shopping": self._shopping(new),
        }
        if url:  # the version this change makes, and the deck's new name in Mythic (recreate: the draft's name)
            up = self._upcoming(url, current_name)
            if recreate:
                up["name"], up["new_name"] = current_name, versions.versioned_name(draft["name"], up["major"])
            preview["version"] = self._version_preview(up)
        if url:  # what the user is shown: a confirmation applies these changes, not others
            self._set_setting(f"update_preview:{draft_id}", {"url": url, "added": preview["added"],
                                                              "removed": preview["removed"]})
        preview["_diff"] = diff
        return preview

    async def update_deck(self, draft_id: int, privacy: str | None = None, deck: str | None = None,
                          deck_name: str | None = None, recreate: bool = False, request: str | None = None,
                          summary: str | None = None) -> dict[str, Any]:
        # Only the changes the user was shown: read the deck again right before changing it (it may have been edited
        # in Mythic since), and stop if the changes differ from the last preview of this draft.
        shown = self._setting(f"update_preview:{draft_id}")
        preview = await self._plan_update(draft_id, privacy, deck, recreate, max_age=60)
        if not preview["ready"]:
            raise MythicError("Mise à jour impossible : " + (" ; ".join(preview["problems"]) or "aucun changement"))
        if shown and shown.get("url") == preview["deck_url"] and (
                shown.get("added"), shown.get("removed")) != (preview["added"], preview["removed"]):
            raise MythicError("Le deck (dans Mythic Tools) ou le brouillon a changé depuis l'aperçu : rien n'a été "
                              "modifié. Changements "
                              "à faire maintenant : ajouts " + (", ".join(preview["added"]) or "aucun") + " ; retraits "
                              + (", ".join(preview["removed"]) or "aucun") + ". Montre-les à l'utilisateur et "
                              "relance après son accord.")
        if recreate:
            return await self._recreate(draft_id, preview, deck_name, request, summary)
        return await self._update_in_place(draft_id, preview, request, summary)

    async def _update_in_place(self, draft_id: int, preview: dict[str, Any], request: str | None = None,
                               summary: str | None = None) -> dict[str, Any]:
        url, diff = preview["deck_url"], preview["_diff"]
        removals = self._with_names([{"name": x["name"], "board": x["board"], "quantity": x["quantity"]}
                                     for x in diff["removed"] if x["board"] != "commander"])
        added = {b: [(x["quantity"], x["name"]) for x in diff["added"] if x["board"] == b]
                 for b in ("main", "sideboard", "maybeboard")}
        text = decklist_text(added["main"], added["sideboard"], added["maybeboard"])
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
        try:
            result = await self.writer.update_deck(url, removals, text)
        except MythicError as exc:
            self._log("update_deck", url, "error", {"draft_id": draft_id, "error": str(exc),
                                                    "added": preview["added"], "removed": preview["removed"]})
            raise
        warnings = []
        if result.get("failed_removals"):
            warnings.append("Pas retirées (à retirer à la main dans Mythic, en gardant « Restore cards into "
                            "collection » coché) : " + ", ".join(f"{x['quantity']} {x['name']} ({x['board']}) — "
                                                                  f"{x['error']}" for x in result["failed_removals"]))
        if result.get("import_error"):
            warnings.append(f"Import des nouvelles cartes échoué ({result['import_error']}) : relance "
                            "mythic_add_cards avec : " + ", ".join(preview["added"]))
        if result.get("failed_cards"):
            warnings.append("Cartes non reconnues par Mythic à l'import : " + ", ".join(result["failed_cards"]))
        if (result.get("collection") or {}).get("linked_to_collection") is False:
            warnings.append("Nouvelles cartes pas encore prises dans les classeurs ("
                            f"{result['collection'].get('error') or 'raison inconnue'}) : relance "
                            "mythic_link_collection.")
        # The writer's detail (copies removed and how many went back to a binder, cards imported) is kept apart
        # from the changes the user approved.
        done = {**{k: v for k, v in result.items() if k not in ("removed", "added")},
                "method": "in_place", "added": preview["added"], "removed": preview["removed"],
                "removed_in_mythic": result.get("removed", []), "imported": result.get("added"),
                "cards_back_in_collection": sum(x.get("back_in_collection", 0) for x in result.get("removed", []))}
        if warnings:
            done["warnings"] = warnings
        self._log("update_deck", url, "partial" if warnings else "ok", {
            "draft_id": draft_id, "decklist": draft["decklist"], "name": preview["deck"] or draft["name"],
            "request": request, "summary": summary, **done})
        with self.db.tx() as conn:
            drafts.link(conn, draft_id, url)
        self._set_setting(f"update_preview:{draft_id}", None)
        done["version"] = await self._new_version(url, preview["deck"], request, summary)
        if done["version"].get("rename_error"):
            done.setdefault("warnings", []).append(done["version"]["rename_error"])
        source_id = self._register_source(url)
        if source_id:
            self._resync([source_id])
        done["synced_in_cardbrain"] = bool(source_id)
        return done

    async def _recreate(self, draft_id: int, preview: dict[str, Any], deck_name: str | None,
                        request: str | None = None, summary: str | None = None) -> dict[str, Any]:
        """Delete then recreate (only way to change the commander): cards back in their boxes/binders, then taken
        again by the new deck, which is the next version of the old one (its history follows it; its name is the
        draft's, with the version)."""
        old_url = preview["deck_url"]
        self._check_name(old_url, preview["replaces_deck"], deck_name, "le remplacer")
        with self.db.tx() as conn:
            draft = drafts.get(conn, draft_id)
            versions.ensure_start(conn, old_url)
            up = versions.upcoming(conn, old_url, preview["replaces_deck"])
        new_name = versions.versioned_name(draft["name"], up["major"])
        deck = await self.analyzer.from_text(draft["decklist"], commander=draft["commander"])
        boards = self._boards(deck)
        text = decklist_text(boards["main"], boards["sideboard"], boards["maybeboard"])
        try:
            deleted = await self.writer.delete_deck(old_url, expected_name=preview["replaces_deck"])
        except MythicError as exc:
            self._log("update_deck", old_url, "error", {"step": "delete", "error": str(exc)})
            raise
        self._log("delete_deck", old_url, "ok", {**deleted, "reason": "update", "draft_id": draft_id})
        self._forget_deck(old_url, keep_drafts=True)
        try:
            result = await self.writer.create_deck(name=new_name, commander=preview["commander"],
                                                   privacy=preview["privacy"], cards_text=text)
        except MythicError as exc:
            self._log("update_deck", old_url, "error", {"step": "create", "error": str(exc), "draft_id": draft_id})
            raise MythicError(f"L'ancien deck a été supprimé (cartes rendues à la collection) mais la recréation a "
                              f"échoué : {exc}. Le brouillon est intact : relance mythic_create_deck.") from exc
        details = {"draft_id": draft_id, "decklist": draft["decklist"], "replaces": old_url, **result}
        self._log("create_deck", result["url"], self._write_status(result), details)
        self._log("update_deck", result["url"], self._write_status(result),
                  {**details, "method": "recreate", "added": preview["added"], "removed": preview["removed"],
                   "request": request, "summary": summary})
        with self.db.tx() as conn:
            drafts.link(conn, draft_id, result["url"])
            versions.move(conn, old_url, result["url"])
            versions.expect(conn, result["url"], major=up["major"], name=new_name, request=request, summary=summary)
        result["version"] = {"version": up["next"], "previous_version": up["now"], "renamed": new_name}
        self._set_setting(f"update_preview:{draft_id}", None)
        self._after_write(result)
        result.update(method="recreate", replaces=old_url, added=preview["added"], removed=preview["removed"],
                      cards_back_in_collection=deleted.get("cards_back_in_collection"))
        return result

    def _forget_deck(self, url: str, keep_drafts: bool = False) -> list[str]:
        """The deck is no longer in Mythic Tools: it leaves CardBrain, and so do its drafts (Mythic is the source of
        truth), unless it is being recreated for its draft. Returns the names of the drafts deleted."""
        url = url.rstrip("/")
        with self.db.tx() as conn:
            row = conn.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
            if row:
                store.delete_source(conn, row["id"])
            if keep_drafts:
                conn.execute("UPDATE drafts SET mythic_url = NULL, mythic_fp = NULL WHERE mythic_url = ?", (url,))
                return []
            versions.forget(conn, url)
            gone = [r["name"] for r in conn.execute("SELECT name FROM drafts WHERE mythic_url = ?", (url,))]
            conn.execute("DELETE FROM drafts WHERE mythic_url = ?", (url,))
        return gone

    # --- link a deck to the collection -----------------------------------------------------------

    async def link_collection(self, target: str) -> dict[str, Any]:
        url, source_id = self._deck_url(target)
        try:
            result = await self.writer.link_collection(url)
        except MythicError as exc:
            self._log("link_collection", url, "error", {"error": str(exc)})
            raise
        self._log("link_collection", url, "ok", result)
        self._resync([source_id] if source_id else [])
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
        self._last_discovery = found
        gone = self._gone_from_mythic(found)
        if not apply:
            result["gone_from_mythic"] = [x["name"] for x in gone]
        else:
            ids = [sid for sid in (self._register_source(x["url"]) for x in new) if sid]
            if ids:
                self.sync.start_background(ids, trigger="discovery")
            result["added"] = len(ids)
            result.update(self._remove_gone(gone))
            self._set_setting("discovery_auto", True)
            self._log("discover", None, "ok", {"added": [x["name"] for x in new], **self._removed_details(result)})
        return result

    def prune_after_sync(self) -> dict[str, Any]:
        """After a sync, with the latest discovery: a deck deleted in Mythic since the previous sync reads empty now
        and can leave CardBrain the same day."""
        found = getattr(self, "_last_discovery", None)
        if not found:
            return {}
        done = self._remove_gone(self._gone_from_mythic(found))
        if done.get("removed_from_cardbrain"):
            self._log("discover", None, "ok", self._removed_details(done))
        return done

    def _gone_from_mythic(self, found: dict[str, Any]) -> list[dict[str, Any]]:
        """Decks and boxes/binders of the user's own account that Mythic Tools no longer lists (deleted there) and
        that read empty. Only when Mythic's own listing of that kind was read and is not empty: a listing that
        failed or changed shape never removes anything; an archived deck (not listed, still full) stays."""
        code, listed = found.get("user_code"), {x["url"].rstrip("/") for x in found["decks"] + found["lists"]}
        apis = {r.get("api", "") for r in found.get("responses") or [] if r.get("items")}
        kinds = [kind for kind, items, api in (("deck", found["decks"], "decks"), ("list", found["lists"], "collection"))
                 if items and any(api in a for a in apis)]
        if not code or not kinds:
            return []
        with self.db.tx() as conn:
            rows = conn.execute(
                "SELECT s.id, s.url, s.kind, COALESCE(s.name, s.url) AS name FROM sources s "
                f"WHERE s.user_code = ? AND s.kind IN ({', '.join('?' * len(kinds))}) "
                "AND NOT EXISTS (SELECT 1 FROM entries e WHERE e.source_id = s.id)", (code, *kinds)).fetchall()
        return [dict(r) for r in rows if r["url"].rstrip("/") not in listed]

    def _remove_gone(self, gone: list[dict[str, Any]]) -> dict[str, Any]:
        removed, drafts_deleted = [], []
        for item in gone:
            if item["kind"] == "deck":
                drafts_deleted += self._forget_deck(item["url"])
            else:
                with self.db.tx() as conn:
                    store.delete_source(conn, item["id"])
            removed.append(item["name"])
        return {"removed_from_cardbrain": removed, "drafts_deleted": drafts_deleted} if removed else {}

    @staticmethod
    def _removed_details(result: dict[str, Any]) -> dict[str, Any]:
        return {k: result[k] for k in ("removed_from_cardbrain", "drafts_deleted") if result.get(k)}

    @property
    def discovery_auto(self) -> bool:
        return bool(self._setting("discovery_auto", False))

    # --- add cards to an existing deck ---------------------------------------------------------

    async def preview_add(self, target: str, decklist: str, take_from_decks: bool = False) -> dict[str, Any]:
        url, source_id = self._deck_url(target)
        deck = await self.analyzer.from_text(decklist)
        boards = self._boards(deck)
        boards["main"] = boards["commander"] + boards["main"]  # a 'Commander' header here just means cards
        return {
            "take_from_decks": take_from_decks,
            "from_other_decks": self._moves_plan(self._wanted(deck), source_id),
            "action": "add_cards", "deck_url": url, "source_id": source_id,
            "cards": {b: [f"{q} {n}" for q, n in boards[b]] for b in ("main", "sideboard", "maybeboard") if boards[b]},
            "count": sum(q for b in ("main", "sideboard", "maybeboard") for q, _ in boards[b]),
            "problems": ["cartes non reconnues : " + ", ".join(deck.unresolved)] if deck.unresolved else [],
            "ready": not deck.unresolved and bool(parse_decklist(decklist)),
            "version": self._version_preview(self._upcoming(url, self._source_name(source_id))),
            "note": "Les cartes sont ajoutées puis reliées à la collection (exemplaires libres de tes classeurs"
                    + (", puis ceux de tes autres decks : voir from_other_decks). " if take_from_decks else
                       " ; take_from_decks=true pour prendre aussi dans tes autres decks, voir from_other_decks). ")
                    + "Pour retirer des cartes d'un deck créé par CardBrain : modifie son brouillon puis mythic_update_deck.",
        }

    def _source_name(self, source_id: int | None) -> str | None:
        if not source_id:
            return None
        with self.db.tx() as conn:
            row = conn.execute("SELECT name FROM sources WHERE id = ?", (source_id,)).fetchone()
        return row["name"] if row else None

    async def add_cards(self, target: str, decklist: str, take_from_decks: bool = False, request: str | None = None,
                        summary: str | None = None) -> dict[str, Any]:
        preview = await self.preview_add(target, decklist, take_from_decks)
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
        self._log("add_cards", preview["deck_url"], "ok", {**result, "cards": preview["cards"], "request": request,
                                                            "summary": summary})
        result["version"] = await self._new_version(preview["deck_url"], self._source_name(preview["source_id"]),
                                                    request, summary)
        if result["version"].get("rename_error"):
            result["warning"] = result["version"]["rename_error"]
        moves = preview["from_other_decks"]["moves"]
        if take_from_decks and moves:
            await self._take_after_write(result, moves)
        self._after_write(result, preview["source_id"])
        return result

    # --- delete a deck ---------------------------------------------------------------------------------

    async def preview_delete(self, target: str) -> dict[str, Any]:
        ident = await self._deck_identity(target)
        url, created = ident["url"], self._created_by_cardbrain(ident["url"])
        cards = games = None
        with self.db.tx() as conn:
            if ident["source_id"]:
                cards = conn.execute("SELECT SUM(quantity) FROM entries WHERE source_id = ? AND board != 'maybeboard'",
                                     (ident["source_id"],)).fetchone()[0]
                row = conn.execute("SELECT stats FROM decks WHERE source_id = ?", (ident["source_id"],)).fetchone()
                stats = json.loads(row["stats"]) if row and row["stats"] else {}
                games = stats.get("games") if isinstance(stats, dict) else None
            linked_drafts = [dict(r) for r in conn.execute("SELECT id, name FROM drafts WHERE mythic_url = ?", (url,))]
        return {
            "action": "delete_deck", "deck_url": url, "name": ident["name"], "created_by_cardbrain": created,
            "cards": cards, "games_recorded": games, "drafts_deleted_too": linked_drafts or None,
            "effect": "Suppression définitive dans Mythic Tools. Les cartes reliées à la collection retournent dans "
                      "leurs boîtes/classeurs d'origine ; les parties enregistrées sur ce deck dans Mythic sont "
                      "perdues. Le deck disparaît aussi de CardBrain, avec son brouillon (Mythic fait foi).",
            "confirm_with": {"confirm": True} if created else {"confirm": True, "deck_name": ident["name"]},
        }

    async def delete_deck(self, target: str, deck_name: str | None = None) -> dict[str, Any]:
        preview = await self.preview_delete(target)
        url, name = preview["deck_url"], preview["name"]
        self._check_name(url, name, deck_name, "le supprimer")
        try:
            result = await self.writer.delete_deck(url, expected_name=name)
        except MythicError as exc:
            self._log("delete_deck", url, "error", {"error": str(exc), "name": name})
            raise
        drafts_deleted = self._forget_deck(url)
        self._log("delete_deck", url, "ok", {**result, "name": name, "drafts_deleted": drafts_deleted,
                                             "created_by_cardbrain": preview["created_by_cardbrain"]})
        if result.get("cards_back_in_collection"):  # freed copies change the other decks' markers
            self._resync([])
        return {**result, "name": name, "drafts_deleted": drafts_deleted}
