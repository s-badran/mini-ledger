import base64
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import ColumnElement, func, select, true, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models import Account, AccountType, JournalEntry, JournalLine, Side
from app.schemas import EntryCreate


class LedgerError(Exception):
    """Domain failure. The router decides which status code that becomes."""


class UnbalancedEntry(LedgerError):
    def __init__(self, debits: int, credits: int) -> None:
        self.debits = debits
        self.credits = credits
        super().__init__(f"entry does not balance: debits {debits}, credits {credits}")


class UnknownAccount(LedgerError):
    def __init__(self, account_id: uuid.UUID) -> None:
        self.account_id = account_id
        super().__init__(f"account {account_id} does not exist")


class IdempotencyConflict(LedgerError):
    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"idempotency key {key!r} was already used for a different payload")


class InvalidCursor(LedgerError):
    def __init__(self, cursor: str) -> None:
        self.cursor = cursor
        super().__init__(f"cursor {cursor!r} is not a cursor this API issued")


@dataclass(frozen=True)
class PostingResult:
    entry: JournalEntry
    replayed: bool


@dataclass(frozen=True)
class EntryPage:
    entries: list[JournalEntry]
    next_cursor: str | None


@dataclass(frozen=True)
class AccountTotals:
    account_id: uuid.UUID
    code: str
    name: str
    type: AccountType
    debits: int
    credits: int
    balance: int
    normal_side: Side


@dataclass(frozen=True)
class TrialBalance:
    as_of: date | None
    accounts: list[AccountTotals]
    total_debits: int
    total_credits: int


@dataclass(frozen=True)
class Balance:
    debits: int
    credits: int
    balance: int
    normal_side: Side


def _fingerprint(payload: EntryCreate) -> str:
    # Serialising the parsed model rather than hashing the raw body means a
    # client can reorder JSON keys without tripping the conflict check. Line
    # order still counts, because the list is part of the payload.
    return hashlib.sha256(payload.model_dump_json().encode()).hexdigest()


def _find_by_key(session: Session, key: str) -> JournalEntry | None:
    return session.scalars(
        select(JournalEntry)
        .options(selectinload(JournalEntry.lines))
        .where(JournalEntry.idempotency_key == key)
    ).one_or_none()


def _replay(existing: JournalEntry, fingerprint: str, key: str) -> PostingResult:
    if existing.request_fingerprint != fingerprint:
        raise IdempotencyConflict(key)
    return PostingResult(entry=existing, replayed=True)


def post_entry(
    session: Session,
    payload: EntryCreate,
    idempotency_key: str | None = None,
) -> PostingResult:
    debits = sum(line.amount for line in payload.lines if line.side is Side.debit)
    credits = sum(line.amount for line in payload.lines if line.side is Side.credit)
    if debits != credits:
        raise UnbalancedEntry(debits, credits)

    fingerprint = _fingerprint(payload)

    if idempotency_key is not None:
        # Cheap path first, no locks: most retries arrive long after the
        # original request committed.
        existing = _find_by_key(session, idempotency_key)
        if existing is not None:
            return _replay(existing, fingerprint, idempotency_key)

    # Lock every account the entry touches before writing anything, always in
    # id order. Two postings that hit the same pair of accounts in opposite
    # order would otherwise deadlock each other inside Postgres, and sorted
    # acquisition makes that impossible rather than unlikely.
    account_ids = sorted({line.account_id for line in payload.lines})
    locked = session.scalars(
        select(Account).where(Account.id.in_(account_ids)).order_by(Account.id).with_for_update()
    ).all()
    missing = set(account_ids) - {account.id for account in locked}
    if missing:
        raise UnknownAccount(min(missing))

    entry = JournalEntry(
        description=payload.description,
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint if idempotency_key is not None else None,
    )
    entry.lines = [
        JournalLine(
            position=position,
            account_id=line.account_id,
            side=line.side,
            amount=line.amount,
        )
        for position, line in enumerate(payload.lines)
    ]
    session.add(entry)

    try:
        session.flush()
    except IntegrityError:
        # Same key, two requests in flight: the loser blocks on the unique
        # index until the winner commits, then lands here. Everything in this
        # transaction is discarded and the winner's entry is the answer.
        session.rollback()
        if idempotency_key is None:
            raise
        existing = _find_by_key(session, idempotency_key)
        if existing is None:
            raise
        return _replay(existing, fingerprint, idempotency_key)

    session.refresh(entry)
    session.commit()
    return PostingResult(entry=entry, replayed=False)


