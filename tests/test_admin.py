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
