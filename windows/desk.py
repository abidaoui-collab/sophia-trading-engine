"""Local Linux container entry point. Never imports or configures the Railway application."""

import fcntl
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from contextlib import asynccontextmanager, contextmanager, closing
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from app.alignment import AlignedPilot
from app.dashboard import dashboard_router, quote
from app.futures import PERP
from . import market

DATA = Path("/data")
DB = "local-paper.sqlite3"


@contextmanager
def exclusive(root):
    with (root / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another desktop writer owns this volume") from None
        yield


def initialize(root):
    path = root / DB
    # An existing unmarked database is never upgraded/adopted. This marker is
    # part of the SQLite backup, not a flag carried outside the ledger.
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("pragma application_id").fetchone()[0] != 0x53504844:
                raise RuntimeError("Unknown database: refusing to import or execute it")
    else:
        with closing(sqlite3.connect(path)) as db:
            db.execute("pragma application_id=1397770308")
    for role, key in [
        ("operator", "SOPHIA_PILOT_OPERATOR_TOKEN"),
        ("viewer", "SOPHIA_JOURNAL_API_TOKEN"),
    ]:
        target = root / (role + ".key")
        if not target.exists():
            value = secrets.token_urlsafe(48)
            with os.fdopen(
                os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as out:
                out.write(value)
        token = target.read_text().strip()
        if len(token) < 32:
            raise RuntimeError("Invalid local login file")
        os.environ[key] = token


class DesktopPilot(AlignedPilot):
    def _source(self, name):
        if name != PERP:
            raise ValueError(
                "Desktop book is perpetual only; refusing foreign active plan"
            )
        super()._source(name)


def application(root=DATA, pilot_factory=DesktopPilot):
    pilot = None

    @asynccontextmanager
    async def life(_):
        nonlocal pilot
        if os.getenv(
            "SOPHIA_REAL_ORDERS_ENABLED", "false"
        ).lower() != "false" or os.getenv("SOPHIA_DATABASE_URL"):
            raise RuntimeError(
                "Desktop only: remote databases and real orders are forbidden"
            )
        os.umask(0o077)
        with exclusive(root):
            initialize(root)
            pilot = pilot_factory(
                str(root / DB),
                "local_paper",
                rows=lambda: market.public_json(market.KLINES),
                runner=market.runner,
            )
            thread = threading.Thread(target=pilot.run, daemon=True)
            thread.start()
            try:
                yield
            finally:
                pilot.stop()
                thread.join()
                if pilot.engine:
                    pilot.engine.close()
                pilot = None

    api = FastAPI(lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    api.include_router(dashboard_router(lambda: pilot))

    @api.get("/")
    def index():
        return RedirectResponse("/dashboard")

    @api.get("/health")
    def health():
        # Liveness is not a price feed guarantee. No market observations,
        # account balances, trade details or tokens in this unauthenticated route.
        ready = False
        if pilot is not None:
            with pilot.lock:
                ready = pilot.source == PERP and quote(pilot, pilot.clock()) is not None
                state = pilot.state["state"]
                detail = pilot.state.get("migration")
        else:
            state, detail = "STARTING", None
        return dict(
            scope="standalone-local",
            paper_only=True,
            real_orders_enabled=False,
            state=state,
            market_ready=ready,
            instrument=PERP,
            detail=detail,
        )

    return api


app = application()
