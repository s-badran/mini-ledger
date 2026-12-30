import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.orm import Session, selectinload

from app.db import get_session
from app.models import JournalEntry
from app.schemas import EntryCreate, EntryPageRead, EntryRead
from app.services import ledger

router = APIRouter(prefix="/entries", tags=["entries"])

SessionDep = Annotated[Session, Depends(get_session)]

# 255 matches the column width; anything longer would be a client bug worth
# rejecting rather than quietly truncating. Empty is a bug too.
IdempotencyKey = Annotated[
    str | None, Header(alias="Idempotency-Key", min_length=1, max_length=255)
]


@router.post("", response_model=EntryRead, status_code=status.HTTP_201_CREATED)
def create_entry(
    payload: EntryCreate,
    session: SessionDep,
    response: Response,
    idempotency_key: IdempotencyKey = None,
) -> JournalEntry:
    try:
        result = ledger.post_entry(session, payload, idempotency_key)
    except ledger.IdempotencyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ledger.LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    if result.replayed:
        # The client sent a key it already used. Same entry, nothing new written.
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replay"] = "true"
    return result.entry


@router.get("", response_model=EntryPageRead)
def list_entries(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> EntryPageRead:
    try:
        page = ledger.list_entries(session, limit=limit, cursor=cursor)
    except ledger.InvalidCursor as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    return EntryPageRead(
        items=[EntryRead.model_validate(entry) for entry in page.entries],
        next_cursor=page.next_cursor,
    )


@router.get("/{entry_id}", response_model=EntryRead)
def get_entry(entry_id: uuid.UUID, session: SessionDep) -> JournalEntry:
    entry = session.get(JournalEntry, entry_id, options=[selectinload(JournalEntry.lines)])
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such entry")
    return entry
