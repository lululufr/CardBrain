"""Token generation/hashing and small helpers shared by the admin UI and the OAuth provider."""

from __future__ import annotations

import hashlib
import secrets

SCOPE_READ = "cardbrain:read"
SCOPE_WRITE = "cardbrain:write"
ALL_SCOPES = [SCOPE_READ, SCOPE_WRITE]
# Describing the physical storage from the iPhone app (static tokens only, never offered to OAuth clients).
SCOPE_STORAGE = "cardbrain:storage"

STATIC_TOKEN_PREFIX = "cb_"
ACCESS_TOKEN_PREFIX = "cba_"
REFRESH_TOKEN_PREFIX = "cbr_"


def new_token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
