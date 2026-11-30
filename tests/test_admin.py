import pytest
from starlette.testclient import TestClient

from cardbrain.admin import build_admin_app


@pytest.fixture
def admin(svc):
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as c:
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


def test_admin_has_no_login(admin):
    # Protected by the bastion only: no Basic auth challenge.
    resp = admin.get("/")
    assert resp.status_code == 200 and "www-authenticate" not in resp.headers


def test_healthz_reports_version(admin):
    body = admin.get("/healthz").json()
    assert body["status"] == "ok" and body["version"]


def test_system_page_without_systemd_updater(admin, settings):
    resp = admin.get("/system")
    assert resp.status_code == 200 and "Docker" in resp.text
    resp = admin.post("/system/update", data={"csrf": admin.cookies["cb_csrf"], "action": "update"})
    assert not (settings.data_dir / "update-request").exists()


def test_system_update_request_and_status(settings, svc):
    import json

    settings.updater = "systemd"
    (settings.data_dir / "update-status.json").write_text(json.dumps({
        "state": "available", "message": "Mise à jour disponible.", "branch": "main", "current": "39cc47c",
        "remote": "abc1234", "remote_subject": "Nouvelle fonctionnalité", "pending_commits": 2,
        "auto_update": True, "updated_at": "2026-11-28T17:00:00+00:00",
    }), encoding="utf-8")
    (settings.data_dir / "update.log").write_text("2026-11-28 17:00:00  Mise à jour 39cc47c -> abc1234\n", encoding="utf-8")
    app = build_admin_app(svc)
    with TestClient(app, base_url="https://admin.example.internal") as client:
        page = client.get("/system")
        assert "Nouvelle fonctionnalité" in page.text and "2 en attente" in page.text
        assert 'title="Mise à jour disponible"' in client.get("/").text  # badge in the nav
        client.post("/system/update", data={"csrf": client.cookies["cb_csrf"], "action": "check"})
        assert (settings.data_dir / "update-request").read_text() == "check"
        page = client.get("/system")
        assert "Opération en cours" in page.text and "disabled" in page.text
        client.post("/system/update", data={"csrf": client.cookies["cb_csrf"], "action": "anything"})
        assert (settings.data_dir / "update-request").read_text() == "update"


def test_placeholder_color():
    from cardbrain.admin import placeholder_color

    assert placeholder_color("U") == "u" and placeholder_color("ur") == "m"
    assert placeholder_color("") == "c" and placeholder_color(None) == "c"


async def test_card_sheet_back_links_and_actions_menu(svc, db):
    from cardbrain import prices, store
    from cardbrain.mythic.links import parse_link

    from .conftest import DECK_URL, LIST_URL

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        deck = client.get("/sources/1").text
        # Card rows open the in-app card sheet instead of the raw picture in a new tab.
        assert 'href="/cards/o-solring" data-sheet' in deck and 'compact" href="https://cards.scryfall.io' not in deck
        assert 'data-ph="u"' in deck  # Island: tinted fallback if its picture fails to load
        assert 'class="back" href="/"' in deck and '<details class="menu">' in deck
        assert 'class="brand"' in client.get("/").text and 'class="back"' not in client.get("/").text

        sheet = client.get("/cards/o-iter", params={"partial": "sheet"}).text
        assert "<html" not in sheet and "Itération expressive" in sheet and "Classeur" in sheet
        assert 'class="price-chart" data-oracle="o-iter"' in sheet
        page = client.get("/cards/o-iter").text
        assert "<html" in page and 'class="back" href="/library"' in page
        assert client.get("/cards/unknown").status_code == 404

        # Not owned (known from Scryfall through a draft): still a sheet, flagged as missing.
        client.post("/drafts", data={"csrf": client.cookies["cb_csrf"], "name": "Test",
                                     "decklist": "1 Swords to Plowshares\n1 Sol Ring"})
        draft = client.get("/drafts/1").text
        assert 'href="/cards/o-stp" data-sheet' in draft and 'class="field-row wrap mt10"' in draft
        stp = client.get("/cards/o-stp", params={"partial": "sheet"}).text
        assert "pas dans ta collection" in stp and "price-chart" not in stp

    with db.tx() as conn:  # the UI-only fields stay out of the MCP price tools
        assert all("oracle_id" not in c and "colors" not in c for c in prices.most_valuable(conn))
        assert all(c.get("oracle_id") for c in prices.most_valuable(conn, images=True))


def test_settings_hub_and_pages(admin):
    nav = admin.get("/").text
    assert 'href="/settings"' in nav and ">Réglages<" in nav and 'href="/system" class' not in nav  # 4 tabs
    hub = admin.get("/settings").text
    for href in ("/access", "/settings/mythic", "/settings/sync", "/settings/alerts", "/system"):
        assert f'href="{href}"' in hub
    assert "Non connecté" in hub and "Aucune synchronisation" in hub
    for path, marker in (("/settings/mythic", "Enregistrer la session"), ("/settings/sync", "Tout synchroniser maintenant"),
                         ("/settings/alerts", "Activer les notifications"), ("/access", "Créer un jeton"),
                         ("/system", "Mises à jour")):
        page = admin.get(path).text
        assert marker in page and 'class="back" href="/settings"' in page, path
        assert '<a href="/settings" class="active">' in page, path  # the Réglages tab stays lit
    assert "Enregistrer la session" not in admin.get("/access").text  # Mythic moved out of the Claude page
    csrf = admin.cookies["cb_csrf"]
    resp = admin.post("/mythic/forget", data={"csrf": csrf}, follow_redirects=False)
    assert resp.headers["location"] == "/settings/mythic?ok=Session+Mythic+Tools+supprim%C3%A9e+de+CardBrain."
    resp = admin.post("/sync", data={"csrf": csrf, "from_page": "settings"}, follow_redirects=False)
    assert resp.headers["location"].startswith("/settings/sync?")
    resp = admin.post("/alerts/settings", data={"csrf": csrf, "card_pct": "12", "card_min_eur": "2", "value_pct": "4"},
                      follow_redirects=False)
    assert resp.headers["location"].startswith("/settings/alerts?")


def test_home_add_drawer_and_empty_state(admin):
    home = admin.get("/").text
    assert '<details class="drawer">' in home and "+ Ajouter" in home and "Un deck à partir d'une liste" in home
    assert "Commence par ajouter un deck" in home and "Synchronisations" not in home
    assert 'href="/settings/mythic"' in home  # not connected: discovery points to the Mythic settings


async def test_section_tabs(svc, db):
    from cardbrain import store
    from cardbrain.mythic.links import parse_link

    from .conftest import DECK_URL, LIST_URL

    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await svc.sync.run(trigger="test")
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as client:
        deck = client.get("/sources/1").text
        assert 'class="tabbar" data-tabs' in deck and 'href="#cards"' in deck and 'id="cards"' in deck
        assert deck.count('id="shopping"') <= 1  # the panel id is not reused by the copyable list
        binder = client.get("/sources/2").text
        assert "data-tabs" not in binder and 'id="cards"' in binder  # a binder has a single section
        prices = client.get("/prices").text
        for panel in ("overview", "movers", "wishlist", "alerts"):
            assert f'href="#{panel}"' in prices and f'id="{panel}"' in prices
        assert "Activer les notifications" not in prices and 'href="/settings/alerts"' in prices
        home = client.get("/").text
        assert "Dernière synchronisation le" in home and 'href="/settings/sync"' in home
