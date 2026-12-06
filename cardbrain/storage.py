"""Physical storage ("Rangement"): the user's containers (boxes, binders, drawers), their rows, and where each
card sits or goes. Described once by the user; the place of a card is computed from Mythic's lists, never entered
card by card, so it stays right when cards come and go.

- A storage type = forme (boîte, classeur, vrac, deck box) + ordre (how the cards are ordered) + scan. The scan is
  the user's choice: the one that fits the forme and ordre is only suggested (`suggested_scan`).
- A container holds (part of) one Mythic list (box/binder). A list may fill several containers.
- A row (rangée) takes one category of cards: a colour, multicolour, colourless, lands, or everything; optionally
  from a letter on, to split a big colour over two rows (Rouge A → L, Rouge M → Z).
- A card's place: container › row › between its two neighbours (ordered by name), or page and slot in a sorted
  binder. Where the order is free, the container (and its row) only.
"""

from __future__ import annotations

import bisect
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .db import utcnow

FORMES = {"boite": "Boîte", "classeur": "Classeur", "vrac": "Vrac", "deck": "Deck box"}
ORDRES = {"couleur_nom": "Couleur puis nom", "nom": "Nom", "edition_numero": "Édition puis numéro",
          "cases_fixes": "Cases fixes", "aucun": "Aucun ordre", "deck": "Celui du deck"}
ORDRES_PAR_FORME = {"boite": ["couleur_nom", "nom", "edition_numero", "aucun"],
                    "classeur": ["cases_fixes", "edition_numero", "couleur_nom", "nom"],
                    "vrac": ["aucun"], "deck": ["deck"]}
SCANS = {"piles": "Tri en piles", "page": "Photo de page", "rafale": "Inventaire en rafale",
         "verif": "Vérification", "aucun": "Sans scan"}
SCANS_PAR_FORME = {"boite": ["piles", "rafale", "verif", "aucun"],
                   "classeur": ["piles", "page", "rafale", "verif", "aucun"],
                   "vrac": ["piles", "rafale", "verif", "aucun"], "deck": ["rafale", "verif", "aucun"]}
CATEGORIES = {"W": "Blanc", "U": "Bleu", "B": "Noir", "R": "Rouge", "G": "Vert", "M": "Multicolore",
              "C": "Incolore", "L": "Terrains", "*": "Tout"}
SORTED_ORDRES = {"couleur_nom", "nom", "edition_numero"}
SLOTS_PER_PAGE = 9

MAX_ROWS = 40
MAX_NAME = 60


class StorageError(ValueError):
    """A request the storage model refuses (message in French, shown to the user)."""


def suggested_scan(forme: str, ordre: str) -> str:
    """The scan that fits a storage type; the user may pick another one."""
    if forme == "deck":
        return "verif"
    if forme == "classeur":
        return "page" if ordre == "cases_fixes" else "piles"
    if forme == "vrac" or ordre == "aucun":
        return "rafale"
    return "piles"


def options() -> dict[str, Any]:
    """Everything the app needs to describe a type: formes, their orders and scans, the suggested scan."""
    return {
        "formes": [{"key": k, "label": v, "ordres": ORDRES_PAR_FORME[k], "scans": SCANS_PAR_FORME[k]}
                   for k, v in FORMES.items()],
        "ordres": ORDRES, "scans": SCANS, "categories": CATEGORIES,
        "suggested": {f"{f}:{o}": suggested_scan(f, o) for f, ordres in ORDRES_PAR_FORME.items() for o in ordres},
    }


# --- cards --------------------------------------------------------------------------------------------------


