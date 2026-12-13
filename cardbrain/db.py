"""SQLite storage. One short-lived connection per unit of work; WAL mode for concurrent readers."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

SCHEMA_VERSION = 11

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id              INTEGER PRIMARY KEY,
    url             TEXT NOT NULL UNIQUE,
    kind            TEXT NOT NULL CHECK (kind IN ('deck', 'list')),
    user_code       TEXT NOT NULL,
    item_code       TEXT NOT NULL,
    remote_user_id  INTEGER,
    remote_id       INTEGER,
    name            TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    last_error      TEXT,
    last_synced_at  TEXT,
    card_count      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cards (
    scryfall_id        TEXT PRIMARY KEY,
    oracle_id          TEXT,
    name               TEXT NOT NULL,
    printed_name       TEXT,
    lang               TEXT,
    mana_cost          TEXT,
    cmc                REAL,
    type_line          TEXT,
    printed_type_line  TEXT,
    oracle_text        TEXT,
    printed_text       TEXT,
    colors             TEXT NOT NULL DEFAULT '',
    color_identity     TEXT NOT NULL DEFAULT '',
    power              TEXT,
    toughness          TEXT,
    loyalty            TEXT,
    defense            TEXT,
    rarity             TEXT,
    set_code           TEXT,
    set_name           TEXT,
    collector_number   TEXT,
    layout             TEXT,
    legalities         TEXT,
    produced_mana      TEXT,
    game_changer       INTEGER NOT NULL DEFAULT 0,
    card_faces         TEXT,
    image_url          TEXT,
    price_eur          REAL,
    price_usd          REAL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cards_oracle ON cards (oracle_id);
CREATE INDEX IF NOT EXISTS cards_name ON cards (name COLLATE NOCASE);

CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5 (
    name, printed_name, type_line, oracle_text, printed_text,
    content = 'cards', content_rowid = 'rowid',
    tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS cards_ai AFTER INSERT ON cards BEGIN
    INSERT INTO cards_fts (rowid, name, printed_name, type_line, oracle_text, printed_text)
    VALUES (new.rowid, new.name, new.printed_name, new.type_line, new.oracle_text, new.printed_text);
END;
CREATE TRIGGER IF NOT EXISTS cards_ad AFTER DELETE ON cards BEGIN
    INSERT INTO cards_fts (cards_fts, rowid, name, printed_name, type_line, oracle_text, printed_text)
    VALUES ('delete', old.rowid, old.name, old.printed_name, old.type_line, old.oracle_text, old.printed_text);
END;
CREATE TRIGGER IF NOT EXISTS cards_au AFTER UPDATE ON cards BEGIN
    INSERT INTO cards_fts (cards_fts, rowid, name, printed_name, type_line, oracle_text, printed_text)
    VALUES ('delete', old.rowid, old.name, old.printed_name, old.type_line, old.oracle_text, old.printed_text);
    INSERT INTO cards_fts (rowid, name, printed_name, type_line, oracle_text, printed_text)
    VALUES (new.rowid, new.name, new.printed_name, new.type_line, new.oracle_text, new.printed_text);
END;

CREATE TABLE IF NOT EXISTS decks (
    source_id            INTEGER PRIMARY KEY REFERENCES sources (id) ON DELETE CASCADE,
    remote_id            INTEGER,
    name                 TEXT,
    format_id            INTEGER,
    format_name          TEXT,
    colors               TEXT,
    commander_oracle_id  TEXT,
    partner_oracle_id    TEXT,
    companion_oracle_id  TEXT,
    description          TEXT,
    privacy              TEXT,
    bracket              TEXT,
    remote_updated_at    TEXT
);

CREATE TABLE IF NOT EXISTS entries (
    id               INTEGER PRIMARY KEY,
    source_id        INTEGER NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
    board            TEXT NOT NULL,
    scryfall_id      TEXT NOT NULL REFERENCES cards (scryfall_id),
    quantity         INTEGER NOT NULL,
    finish           TEXT,
    condition        TEXT,
    lang             TEXT,
    remote_entry_id  INTEGER
);
CREATE INDEX IF NOT EXISTS entries_source ON entries (source_id);
CREATE INDEX IF NOT EXISTS entries_card ON entries (scryfall_id);

CREATE TABLE IF NOT EXISTS formats (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id              INTEGER PRIMARY KEY,
    trigger         TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running',
    sources_ok      INTEGER NOT NULL DEFAULT 0,
    sources_failed  INTEGER NOT NULL DEFAULT 0,
    message         TEXT
);

-- Oracle-level card data from Scryfall (owned cards + any card looked up), joined on oracle_id.
CREATE TABLE IF NOT EXISTS oracle_cards (
    oracle_id       TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    mana_cost       TEXT,
    cmc             REAL,
    type_line       TEXT,
    oracle_text     TEXT,
    colors          TEXT NOT NULL DEFAULT '',
    color_identity  TEXT NOT NULL DEFAULT '',
    keywords        TEXT NOT NULL DEFAULT '[]',
    legalities      TEXT NOT NULL DEFAULT '{}',
    game_changer    INTEGER NOT NULL DEFAULT 0,
    edhrec_rank     INTEGER,
    price_eur       REAL,
    price_usd       REAL,
    produced_mana   TEXT,
    power           TEXT,
    toughness       TEXT,
    loyalty         TEXT,
    layout          TEXT,
    rarity          TEXT,
    image_url       TEXT,
    scryfall_uri    TEXT,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS oracle_cards_name ON oracle_cards (name COLLATE NOCASE);

-- Functional tags (Scryfall Tagger otag:...) per oracle card.
CREATE TABLE IF NOT EXISTS card_tags (
    tag        TEXT NOT NULL,
    oracle_id  TEXT NOT NULL,
    PRIMARY KEY (tag, oracle_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS card_tags_oracle ON card_tags (oracle_id);

CREATE TABLE IF NOT EXISTS tag_refresh (
    tag           TEXT PRIMARY KEY,
    refreshed_at  REAL NOT NULL,
    card_count    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS http_cache (
    key         TEXT PRIMARY KEY,
    url         TEXT,
    value       TEXT NOT NULL,
    expires_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    token_hash    TEXT NOT NULL UNIQUE,
    prefix        TEXT NOT NULL,
    scopes        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    last_used_at  TEXT,
    revoked       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id    TEXT PRIMARY KEY,
    client_name  TEXT,
    info_json    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    revoked      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS oauth_pending (
    id           TEXT PRIMARY KEY,
    client_id    TEXT NOT NULL REFERENCES oauth_clients (client_id) ON DELETE CASCADE,
    params_json  TEXT NOT NULL,
    expires_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash    TEXT PRIMARY KEY,
    client_id    TEXT NOT NULL REFERENCES oauth_clients (client_id) ON DELETE CASCADE,
    data_json    TEXT NOT NULL,
    expires_at   REAL NOT NULL,
    used         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    id                  INTEGER PRIMARY KEY,
    client_id           TEXT NOT NULL REFERENCES oauth_clients (client_id) ON DELETE CASCADE,
    access_hash         TEXT NOT NULL UNIQUE,
    refresh_hash        TEXT UNIQUE,
    scopes              TEXT NOT NULL,
    resource            TEXT,
    access_expires_at   INTEGER NOT NULL,
    refresh_expires_at  INTEGER,
    created_at          TEXT NOT NULL,
    last_used_at        TEXT,
    revoked             INTEGER NOT NULL DEFAULT 0
);

-- Daily price snapshot of every owned printing (Scryfall prices: Cardmarket EUR, TCGplayer USD).
CREATE TABLE IF NOT EXISTS price_history (
    scryfall_id  TEXT NOT NULL,
    day          TEXT NOT NULL,
    eur          REAL,
    eur_foil     REAL,
    usd          REAL,
    usd_foil     REAL,
    PRIMARY KEY (scryfall_id, day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS price_history_day ON price_history (day);

-- Decks built by Claude, kept until they can be written to Mythic Tools.
CREATE TABLE IF NOT EXISTS drafts (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    commander   TEXT,
    decklist    TEXT NOT NULL,
    notes       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS draft_versions (
    id          INTEGER PRIMARY KEY,
    draft_id    INTEGER NOT NULL REFERENCES drafts (id) ON DELETE CASCADE,
    decklist    TEXT NOT NULL,
    notes       TEXT,
    created_at  TEXT NOT NULL
);

-- Contents of every source at each sync where it changed (deck history, collection changes).
CREATE TABLE IF NOT EXISTS source_snapshots (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
    taken_at    TEXT NOT NULL,
    signature   TEXT NOT NULL,
    content     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS source_snapshots_source ON source_snapshots (source_id, id);

-- Cards the user wants, with an optional target price.
CREATE TABLE IF NOT EXISTS wishlist (
    id          INTEGER PRIMARY KEY,
    oracle_id   TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    target_eur  REAL,
    note        TEXT,
    created_at  TEXT NOT NULL,
    notified_at TEXT
);

-- Notifications produced by price alerts (shown in the app, pushed to subscribed devices).
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    url         TEXT,
    read        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint    TEXT PRIMARY KEY,
    keys        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

-- Versions of each Mythic deck (cardbrain/versions.py): v5 = 5th version, made through CardBrain after the user's
-- "oui" (the deck's Mythic name carries it), v5.1 = changed by hand in Mythic after v5. Keyed by the deck's link.
CREATE TABLE IF NOT EXISTS deck_versions (
    id          INTEGER PRIMARY KEY,
    deck_url    TEXT NOT NULL,
    major       INTEGER NOT NULL,
    minor       INTEGER NOT NULL DEFAULT 0,
    at          TEXT NOT NULL,
    origin      TEXT NOT NULL,
    name        TEXT,
    request     TEXT,
    summary     TEXT,
    added       TEXT,
    removed     TEXT,
    content     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deck_versions_deck ON deck_versions (deck_url, id);
-- A change CardBrain just made in Mythic, waiting for the sync that will record it as a version.
CREATE TABLE IF NOT EXISTS deck_version_notes (
    deck_url    TEXT PRIMARY KEY,
    major       INTEGER NOT NULL,
    name        TEXT,
    request     TEXT,
    summary     TEXT,
    at          TEXT NOT NULL
);

-- Every change CardBrain made in Mythic Tools (audit trail, and which decks CardBrain created).
CREATE TABLE IF NOT EXISTS mythic_writes (
    id          INTEGER PRIMARY KEY,
    at          TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT,
    status      TEXT NOT NULL,
    details     TEXT
);

-- Daily value of the whole library.
CREATE TABLE IF NOT EXISTS value_history (
    day           TEXT PRIMARY KEY,
    value_eur     REAL NOT NULL,
    copies        INTEGER NOT NULL,
    unique_cards  INTEGER NOT NULL
);

-- Physical storage (iPhone app, "Rangement"): storage types, containers holding a Mythic list, their rows.
-- The place of a card is computed from these and Mythic's lists (cardbrain/storage.py), never stored per card.
CREATE TABLE IF NOT EXISTS storage_types (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    forme       TEXT NOT NULL,
    ordre       TEXT NOT NULL,
    scan        TEXT NOT NULL,
    builtin     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS containers (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    type_id     INTEGER NOT NULL REFERENCES storage_types (id),
    source_id   INTEGER REFERENCES sources (id) ON DELETE SET NULL,
    place       TEXT,
    capacity    INTEGER,
    position    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS container_rows (
    id            INTEGER PRIMARY KEY,
    container_id  INTEGER NOT NULL REFERENCES containers (id) ON DELETE CASCADE,
    position      INTEGER NOT NULL,
    category      TEXT NOT NULL,
    from_letter   TEXT,
    label         TEXT
);
CREATE INDEX IF NOT EXISTS container_rows_container ON container_rows (container_id, position);
"""

