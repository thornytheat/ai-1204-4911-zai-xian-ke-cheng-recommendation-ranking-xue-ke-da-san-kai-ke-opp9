"""SQLite WAL ledger persistence for cohort seats, enrollment windows, fatigue, and receipts."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_POLICY_PATH = PROJECT_ROOT / "configs" / "course_rank_policy.json"


class LedgerConflictError(RuntimeError):
    """Raised when optimistic version checking or seat capacity invariants fail."""


@dataclass(frozen=True)
class CohortInventoryRecord:
    cohort_id: str
    course_id: str
    title: str
    subject: str
    instructor_id: str
    is_newcomer: bool
    seat_capacity: int
    remaining_seats: int
    open_ts: int
    close_ts: int
    course_hours: float
    weekly_hours_required: float
    prerequisites: dict[str, float]
    head_logits: tuple[float, ...]
    cohort_status: str
    version: int
    updated_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "course_id": self.course_id,
            "title": self.title,
            "subject": self.subject,
            "instructor_id": self.instructor_id,
            "is_newcomer": self.is_newcomer,
            "seat_capacity": self.seat_capacity,
            "remaining_seats": self.remaining_seats,
            "open_ts": self.open_ts,
            "close_ts": self.close_ts,
            "course_hours": self.course_hours,
            "weekly_hours_required": self.weekly_hours_required,
            "prerequisites": dict(self.prerequisites),
            "head_logits": list(self.head_logits),
            "cohort_status": self.cohort_status,
            "version": self.version,
            "updated_ts": self.updated_ts,
        }


def load_rank_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    resolved = Path(policy_path or os.environ.get("COURSE_RANKER_POLICY") or DEFAULT_POLICY_PATH)
    with resolved.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or "policy_version" not in data:
        raise ValueError(f"Invalid policy configuration at {resolved}")
    return data


class CohortLedgerDB:
    """Thread-safe SQLite WAL repository shared across ranking lifecycle stages."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Open a write transaction guarded by ``BEGIN IMMEDIATE``.

        Acquires the SQLite reserved write lock up front so concurrent
        drop / promotion / seat-entry critical sections are serialized at
        the database layer.  Every state transition inside the yielded
        connection is atomic; callers must not open other connections that
        write while the block is active.
        """
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=8000;")
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ledger_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cohort_inventory (
                    cohort_id TEXT PRIMARY KEY,
                    course_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    instructor_id TEXT NOT NULL,
                    is_newcomer INTEGER NOT NULL,
                    seat_capacity INTEGER NOT NULL,
                    remaining_seats INTEGER NOT NULL,
                    open_ts INTEGER NOT NULL,
                    close_ts INTEGER NOT NULL,
                    course_hours REAL NOT NULL,
                    weekly_hours_required REAL NOT NULL,
                    prerequisites_json TEXT NOT NULL,
                    head_logits_json TEXT NOT NULL,
                    cohort_status TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_ts INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS enrollment_window_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    cohort_id TEXT NOT NULL,
                    evaluated_ts INTEGER NOT NULL,
                    open_ts INTEGER NOT NULL,
                    close_ts INTEGER NOT NULL,
                    window_state TEXT NOT NULL,
                    urgency_score REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS instructor_exposure_ledger (
                    exposure_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    learner_id TEXT NOT NULL,
                    instructor_id TEXT NOT NULL,
                    cohort_id TEXT NOT NULL,
                    exposed_ts INTEGER NOT NULL,
                    request_id TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_exposure_learner_inst
                    ON instructor_exposure_ledger (learner_id, instructor_id, exposed_ts);

                CREATE TABLE IF NOT EXISTS slot_allocation_ledger (
                    allocation_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    ledger_version INTEGER NOT NULL,
                    requested_slots INTEGER NOT NULL,
                    allocated_slots INTEGER NOT NULL,
                    newcomer_quota INTEGER NOT NULL,
                    established_quota INTEGER NOT NULL,
                    allocation_json TEXT NOT NULL,
                    created_ts INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rank_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    ledger_version INTEGER NOT NULL,
                    conservation_passed INTEGER NOT NULL,
                    slate_size INTEGER NOT NULL,
                    receipt_json TEXT NOT NULL,
                    export_path TEXT NOT NULL,
                    created_ts INTEGER NOT NULL
                );

                -- M8 waitlist_promotion: per-cohort learner enrollment lifecycle.
                -- One row per (cohort, learner); status transitions are auditable
                -- through seat_flow_ledger / seat_release_events.
                CREATE TABLE IF NOT EXISTS cohort_enrollments (
                    enrollment_id TEXT PRIMARY KEY,
                    cohort_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'DIRECT',
                    promotion_receipt_id TEXT,
                    drop_event_id TEXT,
                    enrolled_ts INTEGER NOT NULL,
                    updated_ts INTEGER NOT NULL,
                    UNIQUE (cohort_id, learner_id)
                );

                -- FIFO waitlist queue. queue_seq is the stable per-cohort enqueue
                -- ordinal and is never rewritten by promotions or retries.
                CREATE TABLE IF NOT EXISTS waitlist_entries (
                    entry_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    cohort_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    queue_seq INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    enqueued_ts INTEGER NOT NULL,
                    promoted_ts INTEGER,
                    promotion_receipt_id TEXT,
                    updated_ts INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_waitlist_cohort_seq
                    ON waitlist_entries (cohort_id, queue_seq);
                CREATE INDEX IF NOT EXISTS idx_waitlist_cohort_status
                    ON waitlist_entries (cohort_id, status, queue_seq);

                -- Idempotency journal for every waitlist command carrying a same
                -- number (idempotency key). Replays return the original result.
                CREATE TABLE IF NOT EXISTS waitlist_operation_log (
                    idempotency_key TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_ts INTEGER NOT NULL
                );

                -- Append-only seat release / transfer adjudication ledger.
                CREATE TABLE IF NOT EXISTS seat_release_events (
                    release_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    cohort_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    enrollment_id TEXT,
                    event_kind TEXT NOT NULL,
                    seat_delta INTEGER NOT NULL,
                    policy_mode TEXT NOT NULL,
                    disposition TEXT NOT NULL,
                    hold_id TEXT,
                    promotion_receipt_id TEXT,
                    source_release_id TEXT,
                    cohort_version_before INTEGER,
                    cohort_version_after INTEGER,
                    remaining_before INTEGER,
                    remaining_after INTEGER,
                    occurred_ts INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_ts INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_seat_events_cohort_ts
                    ON seat_release_events (cohort_id, occurred_ts);

                -- Pending-confirmation holds used by HOLD_CONFIRM adjudication.
                CREATE TABLE IF NOT EXISTS seat_release_holds (
                    hold_id TEXT PRIMARY KEY,
                    release_id TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE,
                    cohort_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    seat_count INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    policy_mode TEXT NOT NULL,
                    hold_deadline_ts INTEGER,
                    created_ts INTEGER NOT NULL,
                    resolved_ts INTEGER,
                    resolution_detail TEXT,
                    promotion_receipt_id TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_holds_cohort_status
                    ON seat_release_holds (cohort_id, status);

                -- Verifiable, hash-chained promotion receipts (the 递补回执).
                CREATE TABLE IF NOT EXISTS waitlist_promotion_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    receipt_no INTEGER NOT NULL,
                    cohort_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    learner_id TEXT NOT NULL,
                    queue_seq INTEGER NOT NULL,
                    source_release_id TEXT,
                    source_kind TEXT NOT NULL,
                    policy_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    remaining_before INTEGER NOT NULL,
                    remaining_after INTEGER NOT NULL,
                    cohort_version_before INTEGER NOT NULL,
                    cohort_version_after INTEGER NOT NULL,
                    prev_receipt_id TEXT,
                    prev_receipt_hash TEXT,
                    receipt_hash TEXT NOT NULL,
                    issued_ts INTEGER NOT NULL,
                    receipt_json TEXT NOT NULL,
                    created_ts INTEGER NOT NULL,
                    UNIQUE (cohort_id, receipt_no)
                );

                CREATE INDEX IF NOT EXISTS idx_wpr_cohort_no
                    ON waitlist_promotion_receipts (cohort_id, receipt_no);
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO ledger_meta (meta_key, meta_value) VALUES ('ledger_version', '1')"
            )

    def _bump_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT meta_value FROM ledger_meta WHERE meta_key = 'ledger_version'"
        ).fetchone()
        next_ver = (int(row["meta_value"]) if row else 0) + 1
        conn.execute(
            "INSERT OR REPLACE INTO ledger_meta (meta_key, meta_value) VALUES ('ledger_version', ?)",
            (str(next_ver),),
        )
        return next_ver

    def get_ledger_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT meta_value FROM ledger_meta WHERE meta_key = 'ledger_version'"
            ).fetchone()
            return int(row["meta_value"]) if row else 1

    def _row_to_cohort(self, row: sqlite3.Row) -> CohortInventoryRecord:
        return CohortInventoryRecord(
            cohort_id=str(row["cohort_id"]),
            course_id=str(row["course_id"]),
            title=str(row["title"]),
            subject=str(row["subject"]),
            instructor_id=str(row["instructor_id"]),
            is_newcomer=bool(row["is_newcomer"]),
            seat_capacity=int(row["seat_capacity"]),
            remaining_seats=int(row["remaining_seats"]),
            open_ts=int(row["open_ts"]),
            close_ts=int(row["close_ts"]),
            course_hours=float(row["course_hours"]),
            weekly_hours_required=float(row["weekly_hours_required"]),
            prerequisites=dict(json.loads(row["prerequisites_json"])),
            head_logits=tuple(float(x) for x in json.loads(row["head_logits_json"])),
            cohort_status=str(row["cohort_status"]),
            version=int(row["version"]),
            updated_ts=int(row["updated_ts"]),
        )

    def upsert_cohort(self, item: dict[str, Any], now_ts: int) -> CohortInventoryRecord:
        capacity = int(item["seat_capacity"])
        remaining = int(item["remaining_seats"])
        if capacity < 0 or remaining < 0 or remaining > capacity:
            raise ValueError(f"Invalid seat counts for {item.get('cohort_id')}: {remaining}/{capacity}")
        status = str(item.get("cohort_status") or ("FULL" if remaining == 0 else "OPEN"))
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT version FROM cohort_inventory WHERE cohort_id = ?",
                (str(item["cohort_id"]),),
            ).fetchone()
            next_item_ver = (int(existing["version"]) + 1) if existing else 1
            conn.execute(
                """
                INSERT OR REPLACE INTO cohort_inventory (
                    cohort_id, course_id, title, subject, instructor_id, is_newcomer,
                    seat_capacity, remaining_seats, open_ts, close_ts,
                    course_hours, weekly_hours_required, prerequisites_json,
                    head_logits_json, cohort_status, version, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(item["cohort_id"]),
                    str(item["course_id"]),
                    str(item["title"]),
                    str(item["subject"]),
                    str(item["instructor_id"]),
                    1 if bool(item.get("is_newcomer", False)) else 0,
                    capacity,
                    remaining,
                    int(item["open_ts"]),
                    int(item["close_ts"]),
                    float(item.get("course_hours", 20.0)),
                    float(item.get("weekly_hours_required", 4.0)),
                    json.dumps(item.get("prerequisites") or {}, ensure_ascii=False, sort_keys=True),
                    json.dumps(item.get("head_logits") or [0.0], ensure_ascii=False),
                    status,
                    next_item_ver,
                    int(now_ts),
                ),
            )
            self._bump_version(conn)
            row = conn.execute(
                "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
                (str(item["cohort_id"]),),
            ).fetchone()
            assert row is not None
            return self._row_to_cohort(row)

    def bulk_seed_cohorts(self, cohorts: list[dict[str, Any]], now_ts: int) -> int:
        for item in cohorts:
            self.upsert_cohort(item, now_ts)
        return len(cohorts)

    def get_cohort(self, cohort_id: str) -> CohortInventoryRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
                (cohort_id,),
            ).fetchone()
            return self._row_to_cohort(row) if row else None

    def list_cohorts(self, cohort_ids: list[str] | None = None) -> list[CohortInventoryRecord]:
        with self._connect() as conn:
            if cohort_ids is None:
                rows = conn.execute(
                    "SELECT * FROM cohort_inventory ORDER BY cohort_id ASC"
                ).fetchall()
            elif not cohort_ids:
                return []
            else:
                placeholders = ",".join("?" for _ in cohort_ids)
                rows = conn.execute(
                    f"SELECT * FROM cohort_inventory WHERE cohort_id IN ({placeholders}) ORDER BY cohort_id ASC",
                    tuple(cohort_ids),
                ).fetchall()
            return [self._row_to_cohort(r) for r in rows]

    def update_cohort_seats(
        self,
        cohort_id: str,
        delta_seats: int,
        now_ts: int,
        expected_version: int | None = None,
    ) -> tuple[CohortInventoryRecord, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
                (cohort_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown cohort_id: {cohort_id}")
            current_ver = int(row["version"])
            if expected_version is not None and current_ver != expected_version:
                raise LedgerConflictError(
                    f"Cohort {cohort_id} version mismatch: expected {expected_version}, got {current_ver}"
                )
            capacity = int(row["seat_capacity"])
            new_remaining = int(row["remaining_seats"]) + int(delta_seats)
            if new_remaining < 0 or new_remaining > capacity:
                raise LedgerConflictError(
                    f"Seat update out of bounds for {cohort_id}: {new_remaining} not in [0, {capacity}]"
                )
            new_status = "FULL" if new_remaining == 0 else "OPEN"
            conn.execute(
                """
                UPDATE cohort_inventory
                   SET remaining_seats = ?, cohort_status = ?, version = ?, updated_ts = ?
                 WHERE cohort_id = ?
                """,
                (new_remaining, new_status, current_ver + 1, int(now_ts), cohort_id),
            )
            ledger_ver = self._bump_version(conn)
            updated = conn.execute(
                "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
                (cohort_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_cohort(updated), ledger_ver

    def update_cohort_status(
        self,
        cohort_id: str,
        cohort_status: str,
        now_ts: int,
        expected_version: int | None = None,
    ) -> tuple[CohortInventoryRecord, int]:
        """Transition a cohort lifecycle status (e.g. CANCELLED/STOPPED/OPEN)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
                (cohort_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown cohort_id: {cohort_id}")
            current_ver = int(row["version"])
            if expected_version is not None and current_ver != expected_version:
                raise LedgerConflictError(
                    f"Cohort {cohort_id} version mismatch: expected {expected_version}, got {current_ver}"
                )
            conn.execute(
                """
                UPDATE cohort_inventory
                   SET cohort_status = ?, version = ?, updated_ts = ?
                 WHERE cohort_id = ?
                """,
                (str(cohort_status), current_ver + 1, int(now_ts), cohort_id),
            )
            ledger_ver = self._bump_version(conn)
            updated = conn.execute(
                "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
                (cohort_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_cohort(updated), ledger_ver

    def record_window_audits(self, entries: list[dict[str, Any]]) -> int:
        if not entries:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO enrollment_window_audit (
                    request_id, cohort_id, evaluated_ts, open_ts, close_ts, window_state, urgency_score
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(e["request_id"]),
                        str(e["cohort_id"]),
                        int(e["evaluated_ts"]),
                        int(e["open_ts"]),
                        int(e["close_ts"]),
                        str(e["window_state"]),
                        float(e["urgency_score"]),
                    )
                    for e in entries
                ],
            )
            return len(entries)

    def record_instructor_exposures(self, exposures: list[dict[str, Any]]) -> int:
        if not exposures:
            return self.get_ledger_version()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO instructor_exposure_ledger (
                    learner_id, instructor_id, cohort_id, exposed_ts, request_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(item["learner_id"]),
                        str(item["instructor_id"]),
                        str(item["cohort_id"]),
                        int(item["exposed_ts"]),
                        str(item["request_id"]),
                    )
                    for item in exposures
                ],
            )
            return self._bump_version(conn)

    def list_learner_exposures(
        self, learner_id: str, window_start_ts: int, now_ts: int
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT learner_id, instructor_id, cohort_id, exposed_ts, request_id
                  FROM instructor_exposure_ledger
                 WHERE learner_id = ? AND exposed_ts >= ? AND exposed_ts <= ?
                 ORDER BY exposed_ts ASC
                """,
                (learner_id, int(window_start_ts), int(now_ts)),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_slot_allocation(
        self,
        allocation_id: str,
        request_id: str,
        learner_id: str,
        requested_slots: int,
        allocated_slots: int,
        newcomer_quota: int,
        established_quota: int,
        payload: dict[str, Any],
        created_ts: int,
    ) -> int:
        with self._connect() as conn:
            ledger_ver = self._bump_version(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO slot_allocation_ledger (
                    allocation_id, request_id, learner_id, ledger_version,
                    requested_slots, allocated_slots, newcomer_quota, established_quota,
                    allocation_json, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    allocation_id,
                    request_id,
                    learner_id,
                    ledger_ver,
                    int(requested_slots),
                    int(allocated_slots),
                    int(newcomer_quota),
                    int(established_quota),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    int(created_ts),
                ),
            )
            return ledger_ver

    def save_rank_receipt(
        self,
        receipt_id: str,
        request_id: str,
        learner_id: str,
        ledger_version: int,
        conservation_passed: bool,
        slate_size: int,
        payload: dict[str, Any],
        export_path: str,
        created_ts: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO rank_receipts (
                    receipt_id, request_id, learner_id, ledger_version,
                    conservation_passed, slate_size, receipt_json, export_path, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    request_id,
                    learner_id,
                    int(ledger_version),
                    1 if conservation_passed else 0,
                    int(slate_size),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    export_path,
                    int(created_ts),
                ),
            )

    def list_rank_receipts(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT receipt_id, request_id, learner_id, ledger_version,
                       conservation_passed, slate_size, export_path, created_ts, receipt_json
                  FROM rank_receipts
                 ORDER BY created_ts DESC, receipt_id DESC
                 LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                results.append(
                    {
                        "receipt_id": str(row["receipt_id"]),
                        "request_id": str(row["request_id"]),
                        "learner_id": str(row["learner_id"]),
                        "ledger_version": int(row["ledger_version"]),
                        "conservation_passed": bool(row["conservation_passed"]),
                        "slate_size": int(row["slate_size"]),
                        "export_path": str(row["export_path"]),
                        "created_ts": int(row["created_ts"]),
                        "receipt": json.loads(row["receipt_json"]),
                    }
                )
            return results

    def health_snapshot(self) -> dict[str, Any]:
        with self._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            cohort_count = conn.execute("SELECT COUNT(*) FROM cohort_inventory").fetchone()[0]
            receipt_count = conn.execute("SELECT COUNT(*) FROM rank_receipts").fetchone()[0]
            exposure_count = conn.execute("SELECT COUNT(*) FROM instructor_exposure_ledger").fetchone()[0]
            waitlist_count = conn.execute("SELECT COUNT(*) FROM waitlist_entries").fetchone()[0]
            waiting_count = conn.execute(
                "SELECT COUNT(*) FROM waitlist_entries WHERE status = 'WAITING'"
            ).fetchone()[0]
            promotion_count = conn.execute(
                "SELECT COUNT(*) FROM waitlist_promotion_receipts"
            ).fetchone()[0]
            hold_count = conn.execute(
                "SELECT COUNT(*) FROM seat_release_holds WHERE status = 'HELD'"
            ).fetchone()[0]
            ledger_ver = self.get_ledger_version()
            return {
                "db_path": str(self.db_path),
                "journal_mode": str(journal_mode),
                "ledger_version": ledger_ver,
                "cohort_count": int(cohort_count),
                "exposure_count": int(exposure_count),
                "receipt_count": int(receipt_count),
                "waitlist_entry_count": int(waitlist_count),
                "waiting_count": int(waiting_count),
                "promotion_receipt_count": int(promotion_count),
                "held_release_count": int(hold_count),
            }