def fold(text: str | None) -> str:
    """Accents and case removed: « Éclair » and « eclair » sort and match alike."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _number_key(number: str | None) -> tuple[int, str]:
    match = re.match(r"(\d+)(.*)", number or "")
    return (int(match.group(1)), match.group(2)) if match else (10**9, number or "")


def category(colors: str | None, type_line: str | None, card_faces: str | None = None) -> str:
    """The row a card belongs to: its colour (W U B R G), M for several colours, C for colourless, L for lands."""
    if "Land" in (type_line or "").split(" // ")[0]:
        return "L"
    cols = (colors or "").replace("C", "")
    if not cols and card_faces:
        try:
            faces = json.loads(card_faces) if isinstance(card_faces, str) else card_faces
            front = faces[0] if faces else {}
            cols = "".join(c for c in "WUBRG" if c in (front.get("colors") or []))
        except (ValueError, TypeError, AttributeError, IndexError, KeyError):
            cols = ""
    if not cols:
        return "C"
    return "M" if len(cols) > 1 else cols


def _letter(name: str) -> str:
    for ch in fold(name):
        if ch.isalnum():
            return ch.upper()
    return "A"


def printed_name(name: str, printed: str | None, lang: str | None) -> str:
    """The name written on the physical copy (French copies carry their French name)."""
    return printed if printed and lang and lang != "en" else name


@dataclass
class Copy:
    """Copies of one printing at one place (a binder entry)."""
    entry_id: int | None
    source_id: int
    scryfall_id: str
    oracle_id: str | None
    name: str
    printed: str
    name_fr: str | None
    qty: int
    colors: str
    type_line: str
    card_faces: str | None
    set_code: str | None
    collector_number: str | None
    finish: str | None
    image_url: str | None

    @property
    def printing(self) -> str | None:
        if not self.set_code:
            return None
        label = f"{self.set_code.upper()} {self.collector_number or ''}".strip()
        return label + (" foil" if self.finish in ("foil", "etched") else "")

    def sort_key(self, ordre: str) -> tuple:
        if ordre == "edition_numero":
            return ((self.set_code or "").lower(), _number_key(self.collector_number), fold(self.name))
        return (fold(self.name), (self.set_code or "").lower(), _number_key(self.collector_number))

    def brief(self) -> dict[str, Any]:
        return {"name": self.name, "printed": self.printed if self.printed != self.name else None}


_COPY_COLUMNS = """e.id AS entry_id, e.source_id, e.scryfall_id, e.finish, e.lang, c.oracle_id, c.name, c.printed_name,
       c.colors, c.type_line, c.card_faces, c.set_code, c.collector_number,
       COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END) AS name_fr,
       COALESCE(o.image_fr, c.image_url, o.image_url) AS image_url"""
_COPY_JOINS = """FROM entries e JOIN sources s ON s.id = e.source_id JOIN cards c ON c.scryfall_id = e.scryfall_id
       LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id"""


def _copy(r: sqlite3.Row, qty: int | None = None) -> Copy:
    return Copy(entry_id=r["entry_id"], source_id=r["source_id"], scryfall_id=r["scryfall_id"],
                oracle_id=r["oracle_id"], name=r["name"],
                printed=printed_name(r["name"], r["printed_name"], r["lang"]),
                name_fr=r["name_fr"] if r["name_fr"] != r["name"] else None,
                qty=qty if qty is not None else r["qty"], colors=r["colors"] or "", type_line=r["type_line"] or "",
                card_faces=r["card_faces"], set_code=r["set_code"], collector_number=r["collector_number"],
                finish=r["finish"], image_url=r["image_url"])


# --- layout -------------------------------------------------------------------------------------------------


@dataclass
class Row:
    id: int | None  # None: the whole container (no row described)
    container: Container
    position: int
    category: str
    from_letter: str | None
    label: str | None
    items: list[Copy] = field(default_factory=list)
    keys: list[tuple] = field(default_factory=list)

    @property
    def title(self) -> str:
        if self.label:
            return self.label
        if self.id is None:
            return self.container.name
        base = CATEGORIES.get(self.category, self.category)
        return f"{base} · {self.from_letter} →" if self.from_letter else base

    @property
    def count(self) -> int:
        return sum(c.qty for c in self.items)


@dataclass
class Container:
    id: int
    name: str
    place: str | None
    capacity: int | None
    position: int
    source_id: int | None
    source_name: str | None
    type: dict[str, Any]
    rows: list[Row] = field(default_factory=list)

    @property
    def ordre(self) -> str:
        return self.type["ordre"]

    @property
    def count(self) -> int:
        return sum(r.count for r in self.rows)


def _pick_row(rows: list[Row], cat: str, letter: str) -> Row | None:
    """The row of this category (else a row taking everything) whose start letter is the last one before the
    card's; on a tie, the first one on the shelf."""
    candidates = [r for r in rows if r.category == cat] or [r for r in rows if r.category == "*"]
    if not candidates:
        return None
    best = None
    for r in candidates:  # shelf order
        start = r.from_letter or ""
        if start <= letter and (best is None or start > (best.from_letter or "")):
            best = r
    return best or candidates[0]


