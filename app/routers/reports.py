from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db import get_session
from app.schemas import TrialBalanceRead, TrialBalanceRow
from app.services import ledger

router = APIRouter(tags=["reports"])

SessionDep = Annotated[Session, Depends(get_session)]


@router.get("/trial-balance", response_model=TrialBalanceRead)
def get_trial_balance(
    session: SessionDep,
    as_of: Annotated[date | None, Query(description="UTC day, inclusive")] = None,
) -> TrialBalanceRead:
    report = ledger.trial_balance(session, as_of)
    return TrialBalanceRead(
        as_of=report.as_of,
        accounts=[TrialBalanceRow.model_validate(row) for row in report.accounts],
        total_debits=report.total_debits,
        total_credits=report.total_credits,
    )
