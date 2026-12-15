"""WoW Squad : le QG de la bande sur WoW: Forever (progression, fil d'activité, récap hebdo).

Lancement : `python -m app` (voir railway.json). Le worker tourne dans le même process que le site.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool

from .blizzard import make_http
from .config import settings
from . import photos
from .db import SessionLocal, init_db
from .web import automatic_account_sync, is_authenticated, render, router
from .worker import Worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
OPEN_PATHS = ("/connexion", "/static/", "/healthz")
OAUTH_PATHS = {"/auth/battlenet", "/auth/callback"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    with SessionLocal() as db:
        photos.refresh(db)
    async with make_http() as http:
        worker = Worker(settings, http)
        app.state.worker = worker
        task = asyncio.create_task(worker.run_forever())
        try:
            yield
        finally:
            task.cancel()


app = FastAPI(title="WoW Squad", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(router)


@app.middleware("http")
async def guard(request: Request, call_next):
    started = perf_counter()
    path = request.url.path
    if not is_authenticated(request) and path not in OAUTH_PATHS and not path.startswith(OPEN_PATHS):
        destination = path
        repere = request.query_params.get("repere")
        if repere and path in {"/", "/carte"}:
            destination += f"?repere={quote(repere, safe='')}"
            if path == "/":
                destination += "#carte"
        return RedirectResponse(f"/connexion?suite={quote(destination)}", status_code=303)
    if request.method == "GET" and path in {"/", "/compte"}:
        automatic_redirect = await run_in_threadpool(automatic_account_sync, request, queue_sync=False)
        sync_account_id = getattr(request.state, "sync_account_id", None)
        if sync_account_id is not None:
            request.app.state.worker.trigger_account_sync(sync_account_id)
        if automatic_redirect is not None:
            return automatic_redirect
    response = await call_next(request)
    if path.startswith("/static/") and response.status_code == 200:
        ttl = "public, max-age=31536000, immutable" if request.query_params.get("v") else "public, max-age=86400"
        response.headers.setdefault("Cache-Control", ttl)
    duration = (perf_counter() - started) * 1000
    response.headers["Server-Timing"] = f"app;dur={duration:.1f}"
    if duration >= 500:
        logging.getLogger(__name__).info("Slow HTTP %s %s %.0fms", request.method, path, duration)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)

# Ajouté après `guard` pour l'envelopper : la session est donc disponible dans `guard`.
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="squad",
                   max_age=60 * 60 * 24 * 60, same_site="lax", https_only=settings.public_url.startswith("https"))


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    titles = {404: "Page introuvable", 400: "Requête invalide", 405: "Action impossible"}
    defaults = {404: "Cette page n'existe pas (ou plus).", 405: "Cette adresse ne s'utilise pas comme ça."}
    message = exc.detail if exc.detail not in ("Not Found", "Method Not Allowed") else defaults[exc.status_code]
    return render(request, "error.html", status_code=exc.status_code,
                  code=exc.status_code, title=titles.get(exc.status_code, "Oups"), message=message)
