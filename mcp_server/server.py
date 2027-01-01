import json
import uuid
from datetime import date
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app import schemas
from app.db import SessionLocal
from app.models import Account, JournalEntry
from app.services import ledger


def _balance_read(
    session: Session,
    account_id: uuid.UUID,
    as_of: date | None = None,
) -> schemas.BalanceRead | None:
    account = session.get(Account, account_id)
    if account is None:
        return None

    balance = ledger.account_balance(session, account, as_of)
    return schemas.BalanceRead(
        account_id=account.id,
        as_of=as_of,
        debits=balance.debits,
        credits=balance.credits,
        balance=balance.balance,
        normal_side=balance.normal_side,
    )


def create_server(session_factory: sessionmaker[Session] = SessionLocal) -> MCPServer:
    server = MCPServer(
        "mini-ledger",
        instructions=(
            "Amounts are integers in minor units. Call list_accounts before posting. "
            "Always pass an idempotency_key to post_entry when a retry is possible."
        ),
    )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def list_accounts() -> list[schemas.AccountRead]:
        """List every account in the chart, ordered by code."""
        with session_factory() as session:
            accounts = session.scalars(select(Account).order_by(Account.code)).all()
            return [schemas.AccountRead.model_validate(account) for account in accounts]

    @server.resource("ledger://accounts")
    def accounts_resource() -> str:
        """The chart of accounts as JSON."""
        with session_factory() as session:
            accounts = session.scalars(select(Account).order_by(Account.code)).all()
            account_data = [
                schemas.AccountRead.model_validate(account).model_dump(mode="json")
                for account in accounts
            ]
            return json.dumps(account_data)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def get_balance(
        account_id: uuid.UUID,
        as_of: date | None = None,
    ) -> schemas.BalanceRead:
        """Get an account's balance, optionally through an inclusive UTC date."""
        with session_factory() as session:
            result = _balance_read(session, account_id, as_of)
            if result is None:
                raise ToolError("no such account")
            return result

    @server.resource("ledger://accounts/{account_id}/balance")
    def account_balance_resource(account_id: uuid.UUID) -> str:
        """Current balance of one account, as JSON."""
        with session_factory() as session:
            result = _balance_read(session, account_id)
            if result is None:
                raise ResourceNotFoundError("no such account")
            return result.model_dump_json()

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def get_entry(entry_id: uuid.UUID) -> schemas.EntryRead:
        """Get one journal entry by ID, including its lines."""
        with session_factory() as session:
            entry = session.get(
                JournalEntry,
                entry_id,
                options=[selectinload(JournalEntry.lines)],
            )
            if entry is None:
                raise ToolError("no such entry")
            return schemas.EntryRead.model_validate(entry)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def list_entries(
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Field(max_length=512)] = None,
    ) -> schemas.EntryPageRead:
        """List journal entries newest first; pass next_cursor to fetch the next page."""
        with session_factory() as session:
            try:
                page = ledger.list_entries(session, limit=limit, cursor=cursor)
            except ledger.InvalidCursor as exc:
                raise ToolError(str(exc)) from exc

            return schemas.EntryPageRead(
                items=[schemas.EntryRead.model_validate(entry) for entry in page.entries],
                next_cursor=page.next_cursor,
            )

    @server.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    def post_entry(
        lines: list[schemas.LineIn],
        description: str | None = None,
        idempotency_key: Annotated[str | None, Field(min_length=1, max_length=255)] = None,
    ) -> schemas.EntryRead:
        """Post a balanced entry using positive amounts in minor currency units.

        Pass the same idempotency_key when retrying an uncertain call; a matching
        retry returns the original entry. Reusing the key with a different payload
        is an error.
        """
        payload = schemas.EntryCreate(description=description, lines=lines)
        with session_factory() as session:
            try:
                result = ledger.post_entry(session, payload, idempotency_key)
            except ledger.LedgerError as exc:
                raise ToolError(str(exc)) from exc
            return schemas.EntryRead.model_validate(result.entry)

    @server.prompt()
    def close_the_month(month: str) -> str:
        """Prepare a read-only month-end checklist for a YYYY-MM month."""
        return (
            f"Prepare a read-only month-end summary for {month} (YYYY-MM). "
            "Call list_accounts first. Determine the month's final calendar date, "
            "then call get_balance for each account with that date as as_of. "
            "Summarize balances and any notable points. Do not post or change entries."
        )

    return server


mcp = create_server()
