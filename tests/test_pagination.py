"""GET /entries pages newest first with an opaque cursor."""

from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.support import backdated_entry


def get_page(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/entries", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def backdate(db_session: Session, chart: dict[str, str], when: datetime, amount: int = 100) -> str:
    entry = backdated_entry(
        db_session,
        when=when,
        lines=(
            (chart["1000"], "debit", amount),
            (chart["4000"], "credit", amount),
        ),
    )
    return str(entry.id)


def test_pages_through_entries_newest_first(
    client: TestClient, chart: dict[str, str], db_session: Session
) -> None:
    ids = [
        backdate(db_session, chart, datetime(2026, 1, day, 12, 0, tzinfo=UTC)) for day in (1, 2, 3)
    ]

    first = get_page(client, limit=2)
    assert [item["id"] for item in first["items"]] == [ids[2], ids[1]]
    assert first["next_cursor"] is not None
    # Lines come along with each entry, not as a second request per row.
    assert len(first["items"][0]["lines"]) == 2

    second = get_page(client, limit=2, cursor=first["next_cursor"])
    assert [item["id"] for item in second["items"]] == [ids[0]]
    assert second["next_cursor"] is None


def test_identical_timestamps_page_without_gaps_or_repeats(
    client: TestClient, chart: dict[str, str], db_session: Session
) -> None:
    when = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    expected = {backdate(db_session, chart, when) for _ in range(5)}

    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 2}
        if cursor is not None:
            params["cursor"] = cursor
        page = get_page(client, **params)
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert len(seen) == 5
    assert set(seen) == expected


def test_empty_ledger_returns_an_empty_page(client: TestClient) -> None:
    assert get_page(client) == {"items": [], "next_cursor": None}


def test_limit_is_bounded(client: TestClient) -> None:
    assert client.get("/entries", params={"limit": 0}).status_code == 422
    assert client.get("/entries", params={"limit": 101}).status_code == 422
    assert client.get("/entries").status_code == 200


def test_malformed_cursor_is_rejected(client: TestClient) -> None:
    for cursor in (
        "not-a-cursor",
        "e30",  # base64 of "{}"
        "eyJpZCI6ICJub3QtYS11dWlkIn0",  # {"id": "not-a-uuid"}
    ):
        response = client.get("/entries", params={"cursor": cursor})
        assert response.status_code == 422, cursor
        assert "not a cursor this API issued" in response.json()["detail"]
