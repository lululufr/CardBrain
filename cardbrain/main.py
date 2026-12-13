"""Entry point: one process, two HTTP listeners (public MCP/OAuth + admin UI), a scheduler and a browser."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from . import backup, updates
from .admin import build_admin_app
from .config import Settings, get_settings
from .db import Database
from .mcp_server import build_public_app
from .mythic.fetcher import MythicFetcher
from .services import build_services

log = logging.getLogger("cardbrain")


async def check_mythic_session(svc) -> None:
    """Warn the user (in-app + push) when the Mythic Tools session stops working."""
    from . import alerts
    from .mythic.writer import MythicError

    if not svc.mythic.writer.configured:
        return
    try:
        status = await svc.mythic.writer.status()
    except MythicError as exc:
        status = {"connected": False, "message": str(exc)}
    with svc.db.tx() as conn:
        import json as _json

        from .db import utcnow
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('mythic_status', ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (_json.dumps({**status, "checked_at": utcnow()}, ensure_ascii=False),))
        note = None if status.get("connected") else alerts.notify(
            conn, "mythic", "Session Mythic Tools expirée",
            "Reconnecte CardBrain à ton compte (Réglages → Mythic Tools) pour que Claude puisse créer des decks.", "/settings/mythic")
    if note:
        await asyncio.to_thread(svc.push.send, [note])


async def daily_backup(svc) -> None:
    """Daily copy of the database; a failure is notified (in the app and on the phone)."""
    from . import alerts

    try:
        await asyncio.to_thread(backup.create, svc.settings.db_path, svc.settings.data_dir, "daily")
        return
    except Exception as exc:
        log.exception("daily database backup failed")
        error = f"{type(exc).__name__} : {exc}"
    with svc.db.tx() as conn:
        note = alerts.notify(conn, "system", "Sauvegarde de la base impossible",
                             f"La copie quotidienne a échoué ({error[:200]}).", "/system")
    if note:
        await asyncio.to_thread(svc.push.send, [note])


async def serve(settings: Settings) -> None:
    settings.resolved_secret_key()
    try:  # before the migrations of a new version run
        backup.before_new_version(settings.db_path, settings.data_dir, updates.version().get("commit"))
    except Exception:  # never keep the service from starting: the daily copy will try again
        log.exception("backup before the new version failed")
    db = Database(settings.db_path)
    db.init()

    fetcher = MythicFetcher(headless=settings.browser_headless, timeout_seconds=settings.fetch_timeout_seconds)
    svc = build_services(settings, db, fetcher)

    public_app = build_public_app(svc)
    admin_app = build_admin_app(svc)

    async def daily() -> None:
        await daily_backup(svc)  # first: the state before the day's sync
        if svc.mythic.writer.configured:
            try:  # Mythic is the source of truth: its new decks/binders come in, the ones deleted there leave
                await svc.mythic.discover(apply=True)
            except Exception as exc:
                log.warning("daily discovery failed: %s", exc)
        await svc.sync.run(trigger="schedule")
        try:  # a deck deleted in Mythic since the last sync reads empty now: it leaves CardBrain today
            svc.mythic.prune_after_sync()
        except Exception as exc:
            log.warning("removal of the decks deleted in Mythic failed: %s", exc)
        await svc.enricher.daily()
        await check_mythic_session(svc)

    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    scheduler.add_job(daily, CronTrigger.from_crontab(settings.sync_cron, timezone=settings.timezone),
                      id="daily-sync", max_instances=1, coalesce=True)
    scheduler.add_job(svc.provider.purge_expired, "interval", hours=1, id="purge-oauth")
    # Shortly after start: fill in Scryfall data and functional tags if missing or stale.
    scheduler.add_job(svc.enricher.daily, "date",
                      run_date=datetime.now(ZoneInfo(settings.timezone)) + timedelta(seconds=20), id="startup-enrich")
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
        await svc.aclose()


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per Scryfall page is too noisy
    try:
        asyncio.run(serve(get_settings()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