class Layout:
    """Every container with the copies it holds, sorted, ready to answer « where is it / where does it go »."""

    def __init__(self, conn: sqlite3.Connection):
        types = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM storage_types")}
        self.containers: list[Container] = []
        self.by_source: dict[int, list[Row]] = {}
        by_id: dict[int, Container] = {}
        for r in conn.execute(
                "SELECT k.*, s.name AS source_name FROM containers k LEFT JOIN sources s ON s.id = k.source_id "
                "ORDER BY k.position, k.id"):
            cont = Container(id=r["id"], name=r["name"], place=r["place"], capacity=r["capacity"],
                             position=r["position"], source_id=r["source_id"], source_name=r["source_name"],
                             type=types.get(r["type_id"]) or {"id": r["type_id"], "name": "?", "forme": "boite",
                                                               "ordre": "aucun", "scan": "aucun"})
            self.containers.append(cont)
            by_id[cont.id] = cont
        for r in conn.execute("SELECT * FROM container_rows ORDER BY container_id, position, id"):
            cont = by_id.get(r["container_id"])
            if cont:
                cont.rows.append(Row(id=r["id"], container=cont, position=r["position"], category=r["category"],
                                     from_letter=r["from_letter"], label=r["label"]))
        for cont in self.containers:
            if not cont.rows:
                cont.rows.append(Row(id=None, container=cont, position=0, category="*", from_letter=None, label=None))
            if cont.source_id is not None:
                self.by_source.setdefault(cont.source_id, []).extend(cont.rows)

        # Copies of every box/binder (Mythic's own count: copies no deck has taken), placed row by row.
        self.unplaced: dict[int, list[Copy]] = {}
        self.list_copies: dict[int, int] = {}
        for r in conn.execute(f"SELECT {_COPY_COLUMNS}, e.copies_here AS qty {_COPY_JOINS} "
                              "WHERE s.kind = 'list' AND e.copies_here > 0"):
            copy = _copy(r)
            self.list_copies[copy.source_id] = self.list_copies.get(copy.source_id, 0) + copy.qty
            rows = self.by_source.get(copy.source_id)
            if rows is None:
                continue
            row = _pick_row(rows, category(copy.colors, copy.type_line, copy.card_faces), _letter(copy.name))
            if row is None:
                self.unplaced.setdefault(copy.source_id, []).append(copy)
            else:
                row.items.append(copy)
        for cont in self.containers:
            for row in cont.rows:
                row.items.sort(key=lambda c: c.sort_key(cont.ordre))
                row.keys = [c.sort_key(cont.ordre) for c in row.items]

    def row_offset(self, row: Row) -> int:
        """Copies held by the rows before this one in its container (for page and slot in a binder)."""
        offset = 0
        for r in row.container.rows:
            if r is row:
                break
            offset += r.count
        return offset

    def locate(self, card: Copy) -> dict[str, Any] | None:
        """Where a card of a list sits or goes: None when no container holds that list."""
        rows = self.by_source.get(card.source_id)
        if not rows:
            return None
        cat = category(card.colors, card.type_line, card.card_faces)
        row = _pick_row(rows, cat, _letter(card.name))
        if row is None:
            first = rows[0].container
            return {"container_id": first.id, "container": first.name, "place": first.place, "row_id": None,
                    "row": None, "category": cat, "precision": "aucune",
                    "message": f"Aucune rangée pour « {CATEGORIES.get(cat, cat)} » dans "
                               f"{', '.join(sorted({r.container.name for r in rows}))}"}
        cont = row.container
        out: dict[str, Any] = {"container_id": cont.id, "container": cont.name, "place": cont.place,
                               "row_id": row.id, "row": row.title if row.id is not None else None,
                               "category": row.category}
        if cont.ordre not in SORTED_ORDRES:
            several = len(cont.rows) > 1 or row.category != "*"
            out["precision"] = "rangee" if row.id is not None and several else "contenant"
            return out
        # Neighbours among the other cards: the same card (or the same printing, in set order) stays out.
        same = ((lambda c: c.scryfall_id == card.scryfall_id) if cont.ordre == "edition_numero"
                else (lambda c: fold(c.name) == fold(card.name)))
        key = card.sort_key(cont.ordre)
        i = bisect.bisect_left(row.keys, key)
        before = next((c for c in reversed(row.items[:i]) if not same(c)), None)
        after = next((c for c in row.items[i:] if not same(c)), None)
        copies_before = sum(c.qty for c in row.items[:i] if not same(c))
        others = sum(c.qty for c in row.items if not same(c))
        out.update({"after": before.brief() if before else None, "before": after.brief() if after else None,
                    "position": round(copies_before / others, 3) if others else 0.0})
        if cont.type["forme"] == "classeur":
            index = self.row_offset(row) + copies_before
            out.update({"precision": "case", "page": index // SLOTS_PER_PAGE + 1, "slot": index % SLOTS_PER_PAGE + 1})
        else:
            out["precision"] = "voisines"
        return out


# --- plan ---------------------------------------------------------------------------------------------------


def _type_out(t: dict[str, Any], used: int | None = None) -> dict[str, Any]:
    out = {"id": t["id"], "name": t["name"], "forme": t["forme"], "ordre": t["ordre"], "scan": t["scan"],
           "suggested_scan": suggested_scan(t["forme"], t["ordre"]), "builtin": bool(t.get("builtin"))}
    if used is not None:
        out["used"] = used
    return out


def _container_out(cont: Container, unplaced: int = 0) -> dict[str, Any]:
    return {
        "id": cont.id, "name": cont.name, "place": cont.place, "capacity": cont.capacity, "position": cont.position,
        "type": _type_out(cont.type), "count": cont.count, "unplaced": unplaced,
        "source": {"id": cont.source_id, "name": cont.source_name} if cont.source_id is not None else None,
        "rows": [{"id": r.id, "label": r.label, "title": r.title, "category": r.category,
                  "from_letter": r.from_letter, "count": r.count} for r in cont.rows if r.id is not None],
    }


def plan(conn: sqlite3.Connection) -> dict[str, Any]:
    """The whole storage at a glance: containers with their rows and counts, the lists not described yet,
    the decks (each in its deck box) with what is left to do on them."""
    from .collection import deck_todo

    lay = Layout(conn)
    first_container = {}
    for cont in lay.containers:
        if cont.source_id is not None:
            first_container.setdefault(cont.source_id, cont.id)
    containers = []
    for cont in lay.containers:
        unplaced = (sum(c.qty for c in lay.unplaced.get(cont.source_id, []))
                    if first_container.get(cont.source_id) == cont.id else 0)
        containers.append(_container_out(cont, unplaced))
    lists = []
    for r in conn.execute("SELECT id, name FROM sources WHERE kind = 'list' ORDER BY name"):
        copies = lay.list_copies.get(r["id"], 0)
        unplaced = sum(c.qty for c in lay.unplaced.get(r["id"], []))
        lists.append({"id": r["id"], "name": r["name"] or f"Liste {r['id']}", "copies": copies,
                      "described": r["id"] in lay.by_source, "unplaced": unplaced})
    todo = deck_todo(conn)
    decks = []
    for r in conn.execute(
            """SELECT s.id, s.name, d.colors,
                      (SELECT SUM(quantity) FROM entries WHERE source_id = s.id AND board != 'maybeboard') AS cards,
                      (SELECT COALESCE(o.image_fr, o.image_url) FROM oracle_cards o
                        WHERE o.oracle_id = d.commander_oracle_id) AS image_url
               FROM sources s LEFT JOIN decks d ON d.source_id = s.id WHERE s.kind = 'deck' ORDER BY s.name"""):
        decks.append({"id": r["id"], "name": r["name"] or f"Deck {r['id']}", "colors": r["colors"],
                      "cards": r["cards"] or 0, "image_url": r["image_url"], "todo": todo.get(r["id"])})
    return {"containers": containers, "lists": lists, "decks": decks,
            "described": bool(lay.containers)}


# --- types and containers -----------------------------------------------------------------------------------


def list_types(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    used = {r["type_id"]: r["n"] for r in conn.execute("SELECT type_id, COUNT(*) AS n FROM containers GROUP BY type_id")}
    return [_type_out(dict(r), used.get(r["id"], 0))
            for r in conn.execute("SELECT * FROM storage_types ORDER BY builtin DESC, id")]


def _text(value: Any, what: str, required: bool = True, limit: int = MAX_NAME) -> str | None:
    text = str(value).strip() if value is not None else ""
    if not text:
        if required:
            raise StorageError(f"{what} manquant.")
        return None
    if len(text) > limit:
        raise StorageError(f"{what} trop long ({limit} caractères au plus).")
    return text


def save_type(conn: sqlite3.Connection, data: dict[str, Any], type_id: int | None = None) -> dict[str, Any]:
    forme = data.get("forme")
    if forme not in FORMES:
        raise StorageError("Forme inconnue.")
    ordre = data.get("ordre") or ORDRES_PAR_FORME[forme][0]
    if ordre not in ORDRES_PAR_FORME[forme]:
        raise StorageError(f"Ordre impossible pour « {FORMES[forme]} ».")
    scan = data.get("scan") or suggested_scan(forme, ordre)
    if scan not in SCANS_PAR_FORME[forme]:
        raise StorageError(f"Scan impossible pour « {FORMES[forme]} ».")
    name = _text(data.get("name"), "Nom")
    if type_id is None:
        cur = conn.execute("INSERT INTO storage_types (name, forme, ordre, scan, builtin, created_at) "
                           "VALUES (?, ?, ?, ?, 0, ?)", (name, forme, ordre, scan, utcnow()))
        type_id = cur.lastrowid
    else:
        old = conn.execute("SELECT forme FROM storage_types WHERE id = ?", (type_id,)).fetchone()
        if not old:
            raise LookupError("type")
        if (forme == "deck") != (old["forme"] == "deck"):
            if conn.execute("SELECT 1 FROM containers WHERE type_id = ?", (type_id,)).fetchone():
                raise StorageError("Des contenants utilisent ce type : sa forme ne peut pas devenir « Deck box ».")
        conn.execute("UPDATE storage_types SET name = ?, forme = ?, ordre = ?, scan = ? WHERE id = ?",
                     (name, forme, ordre, scan, type_id))
    row = conn.execute("SELECT * FROM storage_types WHERE id = ?", (type_id,)).fetchone()
    return _type_out(dict(row))


def delete_type(conn: sqlite3.Connection, type_id: int) -> None:
    row = conn.execute("SELECT builtin FROM storage_types WHERE id = ?", (type_id,)).fetchone()
    if not row:
        raise LookupError("type")
    if row["builtin"]:
        raise StorageError("Les types proposés au départ se modifient mais ne se suppriment pas.")
    if conn.execute("SELECT 1 FROM containers WHERE type_id = ?", (type_id,)).fetchone():
        raise StorageError("Des contenants utilisent ce type.")
    conn.execute("DELETE FROM storage_types WHERE id = ?", (type_id,))


def _rows_in(value: Any) -> list[tuple[str, str | None, str | None]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ROWS:
        raise StorageError(f"Rangées invalides ({MAX_ROWS} au plus).")
    rows = []
    for item in value:
        if not isinstance(item, dict) or item.get("category") not in CATEGORIES:
            raise StorageError("Chaque rangée prend une couleur, Multicolore, Incolore, Terrains ou Tout.")
        letter = _text(item.get("from_letter"), "Lettre", required=False, limit=1)
        if letter is not None:
            letter = fold(letter).upper()
            if not letter.isalnum():
                raise StorageError("La lettre de départ d'une rangée est une lettre ou un chiffre.")
        rows.append((item["category"], letter, _text(item.get("label"), "Nom de rangée", required=False, limit=40)))
    seen = set()
    for cat, letter, _ in rows:
        if (cat, letter) in seen:
            raise StorageError("Deux rangées prennent les mêmes cartes : ajoute une lettre de départ à l'une d'elles.")
        seen.add((cat, letter))
    return rows


def save_container(conn: sqlite3.Connection, data: dict[str, Any], container_id: int | None = None) -> int:
    name = _text(data.get("name"), "Nom")
    place = _text(data.get("place"), "Lieu", required=False)
    t = conn.execute("SELECT forme FROM storage_types WHERE id = ?", (data.get("type_id"),)).fetchone()
    if not t:
        raise StorageError("Choisis un type de rangement.")
    if t["forme"] == "deck":
        raise StorageError("Les decks ont déjà leur deck box : choisis une boîte, un classeur ou du vrac.")
    source_id = data.get("source_id")
    if source_id is not None:
        src = conn.execute("SELECT kind FROM sources WHERE id = ?", (source_id,)).fetchone()
        if not src or src["kind"] != "list":
            raise StorageError("Choisis une liste Mythic (boîte ou classeur), pas un deck.")
    capacity = data.get("capacity")
    if capacity in ("", None):
        capacity = None
    else:
        try:
            capacity = int(capacity)
        except (TypeError, ValueError):
            raise StorageError("Capacité : un nombre de cartes.") from None
        if not 1 <= capacity <= 100_000:
            raise StorageError("Capacité : entre 1 et 100 000 cartes.")
    rows = _rows_in(data.get("rows"))
    now = utcnow()
    if container_id is None:
        position = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM containers").fetchone()[0]
        cur = conn.execute(
            "INSERT INTO containers (name, type_id, source_id, place, capacity, position, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (name, data["type_id"], source_id, place, capacity, position, now, now))
        container_id = cur.lastrowid
    else:
        cur = conn.execute("UPDATE containers SET name = ?, type_id = ?, source_id = ?, place = ?, capacity = ?, "
                           "updated_at = ? WHERE id = ?",
                           (name, data["type_id"], source_id, place, capacity, now, container_id))
        if cur.rowcount != 1:
            raise LookupError("container")
        conn.execute("DELETE FROM container_rows WHERE container_id = ?", (container_id,))
    conn.executemany(
        "INSERT INTO container_rows (container_id, position, category, from_letter, label) VALUES (?, ?, ?, ?, ?)",
        [(container_id, i, cat, letter, label) for i, (cat, letter, label) in enumerate(rows)])
    return container_id


def delete_container(conn: sqlite3.Connection, container_id: int) -> None:
    if conn.execute("DELETE FROM containers WHERE id = ?", (container_id,)).rowcount != 1:
        raise LookupError("container")


def move_container(conn: sqlite3.Connection, container_id: int, position: int) -> None:
    ids = [r["id"] for r in conn.execute("SELECT id FROM containers ORDER BY position, id")]
    if container_id not in ids:
        raise LookupError("container")
    ids.remove(container_id)
    ids.insert(max(0, min(position, len(ids))), container_id)
    conn.executemany("UPDATE containers SET position = ? WHERE id = ?", [(i, cid) for i, cid in enumerate(ids)])


def container_detail(conn: sqlite3.Connection, container_id: int) -> dict[str, Any] | None:
    lay = Layout(conn)
    cont = next((c for c in lay.containers if c.id == container_id), None)
    if not cont:
        return None
    out = _container_out(cont, sum(c.qty for c in lay.unplaced.get(cont.source_id, [])))
    out["preview"] = [{"row_id": r.id, "title": r.title, "count": r.count,
                       "first": r.items[0].brief() if r.items else None,
                       "last": r.items[-1].brief() if r.items else None} for r in cont.rows]
    return out


# --- routes: build a deck, put a deck away ------------------------------------------------------------------

_DECK_COLUMNS = """e.id AS entry_id, e.source_id, e.scryfall_id, e.finish, e.lang, e.board, e.quantity,
       COALESCE(e.linked_qty, 0) AS linked_qty, e.linked_from, e.collection_status, e.collection_matches,
       c.oracle_id, c.name, c.printed_name, c.colors, c.type_line, c.card_faces, c.set_code, c.collector_number,
       c.price_eur, COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END) AS name_fr,
       COALESCE(o.image_fr, c.image_url, o.image_url) AS image_url"""


def _deck(conn: sqlite3.Connection, deck_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sources WHERE id = ? AND kind = 'deck'", (deck_id,)).fetchone()


def _list_ids(conn: sqlite3.Connection) -> dict[str, int]:
    return {fold(r["name"]): r["id"] for r in conn.execute("SELECT id, name FROM sources WHERE kind = 'list' "
                                                            "AND name IS NOT NULL ORDER BY id DESC")}


def _binder_copy(conn: sqlite3.Connection, source_id: int, deck_card: sqlite3.Row) -> Copy | None:
    """The copy of this card in a box/binder: same printing first, else any free copy, else any listed copy."""
    rows = conn.execute(
        f"SELECT {_COPY_COLUMNS}, e.copies_here AS qty {_COPY_JOINS} "
        "WHERE e.source_id = ? AND (c.oracle_id = ? OR c.name = ?) "
        "ORDER BY (e.scryfall_id = ?) DESC, (e.copies_here > 0) DESC, e.id",
        (source_id, deck_card["oracle_id"], deck_card["name"], deck_card["scryfall_id"])).fetchall()
    return _copy(rows[0]) if rows else None


def _as_copy(r: sqlite3.Row, source_id: int, qty: int) -> Copy:
    """A deck card seen as a copy of a list (to compute where it goes back)."""
    return Copy(entry_id=None, source_id=source_id, scryfall_id=r["scryfall_id"], oracle_id=r["oracle_id"],
                name=r["name"], printed=printed_name(r["name"], r["printed_name"], r["lang"]),
                name_fr=r["name_fr"] if r["name_fr"] != r["name"] else None, qty=qty, colors=r["colors"] or "",
                type_line=r["type_line"] or "", card_faces=r["card_faces"], set_code=r["set_code"],
                collector_number=r["collector_number"], finish=r["finish"], image_url=r["image_url"])


class _Stops:
    """Cards grouped by where to go: one stop per row of a container, in shelf order, then lists not described."""

    def __init__(self, lay: Layout):
        self.lay = lay
        self.stops: dict[tuple, dict[str, Any]] = {}

    def add(self, copy: Copy, qty: int, list_name: str | None, **extra: Any) -> None:
        """`copy.source_id` is the list it belongs to (-1 when that list is not synced), `list_name` its name."""
        loc = self.lay.locate(copy)
        item = {"name": copy.name, "printed": copy.printed if copy.printed != copy.name else None,
                "name_fr": copy.name_fr, "qty": qty, "printing": copy.printing, "image_url": copy.image_url,
                "category": category(copy.colors, copy.type_line, copy.card_faces),
                **{k: v for k, v in extra.items() if v is not None}}
        if loc and loc["precision"] != "aucune":
            cont = next(c for c in self.lay.containers if c.id == loc["container_id"])
            row_index = next((i for i, r in enumerate(cont.rows) if r.id == loc["row_id"]), 0)
            key = (0, cont.position, cont.id, row_index)
            stop = self.stops.setdefault(key, {
                "kind": "row", "container_id": cont.id, "container": cont.name, "place": cont.place,
                "row_id": loc["row_id"], "row": loc.get("row"), "category": loc.get("category"),
                "forme": cont.type["forme"], "precision": loc["precision"], "items": []})
            item.update({k: loc[k] for k in ("after", "before", "position", "page", "slot") if k in loc})
        elif loc:  # the list is described but has no row for this card
            key = (1, loc["container_id"])
            stop = self.stops.setdefault(key, {"kind": "no_row", "container_id": loc["container_id"],
                                               "container": loc["container"], "message": loc["message"],
                                               "items": []})
        elif list_name is not None:
            key = (2, fold(list_name))
            stop = self.stops.setdefault(key, {"kind": "list", "list": list_name, "items": []})
        else:
            key = (3,)
            stop = self.stops.setdefault(key, {"kind": "unknown", "items": []})
        stop["items"].append(item)

    def result(self) -> list[dict[str, Any]]:
        out = []
        for key in sorted(self.stops):
            stop = self.stops[key]
            stop["items"].sort(key=lambda i: (i.get("page") or 0, i.get("slot") or 0, i.get("position") or 0,
                                              fold(i["name"])))
            stop["count"] = sum(i["qty"] for i in stop["items"])
            out.append(stop)
        return out


def build_route(conn: sqlite3.Connection, deck_id: int) -> dict[str, Any] | None:
    """« Monter » a deck: the cards to take out of the boxes and binders (Mythic shows a free copy there, same or
    other printing), grouped by container and row in shelf order, each with its neighbours. Cards only in other
    decks or not owned are listed apart."""
    deck = _deck(conn, deck_id)
    if not deck:
        return None
    lay = Layout(conn)
    lists = _list_ids(conn)
    stops = _Stops(lay)
    elsewhere, to_buy, unknown = [], [], 0
    for r in conn.execute(f"SELECT {_DECK_COLUMNS} {_COPY_JOINS} WHERE e.source_id = ? AND e.board != 'maybeboard' "
                          "ORDER BY c.name", (deck_id,)):
        status = r["collection_status"]
        missing = r["quantity"] - min(r["quantity"], r["linked_qty"])
        if status is None:
            unknown += r["quantity"]
            continue
        if status in ("owned", "proxy") or missing <= 0:
            continue
        matches = json.loads(r["collection_matches"]) if r["collection_matches"] else {}
        name_fr = r["name_fr"] if r["name_fr"] != r["name"] else None
        if status in ("exact_match", "alt_version"):
            for kind in ("exact", "alt"):
                for m in matches.get(kind) or []:
                    if missing <= 0:
                        break
                    take = min(missing, m.get("copies") or 0)
                    if take <= 0:
                        continue
                    source_id = lists.get(fold(m.get("list")))
                    copy = _binder_copy(conn, source_id, r) if source_id else None
                    copy = copy or _as_copy(r, source_id or -1, take)
                    printings = ", ".join(m.get("printings") or []) if kind == "alt" else ""
                    stops.add(copy, take, m.get("list"), other_printing=kind == "alt" or None, list=m.get("list"),
                              printing=printings or None)
                    missing -= take
            if missing > 0:  # Mythic marked it free but named no list we know
                stops.add(_as_copy(r, -1, missing), missing, None)
        elif status == "in_deck_only":
            elsewhere.append({"name": r["name"], "name_fr": name_fr, "qty": missing, "image_url": r["image_url"],
                              "decks": [d.get("deck") for d in matches.get("decks") or [] if d.get("deck")]})
        else:
            to_buy.append({"name": r["name"], "name_fr": name_fr, "qty": missing, "image_url": r["image_url"],
                           "price_eur": r["price_eur"]})
    result = stops.result()
    return {"deck": {"id": deck["id"], "name": deck["name"]}, "stops": result,
            "take": sum(s["count"] for s in result), "elsewhere": elsewhere, "to_buy": to_buy,
            "unknown": unknown or None,
            "message": "Marqueurs de collection inconnus : synchronise ce deck avec la session Mythic."
                       if unknown and not result else None}


def put_away(conn: sqlite3.Connection, deck_id: int) -> dict[str, Any] | None:
    """« Démonter » a deck: where each card taken from the collection goes back (the box/binder Mythic says it
    came from), grouped by container and row in shelf order, each with the neighbours to slip it between."""
    deck = _deck(conn, deck_id)
    if not deck:
        return None
    lay = Layout(conn)
    lists = _list_ids(conn)
    stops = _Stops(lay)
    proxies = 0
    for r in conn.execute(f"SELECT {_DECK_COLUMNS} {_COPY_JOINS} WHERE e.source_id = ? AND e.board != 'maybeboard' "
                          "AND e.collection_status IN ('owned', 'proxy') ORDER BY c.name", (deck_id,)):
        if r["collection_status"] == "proxy":
            proxies += r["quantity"]
            continue
        qty = min(r["quantity"], r["linked_qty"]) or r["quantity"]
        source_id = lists.get(fold(r["linked_from"])) if r["linked_from"] else None
        stops.add(_as_copy(r, source_id or -1, qty), qty, r["linked_from"], list=r["linked_from"])
    result = stops.result()
    return {"deck": {"id": deck["id"], "name": deck["name"]}, "stops": result,
            "count": sum(s["count"] for s in result), "proxies": proxies or None}


# --- find a card --------------------------------------------------------------------------------------------


def where_is(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Owned cards whose English or French name contains `query`, each with every place it is in."""
    q = fold(query).strip()
    if len(q) < 2:
        return []
    names: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
            """SELECT DISTINCT c.oracle_id, c.name,
                      COALESCE(o.name_fr, CASE WHEN c.lang = 'fr' THEN c.printed_name END) AS name_fr
               FROM entries e JOIN cards c ON c.scryfall_id = e.scryfall_id
               LEFT JOIN oracle_cards o ON o.oracle_id = c.oracle_id WHERE e.copies_here > 0"""):
        key = r["oracle_id"] or r["name"]
        en, fr = fold(r["name"]), fold(r["name_fr"])
        if q in en or q in fr:
            rank = 0 if en.startswith(q) or fr.startswith(q) else 1
            names.setdefault(key, {"oracle_id": r["oracle_id"], "name": r["name"], "rank": rank})
    found = sorted(names.values(), key=lambda x: (x["rank"], fold(x["name"])))[:limit]
    if not found:
        return []
    lay = Layout(conn)
    out = []
    for f in found:
        places, total, card = [], 0, None
        for r in conn.execute(
                f"""SELECT {_COPY_COLUMNS}, e.copies_here AS qty, e.board, s.kind, s.name AS source_name {_COPY_JOINS}
                    WHERE e.copies_here > 0 AND (c.oracle_id = ? OR (? IS NULL AND c.name = ?))
                    ORDER BY s.kind DESC, s.name""", (f["oracle_id"], f["oracle_id"], f["name"])):
            copy = _copy(r)
            card = card or copy
            total += copy.qty
            place: dict[str, Any] = {"qty": copy.qty, "printing": copy.printing,
                                     "printed": copy.printed if copy.printed != copy.name else None}
            if r["kind"] == "deck":
                place.update({"kind": "deck", "deck_id": r["source_id"], "deck": r["source_name"],
                              "board": r["board"] if r["board"] != "main" else None})
            else:
                loc = lay.locate(copy)
                place.update({"kind": "container", **loc} if loc else
                             {"kind": "list", "list_id": r["source_id"], "list": r["source_name"]})
            places.append(place)
        if card:
            out.append({"oracle_id": f["oracle_id"], "name": card.name, "name_fr": card.name_fr,
                        "image_url": card.image_url, "category": category(card.colors, card.type_line,
                                                                          card.card_faces),
                        "total": total, "places": places})
    return out
