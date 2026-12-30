"""Request ids, the per-request JSON log line, and the readiness probe."""

import json
import logging
import uuid
from collections.abc import Callable, Iterator
from typing import Any, NoReturn

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.db import get_session
from app.main import app as fastapi_app
from app.observability import JsonFormatter


def test_request_id_is_echoed_when_supplied(client: TestClient) -> None:
    response = client.get("/healthz", headers={"X-Request-ID": "client-supplied-42"})

    assert response.headers["x-request-id"] == "client-supplied-42"


def test_request_id_is_generated_when_missing(client: TestClient) -> None:
    first = client.get("/healthz").headers["x-request-id"]
    second = client.get("/healthz").headers["x-request-id"]

    uuid.UUID(first)
    assert first != second


def test_request_id_that_cannot_go_in_the_log_is_replaced(client: TestClient) -> None:
    response = client.get("/healthz", headers={"X-Request-ID": "a" * 200})

    generated = response.headers["x-request-id"]
    assert generated != "a" * 200
    uuid.UUID(generated)


def test_each_request_logs_one_json_line(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app.observability"):
        response = client.get("/healthz")

    records = [record for record in caplog.records if record.getMessage() == "request completed"]
    assert len(records) == 1
    line = json.loads(JsonFormatter().format(records[0]))

    assert line["message"] == "request completed"
    assert line["request_id"] == response.headers["x-request-id"]
    assert line["method"] == "GET"
    assert line["path"] == "/healthz"
    assert line["status"] == 200
    assert line["duration_ms"] >= 0


def test_readyz_answers_ok_when_the_database_answers(client: TestClient) -> None:
    response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


class BrokenSession:
    def execute(self, *args: object, **kwargs: object) -> NoReturn:
        raise OperationalError("SELECT 1", {}, ConnectionError("connection refused"))


def test_readyz_answers_503_when_the_database_is_unreachable(client: TestClient) -> None:
    def broken_session() -> Iterator[BrokenSession]:
        yield BrokenSession()

    original: Callable[..., Any] = fastapi_app.dependency_overrides[get_session]
    fastapi_app.dependency_overrides[get_session] = broken_session
    try:
        ready = client.get("/readyz")
        live = client.get("/healthz")
    finally:
        fastapi_app.dependency_overrides[get_session] = original

    assert ready.status_code == 503
    assert ready.json() == {"detail": "database is unreachable"}
    # Liveness never touches the database, so it stays green while readiness fails.
    assert live.status_code == 200
