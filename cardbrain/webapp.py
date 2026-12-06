"""The Rangement web app, served at /app on the public listener and added to the iPhone's home screen.

Its code lives in app/ (Expo). The server has no Node.js, so the web build is committed: `npm --prefix app run
build:web` exports it into cardbrain/webapp/ and stamps it with a digest of app/'s sources (source.json). A test
compares that digest with the sources, so a change to the app that was not rebuilt fails before it is deployed.

    uv run python -m cardbrain.webapp stamp    (run by build:web, after the export)
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import sys
from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Scope

WEBAPP_DIR = Path(__file__).parent / "webapp"
APP_DIR = Path(__file__).parent.parent / "app"
STAMP = "source.json"

# What the export is made from. zxing_reader.wasm is copied from node_modules (package-lock.json pins it).
SOURCES = ("app.json", "package.json", "package-lock.json", "src", "public")
NOT_SOURCES = {"public/zxing_reader.wasm"}

mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("application/wasm", ".wasm")

CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'wasm-unsafe-eval'",  # the QR code decoder is WebAssembly
    "style-src 'self' 'unsafe-inline'",  # react-native-web writes its styles at run time
    "img-src 'self' data: blob: https://*.scryfall.io https://mythictools.io",
    "font-src 'self' data:",
    "connect-src 'self'",
    "media-src 'self' blob:",
    "worker-src 'self' blob:",
    "manifest-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
])
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=()",
}
HASHED_DIRS = ("_expo", "assets")  # file names carry their content hash: cached for good


def source_digest(app_dir: Path = APP_DIR) -> str:
    """SHA-256 of the app's sources, line endings normalised (a Windows checkout has CRLF, GitHub's runner LF)."""
    files: list[Path] = []
    for name in SOURCES:
        p = app_dir / name
        files.extend(sorted(f for f in p.rglob("*") if f.is_file()) if p.is_dir() else [p] if p.is_file() else [])
    digest = hashlib.sha256()
    for f in sorted(files, key=lambda f: f.relative_to(app_dir).as_posix()):
        rel = f.relative_to(app_dir).as_posix()
        if rel in NOT_SOURCES:
            continue
        digest.update(rel.encode() + b"\0" + f.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def built_digest(webapp_dir: Path = WEBAPP_DIR) -> str | None:
    try:
        return json.loads((webapp_dir / STAMP).read_text(encoding="utf-8"))["sources_sha256"]
    except (OSError, ValueError, KeyError):
        return None


def stamp(webapp_dir: Path = WEBAPP_DIR, app_dir: Path = APP_DIR) -> str:
    digest = source_digest(app_dir)
    (webapp_dir / STAMP).write_text(json.dumps({"sources_sha256": digest}, indent=2) + "\n", encoding="utf-8",
                                    newline="\n")
    return digest


class WebAppFiles(StaticFiles):
    """The exported files, plus the app's own pages: /app/deck/3 is a screen, served as index.html for the app to route."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or "." in os.path.basename(path):  # a missing file stays missing
                raise
            response = await super().get_response("index.html", scope)
            path = "index.html"
        response.headers.update(HEADERS)
        hashed = path.replace(os.sep, "/").split("/", 1)[0] in HASHED_DIRS
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return response


def build_webapp(directory: Path = WEBAPP_DIR) -> ASGIApp:
    """Gzipped: the JavaScript and the fonts shrink to a third, on a phone's connection."""
    return GZipMiddleware(WebAppFiles(directory=directory, html=True, check_dir=False), minimum_size=1024)


if __name__ == "__main__":
    if sys.argv[1:] != ["stamp"]:
        sys.exit(__doc__)
    if not (WEBAPP_DIR / "index.html").is_file():
        sys.exit(f"Pas d'export web dans {WEBAPP_DIR} : lance d'abord npm --prefix app run build:web.")
    print(f"{WEBAPP_DIR / STAMP} : {stamp()}")
