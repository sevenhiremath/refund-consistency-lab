from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates

from app import db
from app.api import router as api_router
from app.config import VERSION, Settings
from app.domain.money import format_paise
from app.errors import LabError
from app.hyperswitch import AdapterError
from app.hyperswitch_api import router as hyperswitch_router
from app.integration import IntegrationError, IntegrationService
from app.integration_api import router as integration_router
from app.lab_service import LabService
from app.pages import router as pages_router
from app.provider import HttpProvider
from app.reviews import SignInNeeded, ask_to_sign_in
from app.reviews import router as reviews_router
from app.sender import Sender
from app.sim.store import LabStore

TEMPLATES_DIR = Path(__file__).parent / "templates"

ERROR_TITLES = {
    400: "Bad request",
    403: "Not allowed",
    404: "Not found",
    409: "The run moved on",
    503: "Unavailable",
}


def create_app(settings: Settings | None = None, fixtures_dir: Path | None = None) -> FastAPI:
    resolved = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        store = None
        worker = None
        stop = threading.Event()
        try:
            store = LabStore(resolved.database)
            store.initialize()
            application.state.lab = LabService(store, fixtures_dir, resolved.git_sha)
            provider = HttpProvider(resolved.provider_url) if resolved.provider_url else None
            application.state.integration = IntegrationService(store, provider)
            application.state.lab_error = None
            if provider is not None:
                worker = threading.Thread(
                    target=Sender(store, provider).run_forever, args=(stop,), daemon=True
                )
                worker.start()
        except (*db.ERRORS, OSError, ValueError) as exc:
            # /health still reports the database problem, and pages explain it,
            # instead of the process failing to start with no diagnosis.
            application.state.lab = None
            application.state.integration = None
            application.state.lab_error = "%s: %s" % (type(exc).__name__, exc)
        yield
        stop.set()
        if worker is not None:
            worker.join(timeout=15)
        if store is not None:
            store.close()

    app = FastAPI(title="Refund Consistency Lab", version=VERSION, lifespan=lifespan)
    app.state.settings = resolved

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["paise"] = format_paise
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
            "service": "refund-consistency-lab",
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
        if request.url.path.startswith("/api/"):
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

    app.include_router(pages_router)
    app.include_router(api_router)
    app.include_router(integration_router)
    app.include_router(hyperswitch_router)
    app.include_router(reviews_router)
    return app


app = create_app()