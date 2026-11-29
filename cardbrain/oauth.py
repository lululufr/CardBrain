"""OAuth 2.1 authorization server backing the MCP endpoint (used by claude.ai custom connectors).

Flow:
  1. claude.ai registers itself (Dynamic Client Registration, redirect URIs restricted to an allowlist).
  2. The user's browser hits the public /authorize; we park the request and redirect to the consent
     page on the *admin* side (behind the bastion), so only someone with admin access can approve.
  3. On approval we mint a single-use code; claude.ai swaps it at /token (PKCE checked by the SDK).
  4. Access tokens are opaque, short-lived and stored hashed; refresh tokens rotate on every use.
Static API tokens created in the admin UI (prefix cb_) are accepted as bearer tokens too.
"""

from __future__ import annotations

import json
import secrets
import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import Settings
from .db import Database, utcnow
from .security import (
    ACCESS_TOKEN_PREFIX,
    ALL_SCOPES,
    REFRESH_TOKEN_PREFIX,
    SCOPE_READ,
    STATIC_TOKEN_PREFIX,
    hash_token,
    new_token,
)

PENDING_TTL_SECONDS = 600
CODE_TTL_SECONDS = 300


class CardBrainOAuthProvider:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings

    # --- clients -------------------------------------------------------------------------------

    @staticmethod
    def _load_client(info_json: str) -> OAuthClientInformationFull:
        # The owner picks the scopes on the consent page, so any registered client may ask for all of them:
        # claude.ai registers with the scopes it saw in the metadata at the time (read only before), and the
        # SDK would otherwise refuse a later request for cardbrain:write with invalid_scope.
        client = OAuthClientInformationFull.model_validate_json(info_json)
        return client.model_copy(update={"scope": " ".join(ALL_SCOPES)})

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT info_json FROM oauth_clients WHERE client_id = ? AND revoked = 0", (client_id,)
            ).fetchone()
        return self._load_client(row["info_json"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        allowed = set(self.settings.redirect_uri_allowlist)
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or any(u not in allowed for u in uris):
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="redirect_uri non autorisée par ce serveur CardBrain",
            )
        with self.db.tx() as conn:
            count = conn.execute("SELECT COUNT(*) FROM oauth_clients WHERE revoked = 0").fetchone()[0]
            if count >= self.settings.max_oauth_clients:
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="trop de clients enregistrés ; révoquez-en depuis l'interface d'administration",
                )
            conn.execute(
                "INSERT INTO oauth_clients (client_id, client_name, info_json, created_at) VALUES (?, ?, ?, ?)",
                (client_info.client_id, client_info.client_name, client_info.model_dump_json(), utcnow()),
            )

    # --- authorization ---------------------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.settings.mcp_url.rstrip("/"):
            raise AuthorizeError(error="invalid_request", error_description="resource inconnue")
        request_id = secrets.token_urlsafe(24)
        with self.db.tx() as conn:
            conn.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (time.time(),))
            conn.execute(
                "INSERT INTO oauth_pending (id, client_id, params_json, expires_at) VALUES (?, ?, ?, ?)",
                (request_id, client.client_id, params.model_dump_json(), time.time() + PENDING_TTL_SECONDS),
            )
        return f"{self.settings.admin_base_url.rstrip('/')}/oauth/consent?request={request_id}"

    def get_pending(self, request_id: str) -> tuple[OAuthClientInformationFull, AuthorizationParams] | None:
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT p.params_json, c.info_json FROM oauth_pending p "
                "JOIN oauth_clients c ON c.client_id = p.client_id "
                "WHERE p.id = ? AND p.expires_at >= ? AND c.revoked = 0",
                (request_id, time.time()),
            ).fetchone()
        if not row:
            return None
        return (
            self._load_client(row["info_json"]),
            AuthorizationParams.model_validate_json(row["params_json"]),
        )

    def requested_scopes(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> list[str]:
        """What the client asked for (pre-ticks the consent page; the owner may still grant more or less)."""
        requested = params.scopes or ALL_SCOPES
        return [s for s in ALL_SCOPES if s in requested]

    def resolve_pending(self, request_id: str, approved: bool, granted_scopes: list[str]) -> str | None:
        """Consume a pending request and return the redirect URL back to the client."""
        pending = self.get_pending(request_id)
        if not pending:
            return None
        client, params = pending
        with self.db.tx() as conn:
            conn.execute("DELETE FROM oauth_pending WHERE id = ?", (request_id,))
            if not approved:
                return construct_redirect_uri(
                    str(params.redirect_uri), error="access_denied",
                    error_description="Accès refusé par l'utilisateur", state=params.state,
                )
            # The owner's choice on the consent page wins over the request (RFC 6749 §3.3: the token response
            # carries the scope actually granted).
            scopes = [s for s in ALL_SCOPES if s == SCOPE_READ or s in granted_scopes]
            code = secrets.token_urlsafe(32)
            data = AuthorizationCode(
                code="",  # never stored in clear
                scopes=scopes,
                expires_at=time.time() + CODE_TTL_SECONDS,
                client_id=client.client_id,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.settings.mcp_url,
                subject="owner",
            )
            conn.execute(
                "INSERT INTO oauth_codes (code_hash, client_id, data_json, expires_at) VALUES (?, ?, ?, ?)",
                (hash_token(code), client.client_id, data.model_dump_json(), data.expires_at),
            )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT data_json FROM oauth_codes WHERE code_hash = ? AND client_id = ? AND used = 0",
                (hash_token(authorization_code), client.client_id),
            ).fetchone()
        if not row:
            return None
        code = AuthorizationCode.model_validate_json(row["data_json"])
        return code.model_copy(update={"code": authorization_code})

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self.db.tx() as conn:
            cur = conn.execute(
                "UPDATE oauth_codes SET used = 1 WHERE code_hash = ? AND client_id = ? AND used = 0",
                (hash_token(authorization_code.code), client.client_id),
            )
            if cur.rowcount != 1:
                raise TokenError(error="invalid_grant", error_description="code déjà utilisé")
            return self._issue(conn, client.client_id, authorization_code.scopes)

    # --- tokens ----------------------------------------------------------------------------------

    def _issue(self, conn, client_id: str, scopes: list[str]) -> OAuthToken:
        access = new_token(ACCESS_TOKEN_PREFIX)
        refresh = new_token(REFRESH_TOKEN_PREFIX)
        now = int(time.time())
        conn.execute(
            "INSERT INTO oauth_tokens (client_id, access_hash, refresh_hash, scopes, resource, access_expires_at, "
            "refresh_expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (client_id, hash_token(access), hash_token(refresh), " ".join(scopes), self.settings.mcp_url,
             now + self.settings.access_token_ttl_seconds, now + self.settings.refresh_token_ttl_seconds, utcnow()),
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=self.settings.access_token_ttl_seconds,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        if not refresh_token.startswith(REFRESH_TOKEN_PREFIX):
            return None
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_tokens WHERE refresh_hash = ? AND client_id = ? AND revoked = 0",
                (hash_token(refresh_token), client.client_id),
            ).fetchone()
        if not row or (row["refresh_expires_at"] and row["refresh_expires_at"] < time.time()):
            return None
        return RefreshToken(
            token=refresh_token, client_id=row["client_id"], scopes=row["scopes"].split(),
            expires_at=row["refresh_expires_at"], resource=row["resource"], subject="owner",
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self.db.tx() as conn:
            cur = conn.execute(
                "UPDATE oauth_tokens SET revoked = 1 WHERE refresh_hash = ? AND client_id = ? AND revoked = 0",
                (hash_token(refresh_token.token), client.client_id),
            )
            if cur.rowcount != 1:
                raise TokenError(error="invalid_grant", error_description="refresh token invalide")
            return self._issue(conn, client.client_id, scopes or refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        now = int(time.time())
        with self.db.tx() as conn:
            if token.startswith(STATIC_TOKEN_PREFIX):
                row = conn.execute(
                    "SELECT * FROM api_tokens WHERE token_hash = ? AND revoked = 0", (hash_token(token),)
                ).fetchone()
                if not row:
                    return None
                conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (utcnow(), row["id"]))
                return AccessToken(
                    token=token, client_id=f"static:{row['id']}", scopes=row["scopes"].split(),
                    resource=self.settings.mcp_url, subject="owner",
                )
            if token.startswith(ACCESS_TOKEN_PREFIX):
                row = conn.execute(
                    "SELECT t.* FROM oauth_tokens t JOIN oauth_clients c ON c.client_id = t.client_id "
                    "WHERE t.access_hash = ? AND t.revoked = 0 AND c.revoked = 0 AND t.access_expires_at > ?",
                    (hash_token(token), now),
                ).fetchone()
                if not row:
                    return None
                conn.execute("UPDATE oauth_tokens SET last_used_at = ? WHERE id = ?", (utcnow(), row["id"]))
                return AccessToken(
                    token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                    expires_at=row["access_expires_at"], resource=row["resource"], subject="owner",
                )
        return None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        h = hash_token(token.token)
        with self.db.tx() as conn:
            conn.execute("UPDATE oauth_tokens SET revoked = 1 WHERE access_hash = ? OR refresh_hash = ?", (h, h))

    def purge_expired(self) -> None:
        now = time.time()
        with self.db.tx() as conn:
            conn.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (now,))
            conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now - 3600,))
            conn.execute(
                "DELETE FROM oauth_tokens WHERE (revoked = 1 OR refresh_expires_at < ?) AND created_at < ?",
                (now, _days_ago(7)),
            )


def _days_ago(days: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(days=days)).replace(microsecond=0).isoformat()


def describe_client(client: OAuthClientInformationFull) -> dict:
    return json.loads(client.model_dump_json(include={"client_id", "client_name", "redirect_uris", "scope"}))
