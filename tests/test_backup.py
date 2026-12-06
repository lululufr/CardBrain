"""Database backups: consistent gzipped copies without the HTTP cache, rotation, startup copy, admin page."""

from __future__ import annotations

import gzip
import sqlite3
from datetime import UTC, datetime, timedelta

from starlette.testclient import TestClient

from cardbrain import backup, drafts
from cardbrain.admin import build_admin_app


def _open(path, tmp_path):
    raw = tmp_path / "restored.db"
    raw.write_bytes(gzip.decompress(path.read_bytes()))
    conn = sqlite3.connect(raw)
    conn.row_factory = sqlite3.Row
    return conn


def test_backup_is_a_working_database_without_http_cache(db, settings, tmp_path):
    with db.tx() as conn:
        drafts.save(conn, name="Mon deck", decklist="1 Sol Ring")
        conn.execute("INSERT INTO http_cache (key, url, value, expires_at) VALUES ('k', 'u', '{}', 0)")
    path = backup.create(settings.db_path, settings.data_dir, "manual")
    assert backup.NAME.match(path.name) and path.parent == settings.data_dir / "backups"
    copy = _open(path, tmp_path)
    assert copy.execute("SELECT name FROM drafts").fetchone()["name"] == "Mon deck"
    assert copy.execute("SELECT COUNT(*) FROM http_cache").fetchone()[0] == 0
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not list((settings.data_dir / "backups").glob(".*"))  # no temporary file left behind
    [listed] = backup.list_backups(settings.data_dir)
    assert listed["name"] == path.name and listed["reason"] == "manuelle" and listed["size"] > 0


def test_rotation_keeps_last_days_and_weeks(db, settings):
    start = datetime(2026, 12, 6, 4, 0, tzinfo=UTC)
    for days_ago in range(90):  # one copy a night for three months, plus two pre-update copies today
        backup.create(settings.db_path, settings.data_dir, "daily", now=start - timedelta(days=days_ago))
    for hour in (10, 12):
        backup.create(settings.db_path, settings.data_dir, "update", tag="abc1234", now=start.replace(hour=hour))
    kept = sorted(p.name for p in (settings.data_dir / "backups").glob("*.db.gz"))
    days = {name[10:18] for name in kept}
    # 3 newest (2 updates + tonight's daily), 7 days, then one per week back to 8 weeks.
    assert {"cardbrain-20261206-120000-update-abc1234.db.gz", "cardbrain-20261206-100000-update-abc1234.db.gz",
            "cardbrain-20261206-040000-daily.db.gz"} <= set(kept)
    assert {f"202612{d:02d}" for d in range(1, 7)} | {"20261130"} <= days
    assert len(kept) == 3 + 6 + 7  # today counted once among the days; the 8 weeks add 7 older copies
    assert min(days) >= "20261012"  # nothing older than 8 weeks


def test_copy_before_a_new_version_only_when_it_changes(db, settings):
    assert backup.before_new_version(settings.db_path, settings.data_dir, "dev") is None
    first = backup.before_new_version(settings.db_path, settings.data_dir, "aaa1111")
    assert first and first.name.endswith("-update-avant.db.gz")
    assert backup.before_new_version(settings.db_path, settings.data_dir, "aaa1111") is None  # same version
    second = backup.before_new_version(settings.db_path, settings.data_dir, "bbb2222")
    assert second.name.endswith("-update-aaa1111.db.gz")  # named after the version being left


def test_system_page_backup_and_download(svc, settings):
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        assert "Pas encore de sauvegarde" in client.get("/system").text
        resp = client.post("/system/backup", data={"csrf": client.cookies["cb_csrf"]}, follow_redirects=False)
        assert resp.status_code == 303 and "Sauvegarde+faite" in resp.headers["location"]
        [b] = backup.list_backups(settings.data_dir)
        page = client.get("/system").text
        assert f'href="/system/backups/{b["name"]}" download' in page and "manuelle" in page
        file = client.get(f"/system/backups/{b['name']}")
        assert file.status_code == 200 and file.content[:2] == b"\x1f\x8b"  # gzip
        assert client.get("/system/backups/..%2Fcardbrain.db").status_code == 404
        assert client.get("/system/backups/secret.key").status_code == 404
