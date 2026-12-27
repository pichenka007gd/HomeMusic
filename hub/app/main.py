"""HomeMusic Hub: FastAPI app (API + PWA static files) with in-process job workers."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.config import get_settings
from app.logging_setup import setup_logging

log = logging.getLogger("app")


def _import_handlers() -> None:
    # registering job handlers is a side effect of importing these modules
    import app.imports.core
    import app.jobs.downloads
    import app.jobs.playback_flac
    import app.library.soulseek_pipeline
    import app.mixes.core

    try:
        import app.ai.pipeline  # noqa: F401
    except ImportError:
        log.warning("assistant pipeline not available")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    setup_logging(s.log_level)
    for d in (s.library_dir, s.staging_dir, s.trash_dir, s.backups_dir):
        d.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(db.run_migrations)
    db.init_engine()

    from app import listen
    from app.housekeeping import scheduler_loop
    from app.jobs.downloads import playlist_adds_loop
    from app.jobs.queue import WorkerPool, recover_stale
    from app.library.flac_upgrade import liked_master_loop, recover_pending as recover_flac_upgrades
    from app.mixes import smart, wave
    from app.mixes.core import schedule_loop
    from app.plays import scrobbles_loop
    from app.services import svc

    svc.start()
    _import_handlers()
    pool = WorkerPool(s.cfg.jobs.workers)
    tasks: list[asyncio.Task] = []
    if not s.disable_background:
        await recover_flac_upgrades()
        n = await recover_stale()
        if n:
            log.info("re-queued %s interrupted jobs", n)
        pool.start()
        tasks.append(asyncio.create_task(liked_master_loop(), name="liked-flac"))
        tasks.append(asyncio.create_task(scheduler_loop(), name="scheduler"))
        tasks.append(asyncio.create_task(scrobbles_loop(), name="scrobbles"))
        tasks.append(asyncio.create_task(schedule_loop(), name="mixes"))
        tasks.append(asyncio.create_task(playlist_adds_loop(), name="playlist-adds"))
    log.info("hub started")
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await pool.stop()
        await listen.reset()
        await wave.reset()
        await smart.reset()
        await svc.stop()
        await db.dispose()


def create_app() -> FastAPI:
    from app.api import (
        admin,
        app_logs,
        auth,
        catalog,
        downloads,
        events,
        guest,
        imports,
        insights,
        library,
        listen,
        medialib,
        mixes,
        playlists,
        plays,
        search,
        smart_shuffle,
        system,
        uploads,
        wave,
    )

    app = FastAPI(title="HomeMusic Hub", version="0.1.0", lifespan=lifespan, docs_url="/api/docs",
                  openapi_url="/api/openapi.json", redoc_url=None)
    for r in (auth.router, guest.router, search.router, catalog.router, downloads.router, listen.router, library.router, medialib.router,
              uploads.router, playlists.router, plays.router, mixes.router, wave.router, smart_shuffle.router, imports.router, events.router, system.router, admin.router,
              insights.router, app_logs.router):
        app.include_router(r)
    try:
        from app.api import assistant

        app.include_router(assistant.router)
    except ImportError:
        pass

    @app.middleware("http")
    async def log_app_logs(request: Request, call_next):
        # The phone's log upload is invisible without this: its failures are the reason it is silent.
        response = await call_next(request)
        if request.url.path.startswith("/api/app-logs"):
            log.info("app-logs %s %s -> %s", request.method, request.url.path, response.status_code)
        return response

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"detail": "Внутренняя ошибка сервера"}, status_code=500)

    static = get_settings().static_dir
    if (static / "index.html").is_file():
        if (static / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str):
            if path.startswith("api/"):
                return JSONResponse({"detail": "Не найдено"}, status_code=404)
            f = (static / path).resolve()
            if path and f.is_file() and static.resolve() in f.parents:
                headers = {"Cache-Control": "no-cache"} if f.name in ("sw.js", "manifest.webmanifest") else None
                return FileResponse(f, headers=headers)
            return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
