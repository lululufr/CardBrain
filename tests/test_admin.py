import base64

import pytest
from starlette.testclient import TestClient

from cardbrain.admin import build_admin_app


@pytest.fixture
def admin(settings, db, provider, sync):
    with TestClient(build_admin_app(settings, db, provider, sync), base_url="https://admin.example.internal") as c:
        c.get("/")
        yield c


def test_pages_render_with_security_headers(admin):
    for path in ("/", "/library", "/access"):
        resp = admin.get(path)
        assert resp.status_code == 200, path
        assert resp.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]


def test_post_without_csrf_is_rejected(admin):
    resp = admin.post("/sources", data={"url": "https://mythic.tools/user/a/deck/b"})
    assert resp.status_code == 422  # csrf field missing
    resp = admin.post("/sources", data={"url": "https://mythic.tools/user/a/deck/b", "csrf": "forged"})
    assert resp.status_code == 403


def test_add_invalid_link_shows_error(admin):
    resp = admin.post("/sources", data={"url": "https://example.com/x", "csrf": admin.cookies["cb_csrf"]})
    assert resp.status_code == 200
    assert "mythic.tools" in resp.text


def test_add_link_registers_source(admin, db, fetcher):
    resp = admin.post("/sources", data={
        "url": "https://mythic.tools/user/5V7gN6/deck/3yHBEL", "csrf": admin.cookies["cb_csrf"],
    })
    assert resp.status_code == 200
    with db.tx() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1


def test_consent_page_handles_unknown_request(admin):
    resp = admin.get("/oauth/consent", params={"request": "nope"})
    assert "expirée" in resp.text


def test_admin_password(settings, db, provider, sync):
    settings.admin_password = "s3cret"
    client = TestClient(build_admin_app(settings, db, provider, sync))
    assert client.get("/").status_code == 401
    assert client.get("/healthz").status_code == 200
    good = base64.b64encode(b"admin:s3cret").decode()
    assert client.get("/", headers={"Authorization": f"Basic {good}"}).status_code == 200
    bad = base64.b64encode(b"admin:nope").decode()
    assert client.get("/", headers={"Authorization": f"Basic {bad}"}).status_code == 401


def test_healthz_reports_version(admin):
    body = admin.get("/healthz").json()
    assert body["status"] == "ok" and body["version"]


def test_system_page_without_systemd_updater(admin, settings):
    resp = admin.get("/system")
    assert resp.status_code == 200 and "Docker" in resp.text
    resp = admin.post("/system/update", data={"csrf": admin.cookies["cb_csrf"], "action": "update"})
    assert not (settings.data_dir / "update-request").exists()


def test_system_update_request_and_status(settings, db, provider, sync):
    import json

    settings.updater = "systemd"
    (settings.data_dir / "update-status.json").write_text(json.dumps({
        "state": "available", "message": "Mise à jour disponible.", "branch": "main", "current": "39cc47c",
        "remote": "abc1234", "remote_subject": "Nouvelle fonctionnalité", "pending_commits": 2,
        "auto_update": True, "updated_at": "2026-11-28T17:00:00+00:00",
    }), encoding="utf-8")
    (settings.data_dir / "update.log").write_text("2026-11-28 17:00:00  Mise à jour 39cc47c -> abc1234\n", encoding="utf-8")
    app = build_admin_app(settings, db, provider, sync)
    with TestClient(app, base_url="https://admin.example.internal") as client:
        page = client.get("/system")
        assert "Nouvelle fonctionnalité" in page.text and "2 commit(s) en attente" in page.text
        assert "mise à jour</span>" in client.get("/").text  # badge in the nav
        client.post("/system/update", data={"csrf": client.cookies["cb_csrf"], "action": "check"})
        assert (settings.data_dir / "update-request").read_text() == "check"
        page = client.get("/system")
        assert "Opération en cours" in page.text and "disabled" in page.text
        client.post("/system/update", data={"csrf": client.cookies["cb_csrf"], "action": "anything"})
        assert (settings.data_dir / "update-request").read_text() == "update"
