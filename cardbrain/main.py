"""Entry point: one process, two HTTP listeners (public MCP/OAuth + admin UI), a scheduler and a browser."""

from __future__ import annotations

import asyncio
import logging

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .admin import build_admin_app
from .config import Settings, get_settings
from .db import Database
from .mcp_server import build_public_app
from .mythic.fetcher import MythicFetcher
from .oauth import CardBrainOAuthProvider
from .sync import SyncService

log = logging.getLogger("cardbrain")


async def serve(settings: Settings) -> None:
    settings.resolved_secret_key()
    db = Database(settings.db_path)
    db.init()

    fetcher = MythicFetcher(headless=settings.browser_headless, timeout_seconds=settings.fetch_timeout_seconds)
    sync = SyncService(db, fetcher)
    provider = CardBrainOAuthProvider(db, settings)

    public_app = build_public_app(settings, db, provider, sync)
    admin_app = build_admin_app(settings, db, provider, sync)

    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    scheduler.add_job(sync.run, CronTrigger.from_crontab(settings.sync_cron, timezone=settings.timezone),
                      kwargs={"trigger": "schedule"}, id="daily-sync", max_instances=1, coalesce=True)
    scheduler.add_job(provider.purge_expired, "interval", hours=1, id="purge-oauth")
    scheduler.start()

    proxy = {"proxy_headers": settings.trust_proxy_headers, "forwarded_allow_ips": "*"}
    servers = [
        uvicorn.Server(uvicorn.Config(public_app, host=settings.public_bind, port=settings.public_port,
                                      log_level="info", **proxy)),
        uvicorn.Server(uvicorn.Config(admin_app, host=settings.admin_bind, port=settings.admin_port,
                                      log_level="info", lifespan="off", **proxy)),
    ]
    for server in servers:
        server.install_signal_handlers = lambda: None  # handled below for both servers at once

    log.info("public (MCP) on %s:%s -> %s", settings.public_bind, settings.public_port, settings.mcp_url)
    log.info("admin UI on %s:%s -> %s", settings.admin_bind, settings.admin_port, settings.admin_base_url)
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        scheduler.shutdown(wait=False)
        await fetcher.stop()


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(serve(get_settings()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
