"""Exercise the reservation SQL and its unique constraints without external services."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

import pymysql
import pytest

from app.models.rpa import DispatchAttempt
from app.repositories.rpa_dispatch import DispatchConflict, DispatchStore


class LocalCursor(sqlite3.Cursor):
    def execute(self, sql, params=()):
        sql = sql.split("INDEX idx_dispatch_task")[0].split(" CHARACTER SET")[0].rstrip()
        if sql.endswith(","):
            sql = sql[:-1] + ")"
        try:
            return super().execute(sql.replace("%s", "?"), tuple(
                value.isoformat() if isinstance(value, datetime) else value for value in params
            ))
        except sqlite3.IntegrityError as error:
            raise pymysql.IntegrityError(1062, "duplicate key") from error


class LocalDatabase(sqlite3.Connection):
    @contextmanager
    def cursor(self):
        cursor = super().cursor(factory=LocalCursor)
        try:
            yield cursor
        finally:
            cursor.close()


@pytest.fixture
def database():
    db = sqlite3.connect(":memory:", factory=LocalDatabase)
    db.row_factory = sqlite3.Row
    with db.cursor() as cursor:
        DispatchStore.ensure_schema(cursor)
    yield db
    db.close()


def attempt(account):
    return DispatchAttempt(account_name=account, idempotent_uuid=str(uuid4()),
                           submitted_at=datetime.now(timezone.utc))


def test_restart_keeps_pending_task_and_account_reserved(database):
    first = attempt("a")
    store = DispatchStore(lambda: database)
    store.claim("task-1", "owner")
    assert store.reserve("task-1", "owner", first)
    first.job_uuid = "job-1"
    store.record(first)
    restarted = DispatchStore(lambda: database)
    with pytest.raises(DispatchConflict):
        restarted.claim("task-1", "other")
    restarted.claim("task-2", "other")
    assert not restarted.reserve("task-2", "other", attempt("a"))
    with pytest.raises(DispatchConflict):
        restarted.release("task-1", "other")
    row = database.execute("SELECT attempt_json FROM rpa_dispatch_attempts").fetchone()
    assert DispatchAttempt.model_validate_json(row[0]) == first


def test_guard_survives_failed_transfer_and_robot_cooldown(database):
    store = DispatchStore(lambda: database)
    first, busy, second = attempt("a"), attempt("b"), attempt("c")
    store.claim("task-1", "owner")
    assert store.reserve("task-1", "owner", first)
    store.claim("task-2", "other")
    store.claim("task-3", "third")
    assert store.reserve("task-2", "other", busy)
    first.completed_at = datetime.now(timezone.utc)
    first.status = "cancel"
    store.record(first, cooldown=True)
    assert not store.reserve("task-1", "owner", attempt("b"))
    assert not store.reserve("task-3", "third", attempt("a"))
    assert store.reserve("task-1", "owner", second)
    with pytest.raises(DispatchConflict):
        store.claim("task-1", "other")
    second.completed_at = datetime.now(timezone.utc)
    second.status = "finish"
    store.record(second)
    store.release("task-1", "owner")
    assert store.reserve("task-3", "third", attempt("c"))


def test_late_callback_only_attaches_evidence_to_its_own_attempt(database):
    store = DispatchStore(lambda: database)
    first = attempt("a")
    store.claim("task-1", "owner")
    assert store.reserve("task-1", "owner", first)
    first.job_uuid = "old"
    first.status = "cancel"
    first.completed_at = datetime.now(timezone.utc)
    store.record(first)
    second = attempt("b")
    assert store.reserve("task-1", "owner", second)
    assert store.record_callback("old", "stopped")
    assert not store.record_callback("unknown", "finish")
    rows = database.execute("SELECT callback_status,job_uuid FROM rpa_dispatch_attempts ORDER BY rowid")
    assert [tuple(row) for row in rows] == [("stopped", "old"), (None, None)]


def test_guard_during_wait_and_persistence_and_after_storage_failure(database, monkeypatch):
    import httpx
    from app.services.rpa_verification import YindaoRpaClient

    store = DispatchStore(lambda: database)
    client = YindaoRpaClient("https://test.invalid", "key", "secret", "robot",
                             account_names=("test@tenant",), store=store)
    events = []

    def response(url, **data):
        return httpx.Response(200, json={"success": True, "data": data},
                              request=httpx.Request("POST", url))

    def fake_post(url, **kwargs):
        if url.endswith("/client/list"):
            with pytest.raises(DispatchConflict):
                store.claim("task", "duplicate-before-submit")
            events.append("list")
            return httpx.Response(200, json={"success": True, "data": [
                {"robotClientName": "test@tenant", "status": "idle"},
            ]}, request=httpx.Request("POST", url))
        if url.endswith("/job/start"):
            assert kwargs["json"]["accountName"] == "test@tenant"
            events.append("start")
            return response(url, jobUuid="job")
        if url.endswith("/job/query"):
            return response(url, jobUuid="job", status="finish",
                            result=[{"name": "verify_status", "value": "AUTHENTIC"}])
        pytest.fail(url)

    def save(result):
        with pytest.raises(DispatchConflict):
            store.claim("task", "duplicate-before-save")
        events.append("persist")
        raise OSError("review store failed")

    monkeypatch.setattr(httpx, "get", lambda url, **kw: response(url, accessToken="fake"))
    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(OSError):
        client.verify("123", "store", task_id="task", persist=save)
    with pytest.raises(DispatchConflict):
        client.verify("123", "store", task_id="task")
    assert events == ["list", "start", "persist"]
    row = database.execute("SELECT attempt_json FROM rpa_dispatch_attempts").fetchone()
    assert "test@tenant" not in row[0]


@pytest.mark.parametrize("mode", ["expired", "lost-terminal"])
def test_reservation_deadline_and_terminal_write_failure(database, monkeypatch, mode):
    import time

    import httpx
    from app.services.rpa_verification import YindaoRpaClient

    store = DispatchStore(lambda: database)
    client = YindaoRpaClient("https://test.invalid", "key", "secret", "robot",
                             account_names=("test@tenant",), store=store)
    clock = [1.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    reserve = store.reserve
    record = store.record
    jobs = []

    def slow_reserve(*args):
        reserved = reserve(*args)
        if mode == "expired":
            clock[0] += 601
        return reserved

    def save(attempt, **kwargs):
        if attempt.completed_at:
            raise OSError("attempt store failed")
        record(attempt, **kwargs)

    def reply(url, data):
        return httpx.Response(200, json={"success": True, "data": data}, request=httpx.Request("POST", url))

    def post(url, **kwargs):
        if url.endswith("/client/list"):
            return reply(url, [{"robotClientName": "test@tenant", "status": "idle"}])
        if url.endswith("/job/start"):
            jobs.append("start")
            return reply(url, {"jobUuid": "job"})
        if url.endswith("/job/query"):
            return reply(url, {"jobUuid": "job", "status": "finish",
                               "result": [{"name": "verify_status", "value": "AUTHENTIC"}]})
        pytest.fail(url)

    monkeypatch.setattr(store, "reserve", slow_reserve)
    monkeypatch.setattr(store, "record", save)
    monkeypatch.setattr(httpx, "get", lambda url, **kw: reply(url, {"accessToken": "fake"}))
    monkeypatch.setattr(httpx, "post", post)
    result = client.verify("123", "store", task_id="task")
    assert result.status == "ERROR"
    if mode == "expired":
        assert not jobs and not result.attempts
        assert not database.execute("SELECT * FROM rpa_dispatch_attempts").fetchall()
        store.claim("task", "next")
    else:
        assert jobs == ["start"] and result.attempts == 1
        with pytest.raises(DispatchConflict):
            store.claim("task", "next")