def _day_after(day: date) -> datetime:
    # Balances are whole-day things. "as_of 2026-03-31" means everything that
    # hit the ledger before 2026-04-01T00:00Z, in UTC because created_at is.
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=UTC)


def account_balance(session: Session, account: Account, as_of: date | None = None) -> Balance:
    totals = (
        select(
            func.coalesce(func.sum(JournalLine.amount).filter(JournalLine.side == Side.debit), 0),
            func.coalesce(func.sum(JournalLine.amount).filter(JournalLine.side == Side.credit), 0),
        )
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalLine.account_id == account.id)
    )
    if as_of is not None:
        totals = totals.where(JournalEntry.created_at < _day_after(as_of))

    debits, credits = session.execute(totals).one()
    normal = account.type.normal_side
    signed = int(debits) - int(credits) if normal is Side.debit else int(credits) - int(debits)
    return Balance(
        debits=int(debits),
        credits=int(credits),
        balance=signed,
        normal_side=normal,
    )


def _encode_cursor(created_at: datetime, entry_id: uuid.UUID) -> str:
    # Opaque to clients, not secret: the key of the last row on the page.
    raw = json.dumps({"created_at": created_at.isoformat(), "id": str(entry_id)}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        created_at = datetime.fromisoformat(payload["created_at"])
        entry_id = uuid.UUID(payload["id"])
    except (ValueError, KeyError, TypeError) as exc:
        # binascii.Error is a ValueError; malformed JSON and bad UUIDs land
        # here too. They all mean the same thing: not a cursor we issued.
        raise InvalidCursor(cursor) from exc
    if created_at.tzinfo is None:
        raise InvalidCursor(cursor)
    return created_at, entry_id


def list_entries(session: Session, limit: int, cursor: str | None = None) -> EntryPage:
    statement = (
        select(JournalEntry)
        .options(selectinload(JournalEntry.lines))
        .order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        created_at, entry_id = _decode_cursor(cursor)
        # Keyset, not OFFSET: the comparison is a row-value check against the
        # composite index, so a page never shifts when rows are inserted.
        statement = statement.where(
            tuple_(JournalEntry.created_at, JournalEntry.id) < (created_at, entry_id)
        )

    # session.scalars(): execute a statement and return the results as scalars.
    rows = list(session.scalars(statement))
    has_more = len(rows) > limit
    entries = rows[:limit]
    next_cursor = _encode_cursor(entries[-1].created_at, entries[-1].id) if has_more else None
    return EntryPage(entries=entries, next_cursor=next_cursor)


def trial_balance(session: Session, as_of: date | None = None) -> TrialBalance:
    # One statement, one snapshot: the rows and the grand totals come from the
    # same read, so a concurrent commit cannot land halfway through the report.
    cutoff = _day_after(as_of) if as_of is not None else None
    in_window: ColumnElement[bool] = (
        JournalEntry.created_at < cutoff if cutoff is not None else true()
    )

    statement = (
        select(
            Account.id,
            Account.code,
            Account.name,
            Account.type,
            func.coalesce(
                func.sum(JournalLine.amount).filter(JournalLine.side == Side.debit, in_window),
                0,
            ).label("debits"),
            func.coalesce(
                func.sum(JournalLine.amount).filter(JournalLine.side == Side.credit, in_window),
                0,
            ).label("credits"),
        )
        .select_from(Account)
        # LEFT JOIN keeps accounts with no postings in the report, with zeros.
        .outerjoin(JournalLine, JournalLine.account_id == Account.id)
        .outerjoin(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .group_by(Account.id, Account.code, Account.name, Account.type)
        .order_by(Account.code)
    )

    accounts: list[AccountTotals] = []
    for row in session.execute(statement):
        account_id, code, name, account_type, debits, credits = row
        normal = account_type.normal_side
        signed = int(debits) - int(credits) if normal is Side.debit else int(credits) - int(debits)
        accounts.append(
            AccountTotals(
                account_id=account_id,
                code=code,
                name=name,
                type=account_type,
                debits=int(debits),
                credits=int(credits),
                balance=signed,
                normal_side=normal,
            )
        )

    return TrialBalance(
        as_of=as_of,
        accounts=accounts,
        total_debits=sum(account.debits for account in accounts),
        total_credits=sum(account.credits for account in accounts),
    )
