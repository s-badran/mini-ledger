"""The trial balance is one snapshot of every account at once."""

from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.support import backdated_entry, entry_body


def get_report(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/trial-balance", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_trial_balance_totals_agree_with_hand_computed_fixtures(
    client: TestClient, chart: dict[str, str]
) -> None:
    postings = [
        entry_body((chart["1000"], "debit", 125_000), (chart["4000"], "credit", 125_000)),
        entry_body((chart["5000"], "debit", 40_000), (chart["1000"], "credit", 40_000)),
    ]
    for posting in postings:
        assert client.post("/entries", json=posting).status_code == 201

    report = get_report(client)

    assert report["as_of"] is None
    assert report["total_debits"] == report["total_credits"] == 165_000
    assert [row["code"] for row in report["accounts"]] == ["1000", "2000", "3000", "4000", "5000"]

    rows = {row["code"]: row for row in report["accounts"]}
    cash = rows["1000"]
    assert (cash["debits"], cash["credits"], cash["balance"]) == (125_000, 40_000, 85_000)
    assert cash["normal_side"] == "debit"
    assert rows["4000"]["balance"] == 125_000
    assert rows["4000"]["normal_side"] == "credit"
    assert rows["2000"]["balance"] == 0


def test_as_of_cuts_off_later_entries(
    client: TestClient, chart: dict[str, str], db_session: Session
) -> None:
    backdated_entry(
        db_session,
        when=datetime(2026, 1, 10, 12, 0, tzinfo=UTC),
        lines=((chart["1000"], "debit", 1_000), (chart["4000"], "credit", 1_000)),
    )
    backdated_entry(
        db_session,
        when=datetime(2026, 2, 10, 12, 0, tzinfo=UTC),
        lines=((chart["1000"], "debit", 2_000), (chart["4000"], "credit", 2_000)),
    )

    january = get_report(client, as_of="2026-01-31")

    assert january["as_of"] == "2026-01-31"
    assert january["total_debits"] == january["total_credits"] == 1_000
    assert get_report(client)["total_debits"] == 3_000


def test_empty_ledger_reports_every_account_at_zero(
    client: TestClient, chart: dict[str, str]
) -> None:
    report = get_report(client)

    assert report["total_debits"] == report["total_credits"] == 0
    assert len(report["accounts"]) == 5
    assert all(row["balance"] == 0 for row in report["accounts"])


def test_uncommitted_posting_is_invisible_to_the_report(
    client: TestClient, chart: dict[str, str], engine: Engine
) -> None:
    before = get_report(client)
    assert before["total_debits"] == 0

    with engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(
            text(
                "INSERT INTO journal_entries (id, description) VALUES "
                "('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'in flight')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO journal_lines (entry_id, position, account_id, side, amount) "
                "VALUES ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 0, :cash, 'debit', 5000), "
                "('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 1, :sales, 'credit', 5000)"
            ),
            {"cash": chart["1000"], "sales": chart["4000"]},
        )

        # The writer has not committed, so a READ COMMITTED read cannot see the
        # entry: neither its lines nor its totals appear in the report.
        assert get_report(client) == before

        transaction.commit()

    after = get_report(client)
    assert after["total_debits"] == after["total_credits"] == 5_000


def test_as_of_must_be_a_date(client: TestClient) -> None:
    assert client.get("/trial-balance", params={"as_of": "yesterday"}).status_code == 422
