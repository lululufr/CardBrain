"""Tiny in-memory fixed-window rate limiter per client IP (enough for a single-user service)."""

from __future__ import annotations

import time

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp, per_minute: int = 240, trust_proxy: bool = True):
        self.app = app
        self.per_minute = per_minute
        self.trust_proxy = trust_proxy
        self._windows: dict[str, tuple[int, int]] = {}

    def _client_ip(self, scope: Scope) -> str:
        if self.trust_proxy:
            for name, value in scope.get("headers", []):
                if name == b"x-forwarded-for":
                    return value.decode("latin-1").split(",")[0].strip()
        client = scope.get("client")
        return client[0] if client else "unknown"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.per_minute <= 0:
            await self.app(scope, receive, send)
            return
        ip = self._client_ip(scope)
        window = int(time.time() // 60)
        start, count = self._windows.get(ip, (window, 0))
        if start != window:
            start, count = window, 0
        count += 1
        self._windows[ip] = (start, count)
        if len(self._windows) > 10_000:
            self._windows = {k: v for k, v in self._windows.items() if v[0] == window}
        if count > self.per_minute:
            response = JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": "60"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
