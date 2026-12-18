"""Keep the task guard and the robot reservation across workers and restarts."""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pymysql

from app.models.rpa import DispatchAttempt


def _account_key(account: str) -> str:
    return sha256(account.casefold().encode("utf-8")).hexdigest()


class DispatchConflict(RuntimeError):
    """The same review already has a dispatch that must be reconciled."""


class DispatchStore:
    def __init__(self, connect: Callable):
        self._connect = connect

    @staticmethod
    def ensure_schema(cursor):
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rpa_dispatch_attempts (
                idempotent_uuid CHAR(36) PRIMARY KEY,
                task_id VARCHAR(128) NOT NULL,
                job_uuid VARCHAR(128) UNIQUE,
                callback_status VARCHAR(32),
                reserved_account VARCHAR(128) UNIQUE,
                reserved_until DATETIME(6),
                attempt_json JSON NOT NULL,
                INDEX idx_dispatch_task (task_id)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rpa_dispatch_claims (
                task_id VARCHAR(128) PRIMARY KEY,
                owner_uuid CHAR(36) NOT NULL,
                expires_at DATETIME(6)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)

    def claim(self, task_id: str, owner: str) -> None:
        """Only a waiter that never dispatched may expire without reconciliation."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self._connect() as db:
            with db.cursor() as cur:
                cur.execute("DELETE FROM rpa_dispatch_claims WHERE task_id=%s AND expires_at<=%s", (task_id, now))
                db.commit()
                try:
                    cur.execute(
                        "INSERT INTO rpa_dispatch_claims (task_id, owner_uuid, expires_at) VALUES (%s,%s,%s)",
                        (task_id, owner, now + timedelta(minutes=15)),
                    )
                except pymysql.IntegrityError as exc:
                    db.rollback()
                    if exc.args[0] != 1062:
                        raise
                    raise DispatchConflict("已有未完成的验真任务，禁止重复派发") from exc
            db.commit()

    def reserve(self, task_id: str, owner: str, attempt: DispatchAttempt) -> bool:
        """Reserve the robot and persist the exact intent before starting a job."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        account = _account_key(attempt.account_name)
        with self._connect() as db:
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE rpa_dispatch_attempts SET reserved_account=NULL "
                    "WHERE reserved_account=%s AND reserved_until<=%s", (account, now),
                )
                # Release the missing-key InnoDB gap lock before concurrent INSERTs.
                db.commit()
                cur.execute(
                    "UPDATE rpa_dispatch_claims SET expires_at=NULL WHERE task_id=%s AND owner_uuid=%s",
                    (task_id, owner),
                )
                cur.execute("SELECT owner_uuid FROM rpa_dispatch_claims WHERE task_id=%s", (task_id,))
                row = cur.fetchone()
                if not row or row["owner_uuid"] != owner:
                    raise DispatchConflict("调度占用已变更")
                try:
                    cur.execute(
                        "INSERT INTO rpa_dispatch_attempts "
                        "(idempotent_uuid, task_id, reserved_account, reserved_until, attempt_json) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (attempt.idempotent_uuid, task_id, account, now + timedelta(minutes=15),
                         attempt.model_dump_json()),
                    )
                except pymysql.IntegrityError as exc:
                    db.rollback()
                    if exc.args[0] != 1062:
                        raise
                    return False
            db.commit()
        return True

    def discard_unsent(self, attempt: DispatchAttempt) -> None:
        with self._connect() as db:
            with db.cursor() as cur:
                cur.execute(
                    "DELETE FROM rpa_dispatch_attempts WHERE idempotent_uuid=%s AND job_uuid IS NULL",
                    (attempt.idempotent_uuid,),
                )
            db.commit()

    def record(self, attempt: DispatchAttempt, *, cooldown: bool = False) -> None:
        with self._connect() as db:
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE rpa_dispatch_attempts SET attempt_json=%s, job_uuid=%s WHERE idempotent_uuid=%s",
                    (attempt.model_dump_json(), attempt.job_uuid, attempt.idempotent_uuid),
                )
                if attempt.completed_at:
                    until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
                    cur.execute(
                        "UPDATE rpa_dispatch_attempts SET reserved_account=%s, reserved_until=%s "
                        "WHERE idempotent_uuid=%s AND reserved_account IS NOT NULL",
                        (_account_key(attempt.account_name) if cooldown else None, until if cooldown else None,
                         attempt.idempotent_uuid),
                    )
            db.commit()

    def record_callback(self, job_uuid: str, status: str) -> bool:
        """Callbacks are evidence, not authorization to release or replace a job."""
        with self._connect() as db:
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE rpa_dispatch_attempts SET callback_status=%s "
                    "WHERE job_uuid=%s AND callback_status IS NULL", (status, job_uuid),
                )
                recorded = cur.rowcount == 1
            db.commit()
        return recorded

    def release(self, task_id: str, owner: str) -> None:
        with self._connect() as db:
            with db.cursor() as cur:
                cur.execute(
                    "DELETE FROM rpa_dispatch_claims WHERE task_id=%s AND owner_uuid=%s",
                    (task_id, owner),
                )
                if cur.rowcount != 1:
                    raise DispatchConflict("调度占用已变更")
            db.commit()
