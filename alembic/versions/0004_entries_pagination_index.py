"""index entries for newest-first keyset pagination

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-30 09:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Serves both the ORDER BY (created_at, id) and the keyset predicate. The
    # old created_at-only index is a prefix of this one, so it is redundant
    # once this exists.
    op.create_index("ix_journal_entries_created_at_id", "journal_entries", ["created_at", "id"])
    op.drop_index("ix_journal_entries_created_at", table_name="journal_entries")


def downgrade() -> None:
    op.create_index("ix_journal_entries_created_at", "journal_entries", ["created_at"])
    op.drop_index("ix_journal_entries_created_at_id", table_name="journal_entries")
