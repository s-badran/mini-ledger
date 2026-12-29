"""enforce balanced entries in the database

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-29 09:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The service already refuses an unbalanced entry before touching the
    # database. This is for the writers that never call the service: psql, a
    # data import, the endpoint somebody adds next year.
    op.execute(
        """
        CREATE FUNCTION check_entry_balanced() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            line_count integer;
            debit_total numeric;
            credit_total numeric;
        BEGIN
            SELECT count(*),
                   COALESCE(sum(amount) FILTER (WHERE side = 'debit'), 0),
                   COALESCE(sum(amount) FILTER (WHERE side = 'credit'), 0)
            INTO line_count, debit_total, credit_total
            FROM journal_lines
            WHERE entry_id = NEW.entry_id;

            IF line_count < 2 THEN
                RAISE EXCEPTION 'entry % has % lines, at least 2 are required',
                    NEW.entry_id, line_count
                    USING ERRCODE = 'check_violation';
            END IF;

            IF debit_total <> credit_total THEN
                RAISE EXCEPTION 'entry % does not balance: debits %, credits %',
                    NEW.entry_id, debit_total, credit_total
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NULL;
        END
        $$;
        """
    )
    # Deferred: the lines of an entry arrive one INSERT at a time, so the totals
    # are only meaningful at COMMIT, when the whole entry is in the table.
    # FOR EACH ROW means the check runs once per line; with a handful of lines
    # per entry that is cheaper than maintaining a running total.
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER journal_lines_balanced
        AFTER INSERT ON journal_lines
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION check_entry_balanced();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER journal_lines_balanced ON journal_lines")
    op.execute("DROP FUNCTION check_entry_balanced()")
