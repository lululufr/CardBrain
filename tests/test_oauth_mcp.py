"""End-to-end: claude.ai-style OAuth (DCR + PKCE + consent) then MCP tool calls with the token."""

import base64
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from cardbrain import store
from cardbrain.admin import build_admin_app
from cardbrain.mcp_server import build_public_app
from cardbrain.mythic.links import parse_link

from .conftest import DECK_URL, LIST_URL

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def public(svc):
    app = build_public_app(svc)
    with TestClient(app, base_url="https://cards.example.com") as client:
        yield client


@pytest.fixture
async def seeded(db, sync):
    with db.tx() as conn:
        store.add_source(conn, parse_link(DECK_URL))
        store.add_source(conn, parse_link(LIST_URL))
    await sync.run(trigger="test")


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(public, redirect=REDIRECT):
    return public.post("/register", json={
        "client_name": "Claude", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
    })


def _authorize(public, provider, client_id, *, approve=True, allow_write=False):
    verifier, challenge = _pkce()
    resp = public.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "xyz",
        "code_challenge": challenge, "code_challenge_method": "S256",
        "scope": "cardbrain:read cardbrain:write", "resource": "https://cards.example.com/mcp",
    }, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    consent = urlparse(resp.headers["location"])
    assert consent.netloc == "admin.example.internal" and consent.path == "/oauth/consent"
    request_id = parse_qs(consent.query)["request"][0]
    granted = ["cardbrain:read"] + (["cardbrain:write"] if allow_write else [])
    back = urlparse(provider.resolve_pending(request_id, approved=approve, granted_scopes=granted))
    return verifier, parse_qs(back.query)


def _login(public, provider, **kw):
    client_id = _register(public).json()["client_id"]
    verifier, query = _authorize(public, provider, client_id, **kw)
    assert query["state"] == ["xyz"]
    token = public.post("/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier, "resource": "https://cards.example.com/mcp",
    })
    assert token.status_code == 200, token.text
    return client_id, token.json(), query["code"][0], verifier


def _rpc(public, token, method, params=None, rid=1):
    resp = public.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
                       json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    return resp


def _initialize(public, token):
    return _rpc(public, token, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
    })


def _call_tool(public, token, name, args):
    init = _initialize(public, token)
    assert init.status_code == 200, init.text
    resp = _rpc(public, token, "tools/call", {"name": name, "arguments": args}, rid=2)
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert not result.get("isError"), result
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


def test_metadata_is_published(public):
    meta = public.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == "https://cards.example.com"
    assert meta["registration_endpoint"] == "https://cards.example.com/register"
    assert "S256" in meta["code_challenge_methods_supported"]
    prm = public.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == "https://cards.example.com/mcp"
    # MCP clients request the scopes listed here: write must be in it or the consent page never offers it.
    assert prm["scopes_supported"] == ["cardbrain:read", "cardbrain:write"]


@pytest.mark.parametrize("scope", [None, "cardbrain:read", "cardbrain:read cardbrain:write"])
def test_write_can_be_granted_to_a_client_registered_read_only(public, svc, scope):
    """claude.ai registered with the read-only scopes it saw before: it must still be able to get write."""
    client_id = public.post("/register", json={
        "client_name": "Claude", "redirect_uris": [REDIRECT], "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": "cardbrain:read",
    }).json()["client_id"]
    verifier, challenge = _pkce()
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "s",
              "code_challenge": challenge, "code_challenge_method": "S256",
              "resource": "https://cards.example.com/mcp"}
    if scope:
        params["scope"] = scope
    resp = public.get("/authorize", params=params, follow_redirects=False)
    assert resp.status_code == 302 and "/oauth/consent" in resp.headers["location"], resp.headers["location"]
    request_id = parse_qs(urlparse(resp.headers["location"]).query)["request"][0]

    admin = TestClient(build_admin_app(svc), base_url="https://admin.example.internal")
    page = admin.get("/oauth/consent", params={"request": request_id})
    assert 'name="allow_write"' in page.text
    assert ("checked>" in page.text.split('name="allow_write"')[1][:12]) == (scope != "cardbrain:read")
    back = admin.post("/oauth/consent", data={
        "csrf": admin.cookies["cb_csrf"], "request_id": request_id, "decision": "approve", "allow_write": "on",
    }, follow_redirects=False)
    assert back.status_code == 303
    code = parse_qs(urlparse(back.headers["location"]).query)["code"][0]
    token = public.post("/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier, "resource": "https://cards.example.com/mcp",
    })
    assert token.status_code == 200, token.text
    assert token.json()["scope"] == "cardbrain:read cardbrain:write"
    refreshed = public.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": token.json()["refresh_token"], "client_id": client_id,
    })
    assert refreshed.json()["scope"] == "cardbrain:read cardbrain:write"