# Columns added after the first release: (table, column, SQL type). Applied with ALTER TABLE.
MIGRATIONS = [
    ("oracle_cards", "name_fr", "TEXT"),
    ("oracle_cards", "type_line_fr", "TEXT"),
    ("oracle_cards", "text_fr", "TEXT"),
    ("oracle_cards", "fr_checked_at", "TEXT"),
    ("oracle_cards", "image_fr", "TEXT"),
    ("decks", "stats", "TEXT"),
    ("decks", "games", "TEXT"),
    ("drafts", "mythic_url", "TEXT"),
    ("drafts", "mythic_fp", "TEXT"),
    ("entries", "holdings", "TEXT"),
    ("entries", "linked", "TEXT"),
    ("entries", "linked_qty", "INTEGER"),
    ("entries", "linked_from", "TEXT"),
    ("entries", "collection_status", "TEXT"),
    ("entries", "collection_matches", "TEXT"),
    ("entries", "copies_here", "INTEGER"),
]
# SQL run once, right after the column it belongs to has been added.
MIGRATION_HOOKS = {
    # French images arrived after French names: look every card up again to fetch them.
    ("oracle_cards", "image_fr"): "UPDATE oracle_cards SET fr_checked_at = NULL",
}

# Storage types offered at first (the user edits them, and adds their own); only into an empty table.
SEED = """
INSERT INTO storage_types (name, forme, ordre, scan, builtin, created_at)
SELECT column1, column2, column3, column4, 1, datetime('now') FROM (VALUES
    ('Boîte triée', 'boite', 'couleur_nom', 'piles'),
    ('Classeur trié', 'classeur', 'couleur_nom', 'piles'),
    ('Classeur libre', 'classeur', 'cases_fixes', 'page'),
    ('Vrac', 'vrac', 'aucun', 'rafale'),
    ('Deck box', 'deck', 'deck', 'verif'))
WHERE NOT EXISTS (SELECT 1 FROM storage_types);
"""

# What removed features left in existing databases (harmless to run again).
CLEANUP = """
-- Purchase watch ("Achat", Vinted), removed.
DROP TABLE IF EXISTS buy_listings;
DROP TABLE IF EXISTS buy_queries;
DROP TABLE IF EXISTS buy_scans;
DROP TABLE IF EXISTS buy_ref_prices;
DELETE FROM app_settings WHERE key IN ('buy_criteria', 'buy_watch', 'buy_blocked_until');
DELETE FROM notifications WHERE kind = 'buy';
"""


@lru_cache(maxsize=256)
def _compile(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def _regexp(pattern: str | None, value: str | None) -> bool:
    """SQL `value REGEXP pattern` (case-insensitive); invalid patterns simply never match."""
    if pattern is None or value is None:
        return False
    compiled = _compile(pattern)
    return bool(compiled and compiled.search(value))


def utcnow() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = path

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.create_function("REGEXP", 2, _regexp, deterministic=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Open a connection, commit on success, roll back on error, always close."""
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            for table, column, sql_type in MIGRATIONS:
                existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
                    if (table, column) in MIGRATION_HOOKS:
                        conn.execute(MIGRATION_HOOKS[(table, column)])
            conn.executescript(CLEANUP)
            conn.executescript(SEED)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
