from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException

from app import db
from app.config import VERSION, Settings
from app.demo import DemoProvider
from app.desk import Desk, when
from app.desk_pages import NoStore, open_front_page
from app.desk_pages import api as orders_api
from app.desk_pages import router as desk_router
from app.desk_store import DeskStore
from app.domain.money import rupees
from app.errors import LabError
from app.hyperswitch import AdapterError
from app.hyperswitch_api import router as hyperswitch_router
from app.integration import IntegrationError, IntegrationService
from app.integration_api import router as integration_router
from app.provider import HttpProvider
from app.reviews import SignInNeeded, ask_to_sign_in
from app.reviews import router as reviews_router
from app.sender import Sender
from app.store import DEMO_STORE, REAL
from app.web import SmallFiles, asset

HERE = Path(__file__).parent
# How long a demo refund stays "On the way" before it is sent.
DEMO_WAIT = 4.0

log = logging.getLogger(__name__)

ERROR_TITLES = {
    400: "Bad request",
    403: "Not allowed",
    404: "Not found",
    409: "Something changed",
    503: "Unavailable",
}


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        store = None
        senders = []
        stop = threading.Event()
        application.state.integration = application.state.desk = None
        try:
            store = DeskStore(resolved.database)
            store.initialize()
            if resolved.provider_url:
                # One real store. Its people sign in, and refunds go to the provider.
                provider, kind, wait = HttpProvider(resolved.provider_url), REAL, 0.0
                store.save_main_store(resolved.store_name, resolved.store_email)
                application.state.integration = IntegrationService(store, provider)
            else:
                # Demo stores only. Nothing here can reach a real provider.
                provider, kind, wait = DemoProvider(store), DEMO_STORE, DEMO_WAIT
                application.state.integration = IntegrationService(store)
            application.state.desk = Desk(store, IntegrationService(store, provider, kind), wait)
            sender = Sender(store, provider, kind=kind)
            senders.append(threading.Thread(target=sender.run_forever, args=(stop,), daemon=True))
            senders[0].start()
        except (*db.ERRORS, OSError, ValueError):
            # /health still reports the database problem, and pages explain it,
            # instead of the process failing to start with no diagnosis.
            log.exception("could not open the database")
        yield
        stop.set()
        for thread in senders:
            thread.join(timeout=15)
        if store is not None:
            store.close()

    app = FastAPI(title="HISAAB", version=VERSION, lifespan=lifespan)
    app.state.settings = resolved

    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.trim_blocks = templates.env.lstrip_blocks = True
    templates.env.filters.update(rupees=rupees, when=when)
    templates.env.globals["asset"] = asset
    app.state.templates = templates

    def health_payload() -> tuple[dict[str, Any], int]:
        database = db.probe(resolved.database)
        if not database["writable"]:
            status = "error"
        elif database.get("journal_mode", "wal") != "wal":
            # Only SQLite has a journal mode.
            status = "degraded"
        else:
            status = "ok"
        payload = {
            "status": status,
            "service": "hisaab",
            "version": VERSION,
            "git_sha": resolved.git_sha,
            "database": database,
        }
        return payload, 503 if status == "error" else 200

    @app.get("/health")
    def health() -> JSONResponse:
        payload, status_code = health_payload()
        return JSONResponse(payload, status_code=status_code)

    @app.exception_handler(LabError)
    async def lab_error(request: Request, exc: LabError):
        if request.url.path.startswith("/v1/"):
            return JSONResponse(
                {"error": exc.message, "hint": exc.hint},
                status_code=exc.status_code,
            )
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "status": exc.status_code,
                "title": ERROR_TITLES.get(exc.status_code, "Something went wrong"),
                "message": exc.message,
                "hint": exc.hint,
            },
            status_code=exc.status_code,
        )

    @app.exception_handler(HTTPException)
    async def not_here(request: Request, exc: HTTPException):
        """A page for people who open a wrong address. Programs still get JSON."""
        if "text/html" not in request.headers.get("accept", ""):
            return await http_exception_handler(request, exc)
        return await lab_error(request, LabError(exc.status_code, "There is nothing at this address."))

    @app.exception_handler(AdapterError)
    async def adapter_error(request: Request, exc: AdapterError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(IntegrationError)
    async def integration_error(request: Request, exc: IntegrationError):
        return JSONResponse(
            {"error": exc.message},
            status_code=exc.status,
            headers=exc.headers or None,
        )

    async def database_busy(request: Request, exc: Exception):
        # Nothing was saved, so the caller can safely send the same request again.
        return JSONResponse(
            {"error": "the database is busy or unavailable, try again"},
            status_code=503,
            headers={"Retry-After": "1"},
        )

    app.add_exception_handler(SignInNeeded, ask_to_sign_in)
    for error in db.BUSY_ERRORS:
        app.add_exception_handler(error, database_busy)

    app.add_exception_handler(NoStore, open_front_page)
    # Text shrinks to about a quarter. Level 5 keeps that cheap on a tiny server.
    app.add_middleware(GZipMiddleware, minimum_size=600, compresslevel=5)
    app.mount("/static", SmallFiles(directory=HERE / "static"), name="static")
    app.include_router(desk_router)
    app.include_router(orders_api)
    app.include_router(integration_router)
    app.include_router(hyperswitch_router)
    app.include_router(reviews_router)
    return app


app = create_app()