def test_mcp_requires_bearer(public):
    resp = public.post("/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp.status_code == 401
    assert "resource_metadata" in resp.headers["www-authenticate"]
    bad = _rpc(public, "cba_not-a-real-token", "tools/list")
    assert bad.status_code == 401


def test_registration_rejects_unknown_redirect(public):
    resp = _register(public, redirect="https://attacker.example/callback")
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


def test_full_oauth_flow_then_tools(public, provider, seeded):
    client_id, tokens, code, verifier = _login(public, provider)
    assert tokens["scope"] == "cardbrain:read"  # write not granted at consent

    stats = _call_tool(public, tokens["access_token"], "library_stats", {})
    assert stats["sources"] == 2 and stats["copies"] == 7  # the maybeboard card is planned, not owned

    found = _call_tool(public, tokens["access_token"], "search_library", {"query": "id<=ur o:library"})
    assert [c["name"] for c in found["cards"]] == ["Expressive Iteration"]

    deck = _call_tool(public, tokens["access_token"], "get_deck", {"deck": "Jace"})
    assert deck["deck"]["commander"] == "Jace, Test"
    assert deck["collection_status"]["summary"] == {"owned": 4}  # every card linked to the collection

    markers = _call_tool(public, tokens["access_token"], "deck_collection_status", {"deck": "Jace", "statuses": ["none"]})
    assert markers["known"] is True and markers["summary"] == {"owned": 4} and markers["cards"] == {}
    overview = _call_tool(public, tokens["access_token"], "deck_collection_status", {})
    assert overview["decks"][0]["summary"] == {"owned": 4}

    # Codes are single use.
    replay = public.post("/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier,
    })
    assert replay.status_code == 400

    # Refresh rotates: the old refresh token stops working.
    refreshed = public.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id,
    })
    assert refreshed.status_code == 200, refreshed.text
    again = public.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id,
    })
    assert again.status_code == 400
    assert _initialize(public, refreshed.json()["access_token"]).status_code == 200


def test_wrong_pkce_verifier_is_rejected(public, provider):
    client_id = _register(public).json()["client_id"]
    _, query = _authorize(public, provider, client_id)
    resp = public.post("/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": secrets.token_urlsafe(48),
    })
    assert resp.status_code == 400


def test_denied_consent_returns_access_denied(public, provider):
    client_id = _register(public).json()["client_id"]
    _, query = _authorize(public, provider, client_id, approve=False)
    assert query["error"] == ["access_denied"] and "code" not in query


def test_static_token_and_revocation(public, svc, db, seeded):
    admin = TestClient(build_admin_app(svc), base_url="https://admin.example.internal")
    admin.get("/")
    csrf = admin.cookies["cb_csrf"]
    page = admin.post("/tokens", data={"csrf": csrf, "name": "Claude Code"})
    token = re.search(r"\bcb_[A-Za-z0-9_-]{20,}", page.text).group(0)
    assert _call_tool(public, token, "get_card", {"card": "Sol Ring"})["name"] == "Sol Ring"

    with db.tx() as conn:
        token_id = conn.execute("SELECT id FROM api_tokens").fetchone()[0]
    admin.post(f"/tokens/{token_id}/revoke", data={"csrf": csrf})
    assert _initialize(public, token).status_code == 401


def test_revoking_client_kills_its_tokens(public, svc, provider):
    client_id, tokens, _, _ = _login(public, provider)
    admin = TestClient(build_admin_app(svc), base_url="https://admin.example.internal")
    admin.get("/access")
    admin.post(f"/clients/{client_id}/revoke", data={"csrf": admin.cookies["cb_csrf"]})
    assert _initialize(public, tokens["access_token"]).status_code == 401
