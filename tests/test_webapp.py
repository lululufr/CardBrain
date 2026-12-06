"""The Rangement web app: its committed build matches app/'s sources, and the public listener serves it at /app."""

from __future__ import annotations

import re

import pytest
from starlette.testclient import TestClient

from cardbrain import webapp
from cardbrain.admin import build_admin_app
from cardbrain.mcp_server import build_public_app


def test_build_is_up_to_date():
    assert (webapp.WEBAPP_DIR / "index.html").is_file(), "pas d'export web : npm --prefix app run build:web"
    assert webapp.built_digest() == webapp.source_digest(), (
        "app/ a changé depuis le dernier export web (cardbrain/webapp) : lance npm --prefix app run build:web "
        "et commite cardbrain/webapp avec le changement")


def test_digest_ignores_line_endings(tmp_path):
    for name, text in [("app.json", b'{\r\n  "a": 1\r\n}\r\n'), ("src/x.ts", b"export {};\r\n")]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(text)
    crlf = webapp.source_digest(tmp_path)
    for name in ("app.json", "src/x.ts"):
        (tmp_path / name).write_bytes((tmp_path / name).read_bytes().replace(b"\r\n", b"\n"))
    assert webapp.source_digest(tmp_path) == crlf
    (tmp_path / "src/x.ts").write_bytes(b"export const x = 1;\n")
    assert webapp.source_digest(tmp_path) != crlf


@pytest.fixture
def public(svc):
    with TestClient(build_public_app(svc), base_url="https://cards.example.com") as client:
        yield client


def test_served_at_app(public):
    home = public.get("/app/")
    assert home.status_code == 200 and '<div id="root">' in home.text
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
    assert home.headers["cache-control"] == "no-cache"
    assert public.get("/app", follow_redirects=False).headers["location"].endswith("/app/")

    # A screen of the app, opened directly (the home screen icon, a reload): the app itself, which routes it.
    deck = public.get("/app/deck/3")
    assert deck.status_code == 200 and deck.text == home.text

    manifest = public.get("/app/manifest.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert manifest.json()["start_url"] == "/app/"
    assert public.get("/app/zxing_reader.wasm").headers["content-type"] == "application/wasm"

    script = re.search(r'src="/app/(_expo/static/js/web/entry-[0-9a-f]+\.js)"', home.text).group(1)
    js = public.get(f"/app/{script}", headers={"Accept-Encoding": "gzip"})
    assert js.status_code == 200 and "immutable" in js.headers["cache-control"]
    assert js.headers["content-encoding"] == "gzip"

    assert public.get("/app/_expo/static/js/web/missing.js").status_code == 404
    assert public.get("/app/..%2f..%2fpyproject.toml").status_code == 404
    assert public.post("/app/").status_code == 405


def test_admin_shows_the_app_address(svc):
    admin = TestClient(build_admin_app(svc), base_url="https://admin.example.internal")
    page = admin.get("/access").text
    assert 'href="https://cards.example.com/app/"' in page
    assert page.count('src="data:image/svg+xml') == 1  # the address's QR code, to open it from the iPhone's camera


def test_api_still_answers_under_app(public):
    # /app/v1 is the API, mounted before the web app: never the app's index.html.
    resp = public.get("/app/v1/me")
    assert resp.status_code == 401 and resp.headers["content-type"].startswith("application/json")
    assert public.get("/app/v1/nothing-here").status_code == 404
