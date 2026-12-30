from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import get_session
from app.observability import RequestLogMiddleware, configure_logging
from app.routers import accounts, entries, reports

SessionDep = Annotated[Session, Depends(get_session)]


def create_app() -> FastAPI:
    configure_logging()

    app = FastAPI(title="mini-ledger", version="0.1.0")
    app.add_middleware(RequestLogMiddleware)
    app.include_router(accounts.router)
    app.include_router(entries.router)
    app.include_router(reports.router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        # Deliberately does not touch the database. Liveness, not readiness.
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(session: SessionDep) -> dict[str, str]:
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="database is unreachable",
            ) from None
        return {"status": "ok"}

    return app


app = create_app()
