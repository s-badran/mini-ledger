"""What happens when the connection or the lock is taken away mid-posting.

Idempotency only matters if a retry is both safe and possible after a failure:
each test breaks something, checks nothing was stored, and retries the same key
through the real service.
"""

import pytest
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.models import JournalEntry
from app.schemas import EntryCreate
from app.services import ledger
from tests.support import entry_body


def payload_for(chart: dict[str, str]) -> EntryCreate:
    return EntryCreate.model_validate(
        entry_body((chart["1000"], "debit", 5_000), (chart["4000"], "credit", 5_000))
    )


def entry_count(db_session: Session) -> int:
    return db_session.scalar(select(func.count()).select_from(JournalEntry)) or 0


def test_connection_lost_at_commit_writes_nothing_and_the_key_can_be_retried(
    session_factory: sessionmaker[Session], chart: dict[str, str], db_session: Session
) -> None:
    payload = payload_for(chart)

    with session_factory() as session:

        def cut_the_connection(active: Session) -> None:
            # COMMIT is next; the backend dies before it can answer.
            active.connection().execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

        event.listen(session, "before_commit", cut_the_connection)
        try:
            with pytest.raises(OperationalError):
                ledger.post_entry(session, payload, "lost-connection")
        finally:
            event.remove(session, "before_commit", cut_the_connection)

    assert entry_count(db_session) == 0

    with session_factory() as retry_session:
        result = ledger.post_entry(retry_session, payload, "lost-connection")

    assert not result.replayed
    assert entry_count(db_session) == 1


def test_lock_timeout_writes_nothing_and_the_key_can_be_retried(
    session_factory: sessionmaker[Session],
    chart: dict[str, str],
    db_session: Session,
    engine: Engine,
) -> None:
    payload = payload_for(chart)

    with engine.connect() as blocker:
        transaction = blocker.begin()
        blocker.execute(
            text("SELECT id FROM accounts WHERE id = :id FOR UPDATE"),
            {"id": chart["1000"]},
        )

        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(OperationalError, match="lock timeout"):
                ledger.post_entry(session, payload, "blocked")

        transaction.rollback()

    assert entry_count(db_session) == 0

    with session_factory() as retry_session:
        result = ledger.post_entry(retry_session, payload, "blocked")

    assert not result.replayed
    assert entry_count(db_session) == 1


def test_retry_after_a_lost_reply_replays_the_committed_entry(
    session_factory: sessionmaker[Session], chart: dict[str, str], db_session: Session
) -> None:
    payload = payload_for(chart)

    with session_factory() as session:

        def lose_the_reply(_: Session) -> None:
            # The COMMIT is on disk; the caller never hears about it.
            raise OperationalError("COMMIT", {}, ConnectionError("connection reset"))

        event.listen(session, "after_commit", lose_the_reply)
        try:
            with pytest.raises(OperationalError):
                ledger.post_entry(session, payload, "lost-reply")
        finally:
            event.remove(session, "after_commit", lose_the_reply)

    assert entry_count(db_session) == 1

    with session_factory() as retry_session:
        result = ledger.post_entry(retry_session, payload, "lost-reply")

    assert result.replayed
    assert entry_count(db_session) == 1
