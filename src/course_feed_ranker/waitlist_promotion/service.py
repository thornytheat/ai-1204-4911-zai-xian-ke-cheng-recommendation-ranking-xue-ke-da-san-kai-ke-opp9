"""Transactional WaitlistPromotionService.

All state transitions (drop release + adjudication, queue claim, seat counter
mutation, receipt issuance, idempotency journal) happen inside a single
``BEGIN IMMEDIATE`` SQLite transaction, so concurrent drop / refill /
promotion threads are serialized and one released seat can never be promoted
twice.  Same-number retries are served from the operation journal and return
the original receipt without touching the queue.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable

from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB, LedgerConflictError
from course_feed_ranker.waitlist_promotion.contracts import (
    ACTIVE_ENROLLMENT_STATUSES,
    ENROLL_DROPPED,
    ENROLL_PROMOTED,
    ENROLL_REINSTATED,
    ENROLL_ENROLLED,
    ENTRY_PROMOTED,
    ENTRY_WAITING,
    HOLD_CANCELLED_RESTORED,
    HOLD_CANCELLED_SEAT_CONSUMED,
    HOLD_BLOCKED_CLOSED,
    HOLD_CONFIRMED,
    HOLD_EXPIRED_PROMOTED,
    HOLD_EXPIRED_RELEASED,
    HOLD_HELD,
    HOLD_NO_SEAT,
    POLICY_HOLD_CONFIRM,
    POLICY_IMMEDIATE_PROMOTE,
    RECEIPT_ISSUED,
    RULING_BLOCKED_CLOSED,
    RULING_DUPLICATE_QUEUE_ENTRY,
    RULING_FINAL_DENIED,
    RULING_FINAL_REQUEUED_TAIL,
    RULING_HELD_PENDING,
    RULING_HOLD_NO_SEAT,
    RULING_NO_PROMOTION,
    RULING_NO_WAITLIST,
    RULING_PROMOTED_AFTER_CONFIRM,
    RULING_PROMOTED_NEXT,
    RULING_RESTORED_FROM_HOLD,
    RULING_RESTORED_VIA_FREE_SEAT,
    RULING_SEAT_CONSUMED_REQUEUED,
    SOURCE_CYCLE,
    SOURCE_DROP_RELEASE,
    SOURCE_HOLD_CONFIRM,
    SOURCE_HOLD_EXPIRY,
    SOURCE_MANUAL_PROMOTE,
    SOURCE_SEAT_ENTRY,
    PromotionReceipt,
    VerificationCheck,
    VerificationReport,
    WaitlistPolicyConfig,
    normalize_policy,
)
from course_feed_ranker.waitlist_promotion.promotion_engine import (
    cohort_promotion_gate,
    fingerprint_payload,
    receipt_hash,
)


class WaitlistError(RuntimeError):
    """Base class for waitlist domain failures."""


class WaitlistValidationError(WaitlistError, ValueError):
    """Invalid request parameters."""


class WaitlistNotFoundError(WaitlistError, KeyError):
    """Referenced cohort / entry / receipt does not exist."""


class WaitlistConflictError(WaitlistError):
    """State conflict (already dropped, full, closed, duplicate key reuse)."""


class WaitlistClosedError(WaitlistConflictError):
    """Join / direct enrollment rejected because the cohort is closed or stopped."""


class WaitlistFullError(WaitlistConflictError):
    """No allocatable seat remains for a direct enrollment."""


class IdempotencyKeyConflictError(WaitlistConflictError):
    """Same idempotency number reused with a different request fingerprint."""


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class WaitlistPromotionService:
    """FIFO waitlist queue + release adjudication + verifiable promotion receipts."""

    def __init__(
        self,
        ledger_db: CohortLedgerDB,
        config: WaitlistPolicyConfig | None = None,
    ) -> None:
        self.ledger_db = ledger_db
        self.config = config or WaitlistPolicyConfig()

    @classmethod
    def from_policy(
        cls, policy: dict[str, Any] | None, ledger_db: CohortLedgerDB
    ) -> "WaitlistPromotionService":
        return cls(ledger_db=ledger_db, config=WaitlistPolicyConfig.from_policy(policy))

    # ------------------------------------------------------------------ utils

    def _now(self, now_ts: int | None) -> int:
        return int(now_ts) if now_ts is not None else int(time.time())

    @staticmethod
    def _cohort_row(conn: Any, cohort_id: str) -> Any:
        return conn.execute(
            "SELECT * FROM cohort_inventory WHERE cohort_id = ?",
            (str(cohort_id),),
        ).fetchone()

    @staticmethod
    def _entry_dict(row: Any) -> dict[str, Any]:
        return {
            "entry_id": str(row["entry_id"]),
            "idempotency_key": row["idempotency_key"],
            "cohort_id": str(row["cohort_id"]),
            "learner_id": str(row["learner_id"]),
            "queue_seq": int(row["queue_seq"]),
            # Stable FIFO ordinal: never changes when earlier entries leave.
            "queue_position": int(row["queue_seq"]),
            "status": str(row["status"]),
            "enqueued_ts": int(row["enqueued_ts"]),
            "promoted_ts": int(row["promoted_ts"]) if row["promoted_ts"] is not None else None,
            "promotion_receipt_id": (
                str(row["promotion_receipt_id"])
                if row["promotion_receipt_id"] is not None
                else None
            ),
            "updated_ts": int(row["updated_ts"]),
        }

    def _queue_snapshot_conn(self, conn: Any, cohort: Any, now_ts: int) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT * FROM waitlist_entries WHERE cohort_id = ? ORDER BY queue_seq ASC",
            (cohort.cohort_id,),
        ).fetchall()
        entries = [self._entry_dict(r) for r in rows]
        rank = 0
        for entry in entries:
            if entry["status"] == ENTRY_WAITING:
                rank += 1
                entry["current_waiting_rank"] = rank
            else:
                entry["current_waiting_rank"] = None
        promotable, gate_reason = cohort_promotion_gate(
            cohort_status=cohort.cohort_status,
            close_ts=cohort.close_ts,
            now_ts=now_ts,
            config=self.config,
        )
        waiting = [e for e in entries if e["status"] == ENTRY_WAITING]
        promoted = [e for e in entries if e["status"] == ENTRY_PROMOTED]
        return {
            "cohort_id": cohort.cohort_id,
            "cohort_status": cohort.cohort_status,
            "remaining_seats": int(cohort.remaining_seats),
            "seat_capacity": int(cohort.seat_capacity),
            "open_ts": int(cohort.open_ts),
            "close_ts": int(cohort.close_ts),
            "now_ts": int(now_ts),
            "promotable": promotable,
            "gate_reason": gate_reason,
            "waiting_count": len(waiting),
            "promoted_count": len(promoted),
            "entries": entries,
        }

    @staticmethod
    def _cached_operation(conn: Any, key: str, fingerprint: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT request_fingerprint, result_json FROM waitlist_operation_log "
            "WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if str(row["request_fingerprint"]) != fingerprint:
            raise IdempotencyKeyConflictError(
                f"Idempotency key {key!r} was already used with a different request; "
                "same-number retries must carry the same operation parameters."
            )
        return json.loads(str(row["result_json"]))

    @staticmethod
    def _store_operation(
        conn: Any,
        key: str | None,
        operation: str,
        fingerprint: str,
        result: dict[str, Any],
        now_ts: int,
    ) -> None:
        if not key:
            return
        conn.execute(
            "INSERT INTO waitlist_operation_log "
            "(idempotency_key, operation, request_fingerprint, result_json, created_ts) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(key),
                operation,
                fingerprint,
                json.dumps(result, ensure_ascii=False, sort_keys=True),
                int(now_ts),
            ),
        )

    def _upsert_enrollment(
        self,
        conn: Any,
        *,
        cohort_id: str,
        learner_id: str,
        status: str,
        source: str,
        now_ts: int,
        promotion_receipt_id: str | None = None,
        drop_event_id: str | None = None,
    ) -> str:
        enrollment_id = f"ENR-{cohort_id}-{learner_id}"
        existing = conn.execute(
            "SELECT enrollment_id FROM cohort_enrollments WHERE enrollment_id = ?",
            (enrollment_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO cohort_enrollments (
                    enrollment_id, cohort_id, learner_id, status, source,
                    promotion_receipt_id, drop_event_id, enrolled_ts, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    enrollment_id,
                    str(cohort_id),
                    str(learner_id),
                    status,
                    source,
                    promotion_receipt_id,
                    drop_event_id,
                    int(now_ts),
                    int(now_ts),
                ),
            )
        else:
            conn.execute(
                """
                UPDATE cohort_enrollments
                   SET status = ?, source = ?,
                       promotion_receipt_id = COALESCE(?, promotion_receipt_id),
                       drop_event_id = COALESCE(?, drop_event_id),
                       updated_ts = ?
                 WHERE enrollment_id = ?
                """,
                (
                    status,
                    source,
                    promotion_receipt_id,
                    drop_event_id,
                    int(now_ts),
                    enrollment_id,
                ),
            )
        return enrollment_id

    def _insert_flow_event(
        self,
        conn: Any,
        *,
        cohort_id: str,
        learner_id: str,
        event_kind: str,
        seat_delta: int,
        policy_mode: str,
        disposition: str,
        occurred_ts: int,
        enrollment_id: str | None = None,
        release_id: str | None = None,
        idempotency_key: str | None = None,
        hold_id: str | None = None,
        promotion_receipt_id: str | None = None,
        source_release_id: str | None = None,
        version_before: int | None = None,
        version_after: int | None = None,
        remaining_before: int | None = None,
        remaining_after: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        flow_id = release_id or _new_id("REL")
        conn.execute(
            """
            INSERT INTO seat_release_events (
                release_id, idempotency_key, cohort_id, learner_id, enrollment_id,
                event_kind, seat_delta, policy_mode, disposition, hold_id,
                promotion_receipt_id, source_release_id,
                cohort_version_before, cohort_version_after,
                remaining_before, remaining_after, occurred_ts,
                payload_json, created_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                flow_id,
                idempotency_key,
                str(cohort_id),
                str(learner_id),
                enrollment_id,
                event_kind,
                int(seat_delta),
                policy_mode,
                disposition,
                hold_id,
                promotion_receipt_id,
                source_release_id,
                version_before,
                version_after,
                remaining_before,
                remaining_after,
                int(occurred_ts),
                json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                int(occurred_ts),
            ),
        )
        return flow_id

    def _enqueue_conn(
        self,
        conn: Any,
        *,
        cohort_id: str,
        learner_id: str,
        now_ts: int,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Append a learner to the FIFO tail; returns (entry, created).

        An existing WAITING entry for the same (cohort, learner) is returned
        unchanged so retries / re-adjudications never move the queue order.
        """
        existing = conn.execute(
            "SELECT * FROM waitlist_entries WHERE cohort_id = ? AND learner_id = ? "
            "AND status = 'WAITING' ORDER BY queue_seq ASC LIMIT 1",
            (str(cohort_id), str(learner_id)),
        ).fetchone()
        if existing is not None:
            return self._entry_dict(existing), False
        max_row = conn.execute(
            "SELECT COALESCE(MAX(queue_seq), 0) AS m FROM waitlist_entries WHERE cohort_id = ?",
            (str(cohort_id),),
        ).fetchone()
        queue_seq = int(max_row["m"]) + 1
        entry_id = _new_id("WLE")
        conn.execute(
            """
            INSERT INTO waitlist_entries (
                entry_id, idempotency_key, cohort_id, learner_id, queue_seq,
                status, enqueued_ts, promoted_ts, promotion_receipt_id, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                entry_id,
                idempotency_key,
                str(cohort_id),
                str(learner_id),
                queue_seq,
                ENTRY_WAITING,
                int(now_ts),
                int(now_ts),
            ),
        )
        row = conn.execute(
            "SELECT * FROM waitlist_entries WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        return self._entry_dict(row), True

    def _promote_head_conn(
        self,
        conn: Any,
        *,
        cohort: Any,
        now_ts: int,
        source_kind: str,
        source_release_id: str | None,
        policy_mode: str,
        receipt_key: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically claim the FIFO head against one free seat.

        Returns ``(outcome, status)`` where status is ``promoted``,
        ``queue_empty`` or ``no_available_seat``.  The seat decrement, entry
        flip, enrollment creation and receipt insertion all commit with the
        surrounding transaction; the conditional seat claim is the single
        serialization point that prevents double promotion of one seat.
        """
        head = conn.execute(
            "SELECT * FROM waitlist_entries WHERE cohort_id = ? AND status = 'WAITING' "
            "ORDER BY queue_seq ASC, entry_id ASC LIMIT 1",
            (cohort.cohort_id,),
        ).fetchone()
        if head is None:
            return None, "queue_empty"

        counter = conn.execute(
            "SELECT remaining_seats, version FROM cohort_inventory WHERE cohort_id = ?",
            (cohort.cohort_id,),
        ).fetchone()
        remaining_before = int(counter["remaining_seats"])
        version_before = int(counter["version"])
        if remaining_before <= 0:
            return (
                {
                    "promoted": False,
                    "reason": "no_available_seat",
                    "entry_id": str(head["entry_id"]),
                    "learner_id": str(head["learner_id"]),
                },
                "no_available_seat",
            )

        # Atomic conditional claim: only succeeds while a seat is free.
        claim = conn.execute(
            """
            UPDATE cohort_inventory
               SET remaining_seats = remaining_seats - 1,
                   cohort_status = CASE WHEN remaining_seats - 1 = 0 THEN 'FULL'
                                        ELSE cohort_status END,
                   version = version + 1,
                   updated_ts = ?
             WHERE cohort_id = ? AND remaining_seats > 0
            """,
            (int(now_ts), cohort.cohort_id),
        )
        if claim.rowcount != 1:  # pragma: no cover - defended by IMMEDIATE lock
            return (
                {
                    "promoted": False,
                    "reason": "no_available_seat_race",
                    "entry_id": str(head["entry_id"]),
                    "learner_id": str(head["learner_id"]),
                },
                "no_available_seat",
            )
        remaining_after = remaining_before - 1
        version_after = version_before + 1

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(receipt_no), 0) AS m FROM waitlist_promotion_receipts "
            "WHERE cohort_id = ?",
            (cohort.cohort_id,),
        ).fetchone()
        receipt_no = int(seq_row["m"]) + 1
        receipt_id = f"WPR-{cohort.cohort_id}-{receipt_no:04d}"
        prev = conn.execute(
            "SELECT receipt_id, receipt_hash FROM waitlist_promotion_receipts "
            "WHERE cohort_id = ? ORDER BY receipt_no DESC LIMIT 1",
            (cohort.cohort_id,),
        ).fetchone()
        prev_receipt_id = str(prev["receipt_id"]) if prev is not None else None
        prev_receipt_hash = str(prev["receipt_hash"]) if prev is not None else None

        material: dict[str, Any] = {
            "receipt_id": receipt_id,
            "receipt_no": receipt_no,
            "cohort_id": cohort.cohort_id,
            "entry_id": str(head["entry_id"]),
            "learner_id": str(head["learner_id"]),
            "queue_seq": int(head["queue_seq"]),
            "source_release_id": source_release_id,
            "source_kind": source_kind,
            "policy_mode": policy_mode,
            "status": RECEIPT_ISSUED,
            "remaining_before": remaining_before,
            "remaining_after": remaining_after,
            "cohort_version_before": version_before,
            "cohort_version_after": version_after,
            "prev_receipt_id": prev_receipt_id,
            "prev_receipt_hash": prev_receipt_hash,
            "issued_ts": int(now_ts),
            "idempotency_key": receipt_key,
        }
        digest = receipt_hash(material)
        receipt = PromotionReceipt(receipt_hash=digest, **material)
        receipt_dict = receipt.to_dict()

        conn.execute(
            """
            INSERT INTO waitlist_promotion_receipts (
                receipt_id, idempotency_key, receipt_no, cohort_id, entry_id,
                learner_id, queue_seq, source_release_id, source_kind, policy_mode,
                status, remaining_before, remaining_after,
                cohort_version_before, cohort_version_after,
                prev_receipt_id, prev_receipt_hash, receipt_hash,
                issued_ts, receipt_json, created_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt_id,
                receipt_key,
                receipt_no,
                cohort.cohort_id,
                head["entry_id"],
                head["learner_id"],
                int(head["queue_seq"]),
                source_release_id,
                source_kind,
                policy_mode,
                RECEIPT_ISSUED,
                remaining_before,
                remaining_after,
                version_before,
                version_after,
                prev_receipt_id,
                prev_receipt_hash,
                digest,
                int(now_ts),
                json.dumps(receipt_dict, ensure_ascii=False, sort_keys=True),
                int(now_ts),
            ),
        )

        entry_claim = conn.execute(
            "UPDATE waitlist_entries SET status = ?, promoted_ts = ?, "
            "promotion_receipt_id = ?, updated_ts = ? "
            "WHERE entry_id = ? AND status = 'WAITING'",
            (ENTRY_PROMOTED, int(now_ts), receipt_id, int(now_ts), head["entry_id"]),
        )
        if entry_claim.rowcount != 1:  # pragma: no cover - same-lock defence
            raise LedgerConflictError(
                f"Waitlist entry {head['entry_id']} was already promoted"
            )

        self._upsert_enrollment(
            conn,
            cohort_id=cohort.cohort_id,
            learner_id=str(head["learner_id"]),
            status=ENROLL_PROMOTED,
            source="WAITLIST_PROMOTION",
            now_ts=int(now_ts),
            promotion_receipt_id=receipt_id,
        )
        self._insert_flow_event(
            conn,
            cohort_id=cohort.cohort_id,
            learner_id=str(head["learner_id"]),
            event_kind="WAITLIST_PROMOTION",
            seat_delta=-1,
            policy_mode=policy_mode,
            disposition="PROMOTED",
            occurred_ts=int(now_ts),
            promotion_receipt_id=receipt_id,
            source_release_id=source_release_id,
            version_before=version_before,
            version_after=version_after,
            remaining_before=remaining_before,
            remaining_after=remaining_after,
            payload={"receipt_id": receipt_id, "receipt_no": receipt_no},
        )
        return {"promoted": True, "receipt": receipt_dict}, "promoted"

    # ------------------------------------------------------------- public API

    def seed_enrollment(
        self,
        cohort_id: str,
        learner_id: str,
        now_ts: int,
        source: str = "SEED",
    ) -> dict[str, Any]:
        """Register an already-occupying enrollment without moving seat counters.

        Used to construct realistic full-class fixtures (the inventory counter
        already reflects the occupied seat at seed time).
        """
        with self.ledger_db.immediate_transaction() as conn:
            if self._cohort_row(conn, cohort_id) is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            enrollment_id = self._upsert_enrollment(
                conn,
                cohort_id=cohort_id,
                learner_id=learner_id,
                status=ENROLL_ENROLLED,
                source=source,
                now_ts=int(now_ts),
            )
            row = conn.execute(
                "SELECT * FROM cohort_enrollments WHERE enrollment_id = ?",
                (enrollment_id,),
            ).fetchone()
            return dict(row)

    def join_waitlist(
        self,
        *,
        cohort_id: str,
        learner_id: str,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Register a learner at the FIFO tail of a cohort waitlist."""
        now_ts = self._now(now_ts)
        fingerprint = fingerprint_payload(
            {"op": "JOIN", "cohort_id": str(cohort_id), "learner_id": str(learner_id)}
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)
            promotable, reason = cohort_promotion_gate(
                cohort_status=cohort.cohort_status,
                close_ts=cohort.close_ts,
                now_ts=now_ts,
                config=self.config,
            )
            if not promotable:
                raise WaitlistClosedError(
                    f"Cannot join waitlist for cohort {cohort_id}: {reason}"
                )
            entry, created = self._enqueue_conn(
                conn,
                cohort_id=cohort_id,
                learner_id=learner_id,
                now_ts=now_ts,
                idempotency_key=idempotency_key,
            )
            snapshot = self._queue_snapshot_conn(conn, cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "JOIN_WAITLIST",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "ruling": RULING_DUPLICATE_QUEUE_ENTRY if not created else "QUEUED_AT_TAIL",
                "duplicate_active_entry": not created,
                "entry": entry,
                "queue": snapshot,
                "ledger_version": ledger_ver,
                "message": (
                    "Learner already holds an active waitlist position; queue order unchanged."
                    if not created
                    else f"Queued at stable ordinal {entry['queue_seq']}."
                ),
            }
            self._store_operation(
                conn, idempotency_key, "JOIN_WAITLIST", fingerprint, result, now_ts
            )
            return result

    def cancel_waitlist_entry(
        self,
        *,
        cohort_id: str,
        learner_id: str,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Remove a WAITING learner from the queue; later ordinals are untouched."""
        now_ts = self._now(now_ts)
        fingerprint = fingerprint_payload(
            {"op": "CANCEL_ENTRY", "cohort_id": str(cohort_id), "learner_id": str(learner_id)}
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)
            row = conn.execute(
                "SELECT * FROM waitlist_entries WHERE cohort_id = ? AND learner_id = ? "
                "AND status = 'WAITING' ORDER BY queue_seq ASC LIMIT 1",
                (str(cohort_id), str(learner_id)),
            ).fetchone()
            if row is None:
                raise WaitlistConflictError(
                    f"No active waitlist entry for learner {learner_id} in {cohort_id}"
                )
            conn.execute(
                "UPDATE waitlist_entries SET status = 'CANCELLED', updated_ts = ? "
                "WHERE entry_id = ?",
                (now_ts, row["entry_id"]),
            )
            snapshot = self._queue_snapshot_conn(conn, cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "CANCEL_WAITLIST_ENTRY",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "entry_id": str(row["entry_id"]),
                "queue": snapshot,
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "CANCEL_WAITLIST_ENTRY", fingerprint, result, now_ts
            )
            return result

    def enroll_direct(
        self,
        *,
        cohort_id: str,
        learner_id: str,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Occupy one currently-free seat through the remaining-seat entry.

        This is the path by which a newly arriving learner can take a released
        seat when adjudication is deferred (HOLD_CONFIRM) or no waitlist head
        exists.  The conditional counter claim makes it race-safe.
        """
        now_ts = self._now(now_ts)
        fingerprint = fingerprint_payload(
            {"op": "DIRECT_ENROLL", "cohort_id": str(cohort_id), "learner_id": str(learner_id)}
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)
            promotable, reason = cohort_promotion_gate(
                cohort_status=cohort.cohort_status,
                close_ts=cohort.close_ts,
                now_ts=now_ts,
                config=self.config,
            )
            if not promotable:
                raise WaitlistClosedError(f"Direct enrollment blocked for {cohort_id}: {reason}")
            claim = conn.execute(
                """
                UPDATE cohort_inventory
                   SET remaining_seats = remaining_seats - 1,
                       cohort_status = CASE WHEN remaining_seats - 1 = 0 THEN 'FULL'
                                            ELSE cohort_status END,
                       version = version + 1,
                       updated_ts = ?
                 WHERE cohort_id = ? AND remaining_seats > 0
                """,
                (now_ts, cohort_id),
            )
            if claim.rowcount != 1:
                raise WaitlistFullError(f"cohort {cohort_id} has no available seat")
            updated_row = self._cohort_row(conn, cohort_id)
            updated_cohort = self.ledger_db._row_to_cohort(updated_row)
            enrollment_id = self._upsert_enrollment(
                conn,
                cohort_id=cohort_id,
                learner_id=learner_id,
                status=ENROLL_ENROLLED,
                source="DIRECT",
                now_ts=now_ts,
            )
            self._insert_flow_event(
                conn,
                cohort_id=cohort_id,
                learner_id=learner_id,
                event_kind="DIRECT_ENROLL",
                seat_delta=-1,
                policy_mode=self.config.default_release_policy,
                disposition="OCCUPIED_FREE_SEAT",
                occurred_ts=now_ts,
                enrollment_id=enrollment_id,
                version_before=cohort.version,
                version_after=updated_cohort.version,
                remaining_before=cohort.remaining_seats,
                remaining_after=updated_cohort.remaining_seats,
            )
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "DIRECT_ENROLL",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "ruling": "ENROLLED_FROM_FREE_SEAT",
                "enrollment_id": enrollment_id,
                "cohort": updated_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "DIRECT_ENROLL", fingerprint, result, now_ts
            )
            return result

    def drop_enrollment(
        self,
        *,
        cohort_id: str,
        learner_id: str | None = None,
        enrollment_id: str | None = None,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
        policy_mode: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Record a pre-class drop, release the seat, and adjudicate it.

        Under ``IMMEDIATE_PROMOTE`` (default) the release and the FIFO head
        promotion are one atomic transaction: the released seat is guaranteed
        to go to the existing waitlist and cannot be taken by a concurrent new
        enrollment or promoted twice.  Under ``HOLD_CONFIRM`` the release is
        parked in a pending hold until ``confirm_hold`` or ``revoke_drop``.
        """
        now_ts = self._now(now_ts)
        effective_policy = normalize_policy(policy_mode, self.config.default_release_policy)
        fingerprint = fingerprint_payload(
            {
                "op": "DROP",
                "cohort_id": str(cohort_id),
                "learner_id": learner_id,
                "enrollment_id": enrollment_id,
                "policy": effective_policy,
            }
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached

            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)

            # Resolve the occupancy being released; tolerate inventory-only
            # fixtures by materializing the implicit seed enrollment.
            if enrollment_id:
                enr = conn.execute(
                    "SELECT * FROM cohort_enrollments WHERE enrollment_id = ?",
                    (str(enrollment_id),),
                ).fetchone()
                if enr is None:
                    raise WaitlistNotFoundError(f"Unknown enrollment_id: {enrollment_id}")
                if str(enr["cohort_id"]) != str(cohort_id):
                    raise WaitlistValidationError(
                        f"Enrollment {enrollment_id} does not belong to cohort {cohort_id}"
                    )
                drop_learner = str(enr["learner_id"])
            elif learner_id:
                deterministic_id = f"ENR-{cohort_id}-{learner_id}"
                enr = conn.execute(
                    "SELECT * FROM cohort_enrollments WHERE enrollment_id = ?",
                    (deterministic_id,),
                ).fetchone()
                if enr is None:
                    self._upsert_enrollment(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=str(learner_id),
                        status=ENROLL_ENROLLED,
                        source="IMPLICIT_SEED",
                        now_ts=now_ts,
                    )
                    enr = conn.execute(
                        "SELECT * FROM cohort_enrollments WHERE enrollment_id = ?",
                        (deterministic_id,),
                    ).fetchone()
                drop_learner = str(learner_id)
            else:
                raise WaitlistValidationError(
                    "drop_enrollment requires learner_id or enrollment_id"
                )

            if str(enr["status"]) == ENROLL_DROPPED:
                raise WaitlistConflictError(
                    f"Enrollment {enr['enrollment_id']} is already DROPPED; "
                    "use drop-revoke only for a late cancellation of the drop."
                )

            version_before = int(cohort.version)
            remaining_before = int(cohort.remaining_seats)
            remaining_after_release = remaining_before + 1
            if remaining_after_release > int(cohort.seat_capacity):
                raise LedgerConflictError(
                    f"Drop release out of bounds for {cohort_id}: "
                    f"{remaining_after_release} > capacity {cohort.seat_capacity}"
                )
            closed = {s.upper() for s in self.config.closed_statuses}
            if remaining_after_release == 0:
                next_status = "FULL"
            elif str(cohort.cohort_status).upper() in closed:
                next_status = cohort.cohort_status
            else:
                next_status = "OPEN"
            conn.execute(
                """
                UPDATE cohort_inventory
                   SET remaining_seats = ?, cohort_status = ?, version = ?, updated_ts = ?
                 WHERE cohort_id = ?
                """,
                (
                    remaining_after_release,
                    next_status,
                    version_before + 1,
                    now_ts,
                    cohort_id,
                ),
            )
            version_after_release = version_before + 1

            release_id = _new_id("REL")
            self._insert_flow_event(
                conn,
                release_id=release_id,
                idempotency_key=idempotency_key,
                cohort_id=cohort_id,
                learner_id=drop_learner,
                enrollment_id=str(enr["enrollment_id"]),
                event_kind="DROP",
                seat_delta=1,
                policy_mode=effective_policy,
                disposition="PENDING_ADJUDICATION",
                occurred_ts=now_ts,
                version_before=version_before,
                version_after=version_after_release,
                remaining_before=remaining_before,
                remaining_after=remaining_after_release,
                payload={"reason": reason},
            )
            conn.execute(
                "UPDATE cohort_enrollments SET status = ?, drop_event_id = ?, updated_ts = ? "
                "WHERE enrollment_id = ?",
                (ENROLL_DROPPED, release_id, now_ts, enr["enrollment_id"]),
            )

            promotable, gate_reason = cohort_promotion_gate(
                cohort_status=next_status,
                close_ts=cohort.close_ts,
                now_ts=now_ts,
                config=self.config,
            )

            promotion_dict: dict[str, Any] | None = None
            hold_dict: dict[str, Any] | None = None
            ruling: str
            message: str

            if not promotable:
                ruling = RULING_BLOCKED_CLOSED
                message = (
                    f"Cohort {cohort_id} is closed or stopped ({gate_reason}); "
                    "the drop seat is recorded but no waitlist promotion is issued."
                )
                conn.execute(
                    "UPDATE seat_release_events SET disposition = ? WHERE release_id = ?",
                    ("BLOCKED_CLOSED", release_id),
                )
            elif effective_policy == POLICY_HOLD_CONFIRM:
                hold_id = _new_id("HLD")
                deadline = now_ts + int(self.config.hold_confirmation_seconds)
                conn.execute(
                    """
                    INSERT INTO seat_release_holds (
                        hold_id, release_id, idempotency_key, cohort_id, learner_id,
                        seat_count, status, policy_mode, hold_deadline_ts,
                        created_ts, resolved_ts, resolution_detail, promotion_receipt_id
                    ) VALUES (?, ?, NULL, ?, ?, 1, ?, ?, ?, ?, NULL, NULL, NULL)
                    """,
                    (
                        hold_id,
                        release_id,
                        cohort_id,
                        drop_learner,
                        HOLD_HELD,
                        effective_policy,
                        deadline,
                        now_ts,
                    ),
                )
                conn.execute(
                    "UPDATE seat_release_events SET disposition = ?, hold_id = ? "
                    "WHERE release_id = ?",
                    ("HELD_PENDING_CONFIRM", hold_id, release_id),
                )
                hold_row = conn.execute(
                    "SELECT * FROM seat_release_holds WHERE hold_id = ?", (hold_id,)
                ).fetchone()
                hold_dict = dict(hold_row)
                ruling = RULING_HELD_PENDING
                message = (
                    "Released seat is retained under a confirmation hold; "
                    "promote with confirm_hold or reverse with revoke_drop."
                )
            else:
                outcome, status = self._promote_head_conn(
                    conn,
                    cohort=cohort,
                    now_ts=now_ts,
                    source_kind=SOURCE_DROP_RELEASE,
                    source_release_id=release_id,
                    policy_mode=effective_policy,
                    receipt_key=idempotency_key,
                )
                if status == "promoted" and outcome is not None:
                    promotion_dict = outcome["receipt"]
                    conn.execute(
                        "UPDATE seat_release_events SET disposition = ?, "
                        "promotion_receipt_id = ? WHERE release_id = ?",
                        ("PROMOTED", promotion_dict["receipt_id"], release_id),
                    )
                    ruling = RULING_PROMOTED_NEXT
                    message = (
                        f"Released seat {release_id} was atomically promoted to queue "
                        f"ordinal {promotion_dict['queue_seq']} "
                        f"({promotion_dict['learner_id']}); receipt "
                        f"{promotion_dict['receipt_id']}."
                    )
                elif status == "queue_empty":
                    conn.execute(
                        "UPDATE seat_release_events SET disposition = ? WHERE release_id = ?",
                        ("NO_WAITLIST", release_id),
                    )
                    ruling = RULING_NO_WAITLIST
                    message = "Seat released; no waiting candidate in the queue."
                else:
                    conn.execute(
                        "UPDATE seat_release_events SET disposition = ? WHERE release_id = ?",
                        ("SKIPPED_NO_SEAT", release_id),
                    )
                    ruling = RULING_NO_PROMOTION
                    message = "Seat release adjudication found no claimable seat."

            final_row = self._cohort_row(conn, cohort_id)
            final_cohort = self.ledger_db._row_to_cohort(final_row)
            snapshot = self._queue_snapshot_conn(conn, final_cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "DROP_ENROLLMENT",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "cohort_id": cohort_id,
                "learner_id": drop_learner,
                "enrollment_id": str(enr["enrollment_id"]),
                "drop_release_id": release_id,
                "policy_mode": effective_policy,
                "ruling": ruling,
                "gate_reason": gate_reason,
                "message": message,
                "release": {
                    "release_id": release_id,
                    "seat_delta": 1,
                    "remaining_before": remaining_before,
                    "remaining_after_release": remaining_after_release,
                    "cohort_version_before": version_before,
                    "cohort_version_after_release": version_after_release,
                },
                "hold": hold_dict,
                "promotion": promotion_dict,
                "queue": snapshot,
                "cohort": final_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "DROP_ENROLLMENT", fingerprint, result, now_ts
            )
            return result

    # ------------------------------------------------------- drop revocation

    def _reverse_release_seat_conn(
        self, conn: Any, cohort_id: str, now_ts: int
    ) -> tuple[bool, dict[str, Any] | None]:
        """Reverse one +1 release by reclaiming a free seat.

        Returns ``(reclaimed, cohort_dict_after)``.  When the free pool is empty
        (the released seat was consumed by another entrant), returns False.
        """
        row = self._cohort_row(conn, cohort_id)
        cohort = self.ledger_db._row_to_cohort(row)
        if int(cohort.remaining_seats) <= 0:
            return False, cohort.to_dict()
        new_remaining = int(cohort.remaining_seats) - 1
        closed = {s.upper() for s in self.config.closed_statuses}
        if new_remaining == 0:
            next_status = "FULL"
        elif str(cohort.cohort_status).upper() in closed:
            next_status = cohort.cohort_status
        else:
            next_status = "OPEN"
        conn.execute(
            "UPDATE cohort_inventory SET remaining_seats = ?, cohort_status = ?, "
            "version = version + 1, updated_ts = ? WHERE cohort_id = ?",
            (new_remaining, next_status, now_ts, cohort_id),
        )
        updated = self.ledger_db._row_to_cohort(self._cohort_row(conn, cohort_id))
        return True, updated.to_dict()

    def _find_drop_release_conn(
        self,
        conn: Any,
        *,
        cohort_id: str,
        learner_id: str | None,
        release_id: str | None,
        enrollment_id: str | None,
    ) -> Any:
        if release_id:
            row = conn.execute(
                "SELECT * FROM seat_release_events WHERE release_id = ? AND event_kind = 'DROP'",
                (str(release_id),),
            ).fetchone()
            if row is None:
                raise WaitlistNotFoundError(f"Unknown drop release_id: {release_id}")
            return row
        if enrollment_id:
            enr = conn.execute(
                "SELECT * FROM cohort_enrollments WHERE enrollment_id = ?",
                (str(enrollment_id),),
            ).fetchone()
            if enr is None:
                raise WaitlistNotFoundError(f"Unknown enrollment_id: {enrollment_id}")
            if enr["drop_event_id"]:
                row = conn.execute(
                    "SELECT * FROM seat_release_events WHERE release_id = ?",
                    (str(enr["drop_event_id"]),),
                ).fetchone()
                if row is not None:
                    return row
            learner_id = str(enr["learner_id"])
        if learner_id:
            row = conn.execute(
                "SELECT * FROM seat_release_events WHERE cohort_id = ? AND learner_id = ? "
                "AND event_kind = 'DROP' ORDER BY occurred_ts DESC, created_ts DESC LIMIT 1",
                (str(cohort_id), str(learner_id)),
            ).fetchone()
            if row is not None:
                return row
        raise WaitlistNotFoundError(
            f"No drop release found for cohort {cohort_id} learner {learner_id!r}"
        )

    def revoke_drop(
        self,
        *,
        cohort_id: str,
        learner_id: str | None = None,
        release_id: str | None = None,
        enrollment_id: str | None = None,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Adjudicate a late cancellation of a previously recorded drop.

        Rulings:

        * the release was still held (HOLD_CONFIRM) or produced no promotion
          and its seat is still free -> the drop is reversed and the learner
          is reinstated (``RESTORED_*``);
        * the release was already atomically promoted under an issued,
          hash-chained receipt -> that receipt is final and never rewritten;
          the learner is reinstated from another free seat when one exists,
          otherwise requeued at the tail (``PROMOTION_FINAL_REQUEUED_TAIL``).
        """
        now_ts = self._now(now_ts)
        fingerprint = fingerprint_payload(
            {
                "op": "REVOKE_DROP",
                "cohort_id": str(cohort_id),
                "learner_id": learner_id,
                "release_id": release_id,
                "enrollment_id": enrollment_id,
            }
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached

            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)
            original = self._find_drop_release_conn(
                conn,
                cohort_id=cohort_id,
                learner_id=learner_id,
                release_id=release_id,
                enrollment_id=enrollment_id,
            )
            if str(original["cohort_id"]) != str(cohort_id):
                raise WaitlistValidationError(
                    f"Drop release {original['release_id']} belongs to cohort "
                    f"{original['cohort_id']}, not {cohort_id}"
                )
            drop_learner = str(original["learner_id"])
            enr_row = None
            if original["enrollment_id"]:
                enr_row = conn.execute(
                    "SELECT * FROM cohort_enrollments WHERE enrollment_id = ?",
                    (str(original["enrollment_id"]),),
                ).fetchone()
            if enr_row is not None and str(enr_row["status"]) in ACTIVE_ENROLLMENT_STATUSES:
                raise WaitlistConflictError(
                    "The drop for this enrollment has already been revoked; "
                    "this enrollment is active again."
                )

            ruling: str
            message: str
            basis_promotion: dict[str, Any] | None = None
            requeued_entry: dict[str, Any] | None = None
            restored_cohort: dict[str, Any] | None = None
            hold_dict: dict[str, Any] | None = None
            event_disposition = str(original["disposition"])
            hold_id = original["hold_id"]

            # 1) Still-pending confirmation hold -> clean reversal.
            hold_row = None
            if hold_id:
                hold_row = conn.execute(
                    "SELECT * FROM seat_release_holds WHERE hold_id = ?", (str(hold_id),)
                ).fetchone()
            if hold_row is not None and str(hold_row["status"]) == HOLD_HELD:
                reclaimed, cohort_dict = self._reverse_release_seat_conn(
                    conn, cohort_id, now_ts
                )
                if reclaimed:
                    conn.execute(
                        "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                        "resolution_detail = ? WHERE hold_id = ?",
                        (
                            HOLD_CANCELLED_RESTORED,
                            now_ts,
                            "drop_revoked_before_confirmation",
                            hold_id,
                        ),
                    )
                    if enr_row is not None:
                        self._upsert_enrollment(
                            conn,
                            cohort_id=cohort_id,
                            learner_id=drop_learner,
                            status=ENROLL_REINSTATED,
                            source="REINSTATE_AFTER_DROP_REVOKE",
                            now_ts=now_ts,
                        )
                    self._insert_flow_event(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        event_kind="DROP_REVOKED",
                        seat_delta=-1,
                        policy_mode=str(original["policy_mode"]),
                        disposition=RULING_RESTORED_FROM_HOLD,
                        occurred_ts=now_ts,
                        enrollment_id=str(original["enrollment_id"]) if original["enrollment_id"] else None,
                        source_release_id=str(original["release_id"]),
                        payload={"hold_id": hold_id},
                    )
                    ruling = RULING_RESTORED_FROM_HOLD
                    message = "Drop revoked while the release was held; seat reclaimed and enrollment restored."
                    restored_cohort = cohort_dict
                    hold_dict = dict(
                        conn.execute(
                            "SELECT * FROM seat_release_holds WHERE hold_id = ?", (hold_id,)
                        ).fetchone()
                    )
                else:
                    conn.execute(
                        "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                        "resolution_detail = ? WHERE hold_id = ?",
                        (
                            HOLD_CANCELLED_SEAT_CONSUMED,
                            now_ts,
                            "free_pool_empty_at_revocation",
                            hold_id,
                        ),
                    )
                    requeued_entry, _ = self._enqueue_conn(
                        conn, cohort_id=cohort_id, learner_id=drop_learner, now_ts=now_ts
                    )
                    self._insert_flow_event(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        event_kind="DROP_REVOKED",
                        seat_delta=0,
                        policy_mode=str(original["policy_mode"]),
                        disposition=RULING_SEAT_CONSUMED_REQUEUED,
                        occurred_ts=now_ts,
                        source_release_id=str(original["release_id"]),
                        payload={"hold_id": hold_id},
                    )
                    ruling = RULING_SEAT_CONSUMED_REQUEUED
                    message = (
                        "The held seat had already been consumed through the open entry; "
                        "the drop cannot be restored and the learner was requeued at the tail."
                    )

            # 2) Release already produced a committed promotion -> receipt is final.
            elif event_disposition == "PROMOTED" or original["promotion_receipt_id"]:
                receipt_id = str(original["promotion_receipt_id"])
                receipt_row = conn.execute(
                    "SELECT * FROM waitlist_promotion_receipts WHERE receipt_id = ?",
                    (receipt_id,),
                ).fetchone()
                if receipt_row is None:
                    raise WaitlistConflictError(
                        f"Promotion receipt {receipt_id} referenced by release is missing"
                    )
                basis_promotion = json.loads(str(receipt_row["receipt_json"]))
                reclaimed, cohort_dict = self._reverse_release_seat_conn(
                    conn, cohort_id, now_ts
                )
                if reclaimed:
                    self._upsert_enrollment(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        status=ENROLL_REINSTATED,
                        source="REINSTATE_VIA_FREE_SEAT",
                        now_ts=now_ts,
                    )
                    self._insert_flow_event(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        event_kind="DROP_REVOKED",
                        seat_delta=-1,
                        policy_mode=str(original["policy_mode"]),
                        disposition=RULING_RESTORED_VIA_FREE_SEAT,
                        occurred_ts=now_ts,
                        enrollment_id=str(original["enrollment_id"]) if original["enrollment_id"] else None,
                        source_release_id=str(original["release_id"]),
                        promotion_receipt_id=receipt_id,
                        payload={"basis_promotion_receipt": receipt_id},
                    )
                    ruling = RULING_RESTORED_VIA_FREE_SEAT
                    message = (
                        "The original release had already been atomically promoted and that "
                        "receipt remains valid; the revoked drop was honored using another free seat."
                    )
                    restored_cohort = cohort_dict
                else:
                    requeued_entry, _ = self._enqueue_conn(
                        conn, cohort_id=cohort_id, learner_id=drop_learner, now_ts=now_ts
                    )
                    self._insert_flow_event(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        event_kind="DROP_REVOKED",
                        seat_delta=0,
                        policy_mode=str(original["policy_mode"]),
                        disposition=RULING_FINAL_REQUEUED_TAIL,
                        occurred_ts=now_ts,
                        source_release_id=str(original["release_id"]),
                        promotion_receipt_id=receipt_id,
                        payload={"basis_promotion_receipt": receipt_id},
                    )
                    ruling = RULING_FINAL_REQUEUED_TAIL
                    message = (
                        "The released seat was already lawfully promoted to the FIFO head under a "
                        "final receipt; the late revocation cannot unwind it. The learner is "
                        "requeued at the tail and the next waitlist candidate is unchanged."
                    )

            # 3) Release sat unused (empty queue / blocked / skipped) -> reverse.
            else:
                reclaimed, cohort_dict = self._reverse_release_seat_conn(
                    conn, cohort_id, now_ts
                )
                if reclaimed:
                    if enr_row is not None:
                        self._upsert_enrollment(
                            conn,
                            cohort_id=cohort_id,
                            learner_id=drop_learner,
                            status=ENROLL_REINSTATED,
                            source="REINSTATE_AFTER_DROP_REVOKE",
                            now_ts=now_ts,
                        )
                    self._insert_flow_event(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        event_kind="DROP_REVOKED",
                        seat_delta=-1,
                        policy_mode=str(original["policy_mode"]),
                        disposition=RULING_RESTORED_FROM_HOLD,
                        occurred_ts=now_ts,
                        source_release_id=str(original["release_id"]),
                    )
                    ruling = RULING_RESTORED_FROM_HOLD
                    message = "The release had not been distributed; the drop is reversed."
                    restored_cohort = cohort_dict
                else:
                    requeued_entry, _ = self._enqueue_conn(
                        conn, cohort_id=cohort_id, learner_id=drop_learner, now_ts=now_ts
                    )
                    self._insert_flow_event(
                        conn,
                        cohort_id=cohort_id,
                        learner_id=drop_learner,
                        event_kind="DROP_REVOKED",
                        seat_delta=0,
                        policy_mode=str(original["policy_mode"]),
                        disposition=RULING_SEAT_CONSUMED_REQUEUED,
                        occurred_ts=now_ts,
                        source_release_id=str(original["release_id"]),
                    )
                    ruling = RULING_SEAT_CONSUMED_REQUEUED
                    message = "No free seat remains to restore the enrollment; learner requeued at tail."

            final_row = self._cohort_row(conn, cohort_id)
            final_cohort = self.ledger_db._row_to_cohort(final_row)
            snapshot = self._queue_snapshot_conn(conn, final_cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "REVOKE_DROP",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "cohort_id": cohort_id,
                "learner_id": drop_learner,
                "original_drop_release_id": str(original["release_id"]),
                "ruling": ruling,
                "message": message,
                "basis_promotion": basis_promotion,
                "requeued_entry": requeued_entry,
                "restored_cohort": restored_cohort,
                "hold": hold_dict,
                "queue": snapshot,
                "cohort": final_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "REVOKE_DROP", fingerprint, result, now_ts
            )
            return result

    # ----------------------------------------------------------- hold confirm

    def confirm_hold(
        self,
        *,
        hold_id: str | None = None,
        release_id: str | None = None,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Confirm a pending release and distribute its seat to the FIFO head."""
        now_ts = self._now(now_ts)
        fingerprint = fingerprint_payload(
            {"op": "CONFIRM_HOLD", "hold_id": hold_id, "release_id": release_id}
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached

            if hold_id:
                hold_row = conn.execute(
                    "SELECT * FROM seat_release_holds WHERE hold_id = ?", (str(hold_id),)
                ).fetchone()
            elif release_id:
                hold_row = conn.execute(
                    "SELECT * FROM seat_release_holds WHERE release_id = ?",
                    (str(release_id),),
                ).fetchone()
            else:
                raise WaitlistValidationError("confirm_hold requires hold_id or release_id")
            if hold_row is None:
                raise WaitlistNotFoundError("Unknown seat release hold")

            cohort_id = str(hold_row["cohort_id"])
            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)

            if str(hold_row["status"]) != HOLD_HELD:
                receipt = None
                if hold_row["promotion_receipt_id"]:
                    rrow = conn.execute(
                        "SELECT receipt_json FROM waitlist_promotion_receipts WHERE receipt_id = ?",
                        (str(hold_row["promotion_receipt_id"]),),
                    ).fetchone()
                    receipt = json.loads(str(rrow["receipt_json"])) if rrow else None
                snapshot = self._queue_snapshot_conn(conn, cohort, now_ts)
                result = {
                    "operation": "CONFIRM_HOLD",
                    "replayed": False,
                    "already_resolved": True,
                    "idempotency_key": idempotency_key,
                    "hold": dict(hold_row),
                    "ruling": RULING_PROMOTED_AFTER_CONFIRM if receipt else str(hold_row["status"]),
                    "promotion": receipt,
                    "queue": snapshot,
                    "cohort": cohort.to_dict(),
                }
                self._store_operation(
                    conn, idempotency_key, "CONFIRM_HOLD", fingerprint, result, now_ts
                )
                return result

            promotable, gate_reason = cohort_promotion_gate(
                cohort_status=cohort.cohort_status,
                close_ts=cohort.close_ts,
                now_ts=now_ts,
                config=self.config,
            )
            if not promotable:
                conn.execute(
                    "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                    "resolution_detail = ? WHERE hold_id = ?",
                    (HOLD_BLOCKED_CLOSED, now_ts, gate_reason, hold_row["hold_id"]),
                )
                conn.execute(
                    "UPDATE seat_release_events SET disposition = ? WHERE release_id = ?",
                    ("BLOCKED_CLOSED", hold_row["release_id"]),
                )
                snapshot = self._queue_snapshot_conn(conn, cohort, now_ts)
                result = {
                    "operation": "CONFIRM_HOLD",
                    "replayed": False,
                    "idempotency_key": idempotency_key,
                    "hold": dict(
                        conn.execute(
                            "SELECT * FROM seat_release_holds WHERE hold_id = ?",
                            (hold_row["hold_id"],),
                        ).fetchone()
                    ),
                    "ruling": RULING_BLOCKED_CLOSED,
                    "gate_reason": gate_reason,
                    "promotion": None,
                    "queue": snapshot,
                    "cohort": cohort.to_dict(),
                }
                self._store_operation(
                    conn, idempotency_key, "CONFIRM_HOLD", fingerprint, result, now_ts
                )
                return result

            outcome, status = self._promote_head_conn(
                conn,
                cohort=cohort,
                now_ts=now_ts,
                source_kind=SOURCE_HOLD_CONFIRM,
                source_release_id=str(hold_row["release_id"]),
                policy_mode=POLICY_HOLD_CONFIRM,
                receipt_key=idempotency_key,
            )
            promotion = outcome["receipt"] if status == "promoted" and outcome else None
            if promotion is not None:
                conn.execute(
                    "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                    "promotion_receipt_id = ? WHERE hold_id = ?",
                    (
                        HOLD_CONFIRMED,
                        now_ts,
                        promotion["receipt_id"],
                        hold_row["hold_id"],
                    ),
                )
                conn.execute(
                    "UPDATE seat_release_events SET disposition = ?, promotion_receipt_id = ? "
                    "WHERE release_id = ?",
                    ("PROMOTED", promotion["receipt_id"], hold_row["release_id"]),
                )
                ruling = RULING_PROMOTED_AFTER_CONFIRM
                message = f"Hold confirmed; {promotion['learner_id']} promoted via {promotion['receipt_id']}."
            else:
                reason = outcome.get("reason") if outcome else "queue_empty"
                conn.execute(
                    "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                    "resolution_detail = ? WHERE hold_id = ?",
                    (HOLD_NO_SEAT, now_ts, reason, hold_row["hold_id"]),
                )
                ruling = RULING_HOLD_NO_SEAT
                message = f"Hold confirmed but promotion could not be issued: {reason}."

            final_cohort = self.ledger_db._row_to_cohort(
                self._cohort_row(conn, cohort_id)
            )
            snapshot = self._queue_snapshot_conn(conn, final_cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "CONFIRM_HOLD",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "hold": dict(
                    conn.execute(
                        "SELECT * FROM seat_release_holds WHERE hold_id = ?",
                        (hold_row["hold_id"],),
                    ).fetchone()
                ),
                "ruling": ruling,
                "message": message,
                "promotion": promotion,
                "queue": snapshot,
                "cohort": final_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "CONFIRM_HOLD", fingerprint, result, now_ts
            )
            return result

    def cancel_hold(
        self,
        *,
        hold_id: str,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a HELD release and reverse the seat (hold-centric revoke)."""
        now_ts = self._now(now_ts)
        fingerprint = fingerprint_payload({"op": "CANCEL_HOLD", "hold_id": str(hold_id)})
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            hold_row = conn.execute(
                "SELECT * FROM seat_release_holds WHERE hold_id = ?", (str(hold_id),)
            ).fetchone()
            if hold_row is None:
                raise WaitlistNotFoundError(f"Unknown hold_id: {hold_id}")
            if str(hold_row["status"]) != HOLD_HELD:
                raise WaitlistConflictError(
                    f"Hold {hold_id} is already resolved as {hold_row['status']}"
                )
            cohort_id = str(hold_row["cohort_id"])
            reclaimed, cohort_dict = self._reverse_release_seat_conn(conn, cohort_id, now_ts)
            if reclaimed:
                conn.execute(
                    "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                    "resolution_detail = ? WHERE hold_id = ?",
                    (HOLD_CANCELLED_RESTORED, now_ts, "hold_cancelled", hold_id),
                )
                self._upsert_enrollment(
                    conn,
                    cohort_id=cohort_id,
                    learner_id=str(hold_row["learner_id"]),
                    status=ENROLL_REINSTATED,
                    source="REINSTATE_AFTER_HOLD_CANCEL",
                    now_ts=now_ts,
                )
                ruling = RULING_RESTORED_FROM_HOLD
            else:
                conn.execute(
                    "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                    "resolution_detail = ? WHERE hold_id = ?",
                    (
                        HOLD_CANCELLED_SEAT_CONSUMED,
                        now_ts,
                        "free_pool_empty_at_cancel",
                        hold_id,
                    ),
                )
                self._enqueue_conn(
                    conn, cohort_id=cohort_id, learner_id=str(hold_row["learner_id"]), now_ts=now_ts
                )
                ruling = RULING_SEAT_CONSUMED_REQUEUED
            self._insert_flow_event(
                conn,
                cohort_id=cohort_id,
                learner_id=str(hold_row["learner_id"]),
                event_kind="DROP_REVOKED",
                seat_delta=-1 if reclaimed else 0,
                policy_mode=str(hold_row["policy_mode"]),
                disposition=ruling,
                occurred_ts=now_ts,
                source_release_id=str(hold_row["release_id"]),
                payload={"hold_id": hold_id},
            )
            final_cohort = self.ledger_db._row_to_cohort(self._cohort_row(conn, cohort_id))
            snapshot = self._queue_snapshot_conn(conn, final_cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "CANCEL_HOLD",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "hold_id": hold_id,
                "ruling": ruling,
                "queue": snapshot,
                "cohort": final_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "CANCEL_HOLD", fingerprint, result, now_ts
            )
            return result

    # ----------------------------------------------------- promotion cycle

    def expire_holds(
        self,
        *,
        now_ts: int | None = None,
        cohort_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Sweep HELD releases past ``hold_deadline_ts``.

        The configured ``hold_expiry_action`` decides the ruling:

        * ``PROMOTE_NEXT`` (default): distribute the released seat to the FIFO
          head now (same atomic claim + receipt path as confirm);
        * ``RELEASE_TO_POOL``: close the hold without promotion; the released
          seat was already counted in ``remaining_seats`` and stays in the
          open pool.

        The sweep is naturally idempotent: only ``HELD`` rows are touched, so
        repeated runs never re-resolve a hold or double-promote.
        """
        now_ts = self._now(now_ts)
        with self.ledger_db.immediate_transaction() as conn:
            sql = (
                "SELECT * FROM seat_release_holds WHERE status = 'HELD' "
                "AND hold_deadline_ts IS NOT NULL AND hold_deadline_ts <= ?"
            )
            params: list[Any] = [int(now_ts)]
            if cohort_id:
                sql += " AND cohort_id = ?"
                params.append(str(cohort_id))
            sql += " ORDER BY hold_deadline_ts ASC LIMIT ?"
            params.append(max(1, int(limit)))
            due_rows = conn.execute(sql, tuple(params)).fetchall()

            resolved: list[dict[str, Any]] = []
            promoted_count = 0
            for hold in due_rows:
                cid = str(hold["cohort_id"])
                cohort_row = self._cohort_row(conn, cid)
                if cohort_row is None:
                    continue
                cohort = self.ledger_db._row_to_cohort(cohort_row)
                promotable, gate_reason = cohort_promotion_gate(
                    cohort_status=cohort.cohort_status,
                    close_ts=cohort.close_ts,
                    now_ts=now_ts,
                    config=self.config,
                )
                if not promotable:
                    conn.execute(
                        "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                        "resolution_detail = ? WHERE hold_id = ?",
                        (HOLD_BLOCKED_CLOSED, now_ts, gate_reason, hold["hold_id"]),
                    )
                    conn.execute(
                        "UPDATE seat_release_events SET disposition = ? WHERE release_id = ?",
                        ("BLOCKED_CLOSED", hold["release_id"]),
                    )
                    resolved.append(
                        {"hold_id": hold["hold_id"], "ruling": RULING_BLOCKED_CLOSED,
                         "promotion": None}
                    )
                    continue

                if self.config.hold_expiry_action == "RELEASE_TO_POOL":
                    conn.execute(
                        "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                        "resolution_detail = ? WHERE hold_id = ?",
                        (
                            HOLD_EXPIRED_RELEASED,
                            now_ts,
                            "hold_deadline_released_to_pool",
                            hold["hold_id"],
                        ),
                    )
                    conn.execute(
                        "UPDATE seat_release_events SET disposition = ? WHERE release_id = ?",
                        ("HELD_EXPIRED_RELEASED", hold["release_id"]),
                    )
                    resolved.append(
                        {"hold_id": hold["hold_id"], "ruling": HOLD_EXPIRED_RELEASED,
                         "promotion": None}
                    )
                    continue

                outcome, status = self._promote_head_conn(
                    conn,
                    cohort=cohort,
                    now_ts=now_ts,
                    source_kind=SOURCE_HOLD_EXPIRY,
                    source_release_id=str(hold["release_id"]),
                    policy_mode=POLICY_HOLD_CONFIRM,
                )
                promotion = outcome["receipt"] if status == "promoted" and outcome else None
                if promotion is not None:
                    conn.execute(
                        "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                        "promotion_receipt_id = ? WHERE hold_id = ?",
                        (
                            HOLD_EXPIRED_PROMOTED,
                            now_ts,
                            promotion["receipt_id"],
                            hold["hold_id"],
                        ),
                    )
                    conn.execute(
                        "UPDATE seat_release_events SET disposition = ?, "
                        "promotion_receipt_id = ? WHERE release_id = ?",
                        ("PROMOTED", promotion["receipt_id"], hold["release_id"]),
                    )
                    promoted_count += 1
                    resolved.append(
                        {"hold_id": hold["hold_id"], "ruling": RULING_PROMOTED_AFTER_CONFIRM,
                         "promotion": promotion}
                    )
                else:
                    reason = outcome.get("reason") if outcome else "queue_empty"
                    conn.execute(
                        "UPDATE seat_release_holds SET status = ?, resolved_ts = ?, "
                        "resolution_detail = ? WHERE hold_id = ?",
                        (HOLD_NO_SEAT, now_ts, f"expiry_{reason}", hold["hold_id"]),
                    )
                    resolved.append(
                        {"hold_id": hold["hold_id"], "ruling": RULING_HOLD_NO_SEAT,
                         "promotion": None, "reason": reason}
                    )

            if due_rows:
                ledger_ver = self.ledger_db._bump_version(conn)
            else:
                meta_row = conn.execute(
                    "SELECT meta_value FROM ledger_meta WHERE meta_key = 'ledger_version'"
                ).fetchone()
                ledger_ver = int(meta_row["meta_value"]) if meta_row else 1
            return {
                "operation": "EXPIRE_HOLDS",
                "now_ts": int(now_ts),
                "due_count": len(due_rows),
                "promoted_count": promoted_count,
                "resolved": resolved,
                "ledger_version": ledger_ver,
            }

    def promote_next(
        self,
        cohort_id: str,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Promote exactly the current FIFO head against one free seat."""
        return self.run_promotion_cycle(
            cohort_id=cohort_id,
            now_ts=now_ts,
            max_promotions=1,
            idempotency_key=idempotency_key,
            source_kind=SOURCE_MANUAL_PROMOTE,
        )

    def run_promotion_cycle(
        self,
        *,
        cohort_id: str,
        now_ts: int | None = None,
        max_promotions: int | None = None,
        idempotency_key: str | None = None,
        source_kind: str = SOURCE_CYCLE,
        source_release_id: str | None = None,
    ) -> dict[str, Any]:
        """Promote queued heads while free seats remain (the 补位 sweep).

        Each promotion is an independent hash-chained receipt inside the same
        serialized transaction; the cycle never promotes more candidates than
        there are claimable seats.
        """
        now_ts = self._now(now_ts)
        limit = (
            int(max_promotions)
            if max_promotions is not None
            else int(self.config.max_promotions_per_cycle)
        )
        if limit <= 0:
            raise WaitlistValidationError("max_promotions must be positive")
        fingerprint = fingerprint_payload(
            {
                "op": "PROMOTION_CYCLE",
                "cohort_id": str(cohort_id),
                "max_promotions": limit,
                "source_kind": source_kind,
                "source_release_id": source_release_id,
            }
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)
            promotable, gate_reason = cohort_promotion_gate(
                cohort_status=cohort.cohort_status,
                close_ts=cohort.close_ts,
                now_ts=now_ts,
                config=self.config,
            )
            promotions: list[dict[str, Any]] = []
            skip_reason: str | None = None
            if not promotable:
                skip_reason = gate_reason
            else:
                while len(promotions) < limit:
                    outcome, status = self._promote_head_conn(
                        conn,
                        cohort=cohort,
                        now_ts=now_ts,
                        source_kind=source_kind,
                        source_release_id=source_release_id,
                        policy_mode=self.config.default_release_policy,
                    )
                    if status == "promoted" and outcome is not None:
                        promotions.append(outcome["receipt"])
                        # Refresh the in-tx cohort counters for the next claim.
                        cohort = self.ledger_db._row_to_cohort(
                            self._cohort_row(conn, cohort_id)
                        )
                    else:
                        skip_reason = status if status != "promoted" else None
                        if outcome and outcome.get("reason"):
                            skip_reason = str(outcome["reason"])
                        break
            final_cohort = self.ledger_db._row_to_cohort(self._cohort_row(conn, cohort_id))
            snapshot = self._queue_snapshot_conn(conn, final_cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            if not promotable:
                ruling = RULING_BLOCKED_CLOSED
            elif promotions:
                ruling = RULING_PROMOTED_NEXT if len(promotions) == 1 else "PROMOTED_CYCLE"
            else:
                ruling = RULING_NO_PROMOTION
            result = {
                "operation": "PROMOTION_CYCLE",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "cohort_id": cohort_id,
                "ruling": ruling,
                "gate_reason": gate_reason,
                "skip_reason": skip_reason,
                "promoted_count": len(promotions),
                "promotions": promotions,
                "queue": snapshot,
                "cohort": final_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(
                conn, idempotency_key, "PROMOTION_CYCLE", fingerprint, result, now_ts
            )
            return result

    def seat_entry(
        self,
        *,
        cohort_id: str,
        delta_seats: int,
        now_ts: int | None = None,
        idempotency_key: str | None = None,
        expected_version: int | None = None,
        trigger_promotion: bool | None = None,
        max_promotions: int | None = None,
    ) -> dict[str, Any]:
        """Atomic remaining-seat entry (余座入口) with optional FIFO 补位.

        Applies the inventory delta with optimistic version checking and, when
        enabled, runs the promotion cycle inside the same transaction so the
        newly entered seats are handed to the waitlist without a gap.
        """
        now_ts = self._now(now_ts)
        delta = int(delta_seats)
        if delta == 0:
            raise WaitlistValidationError("delta_seats must be non-zero")
        should_trigger = (
            self.config.promote_on_seat_entry if trigger_promotion is None else bool(trigger_promotion)
        )
        fingerprint = fingerprint_payload(
            {
                "op": "SEAT_ENTRY",
                "cohort_id": str(cohort_id),
                "delta_seats": delta,
                "expected_version": expected_version,
                "trigger_promotion": should_trigger,
                "max_promotions": max_promotions,
            }
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            cohort_row = self._cohort_row(conn, cohort_id)
            if cohort_row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(cohort_row)
            if expected_version is not None and cohort.version != int(expected_version):
                raise LedgerConflictError(
                    f"Cohort {cohort_id} version mismatch: expected {expected_version}, "
                    f"got {cohort.version}"
                )
            new_remaining = int(cohort.remaining_seats) + delta
            if new_remaining < 0 or new_remaining > int(cohort.seat_capacity):
                raise LedgerConflictError(
                    f"Seat entry out of bounds for {cohort_id}: {new_remaining} "
                    f"not in [0, {cohort.seat_capacity}]"
                )
            closed = {s.upper() for s in self.config.closed_statuses}
            if new_remaining == 0:
                next_status = "FULL"
            elif str(cohort.cohort_status).upper() in closed:
                next_status = cohort.cohort_status
            else:
                next_status = "OPEN"
            conn.execute(
                "UPDATE cohort_inventory SET remaining_seats = ?, cohort_status = ?, "
                "version = version + 1, updated_ts = ? WHERE cohort_id = ?",
                (new_remaining, next_status, now_ts, cohort_id),
            )
            flow_id = self._insert_flow_event(
                conn,
                cohort_id=cohort_id,
                learner_id="",
                event_kind="SEAT_REFILL",
                seat_delta=delta,
                policy_mode=self.config.default_release_policy,
                disposition="SEAT_ENTRY_APPLIED",
                occurred_ts=now_ts,
                version_before=cohort.version,
                version_after=cohort.version + 1,
                remaining_before=cohort.remaining_seats,
                remaining_after=new_remaining,
                payload={"expected_version": expected_version},
            )

            promotions: list[dict[str, Any]] = []
            skip_reason: str | None = None
            gate_reason = "promotable"
            if should_trigger:
                promotable, gate_reason = cohort_promotion_gate(
                    cohort_status=next_status,
                    close_ts=cohort.close_ts,
                    now_ts=now_ts,
                    config=self.config,
                )
                limit = int(max_promotions or self.config.max_promotions_per_cycle)
                current = self.ledger_db._row_to_cohort(self._cohort_row(conn, cohort_id))
                if not promotable:
                    skip_reason = gate_reason
                else:
                    while len(promotions) < limit:
                        outcome, status = self._promote_head_conn(
                            conn,
                            cohort=current,
                            now_ts=now_ts,
                            source_kind=SOURCE_SEAT_ENTRY,
                            source_release_id=flow_id,
                            policy_mode=self.config.default_release_policy,
                        )
                        if status == "promoted" and outcome is not None:
                            promotions.append(outcome["receipt"])
                            current = self.ledger_db._row_to_cohort(
                                self._cohort_row(conn, cohort_id)
                            )
                        else:
                            skip_reason = str(outcome.get("reason") if outcome else status)
                            break

            final_cohort = self.ledger_db._row_to_cohort(self._cohort_row(conn, cohort_id))
            snapshot = self._queue_snapshot_conn(conn, final_cohort, now_ts)
            ledger_ver = self.ledger_db._bump_version(conn)
            blocked = skip_reason is not None and (
                skip_reason == "enrollment_window_closed" or "not_promotable" in skip_reason
            )
            if blocked:
                ruling = RULING_BLOCKED_CLOSED
            elif promotions:
                ruling = RULING_PROMOTED_NEXT if len(promotions) == 1 else "PROMOTED_CYCLE"
            else:
                ruling = RULING_NO_PROMOTION
            result = {
                "operation": "SEAT_ENTRY",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "cohort_id": cohort_id,
                "adjustment": {
                    "delta_seats": delta,
                    "remaining_before": int(cohort.remaining_seats),
                    "remaining_after": new_remaining,
                    "cohort_version_before": int(cohort.version),
                    "cohort_version_after": int(cohort.version) + 1,
                    "flow_id": flow_id,
                },
                "ruling": ruling,
                "gate_reason": gate_reason,
                "skip_reason": skip_reason,
                "promoted_count": len(promotions),
                "promotions": promotions,
                "queue": snapshot,
                "cohort": final_cohort.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(conn, idempotency_key, "SEAT_ENTRY", fingerprint, result, now_ts)
            return result

    def set_cohort_status(
        self,
        *,
        cohort_id: str,
        cohort_status: str,
        now_ts: int | None = None,
        expected_version: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Mark a cohort OPEN / FULL / CANCELLED / STOPPED (停开 / 复开)."""
        now_ts = self._now(now_ts)
        status = str(cohort_status).strip().upper()
        if not status or len(status) > 32:
            raise WaitlistValidationError("cohort_status must be a non-empty token")
        fingerprint = fingerprint_payload(
            {
                "op": "SET_STATUS",
                "cohort_id": str(cohort_id),
                "status": status,
                "expected_version": expected_version,
            }
        )
        with self.ledger_db.immediate_transaction() as conn:
            if idempotency_key:
                cached = self._cached_operation(conn, idempotency_key, fingerprint)
                if cached is not None:
                    cached["replayed"] = True
                    return cached
            row = self._cohort_row(conn, cohort_id)
            if row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(row)
            if expected_version is not None and cohort.version != int(expected_version):
                raise LedgerConflictError(
                    f"Cohort {cohort_id} version mismatch: expected {expected_version}, "
                    f"got {cohort.version}"
                )
            conn.execute(
                "UPDATE cohort_inventory SET cohort_status = ?, version = version + 1, "
                "updated_ts = ? WHERE cohort_id = ?",
                (status, now_ts, cohort_id),
            )
            updated = self.ledger_db._row_to_cohort(self._cohort_row(conn, cohort_id))
            ledger_ver = self.ledger_db._bump_version(conn)
            result = {
                "operation": "SET_COHORT_STATUS",
                "replayed": False,
                "idempotency_key": idempotency_key,
                "cohort": updated.to_dict(),
                "ledger_version": ledger_ver,
            }
            self._store_operation(conn, idempotency_key, "SET_COHORT_STATUS", fingerprint, result, now_ts)
            return result

    # ------------------------------------------------------------- reads

    def queue_snapshot(self, cohort_id: str, now_ts: int | None = None) -> dict[str, Any]:
        now_ts = self._now(now_ts)
        with self.ledger_db._connect() as conn:
            row = self._cohort_row(conn, cohort_id)
            if row is None:
                raise WaitlistNotFoundError(f"Unknown cohort_id: {cohort_id}")
            cohort = self.ledger_db._row_to_cohort(row)
            return self._queue_snapshot_conn(conn, cohort, now_ts)

    def list_promotion_receipts(
        self, cohort_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.ledger_db._connect() as conn:
            if cohort_id:
                rows = conn.execute(
                    "SELECT receipt_json FROM waitlist_promotion_receipts WHERE cohort_id = ? "
                    "ORDER BY receipt_no DESC LIMIT ?",
                    (str(cohort_id), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT receipt_json FROM waitlist_promotion_receipts "
                    "ORDER BY created_ts DESC, receipt_id DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [json.loads(str(r["receipt_json"])) for r in rows]

    def list_holds(
        self, cohort_id: str | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if cohort_id:
            clauses.append("cohort_id = ?")
            params.append(str(cohort_id))
        if status:
            clauses.append("status = ?")
            params.append(str(status).upper())
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, int(limit)))
        with self.ledger_db._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM seat_release_holds{where} ORDER BY created_ts DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_release_events(
        self, cohort_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.ledger_db._connect() as conn:
            if cohort_id:
                rows = conn.execute(
                    "SELECT * FROM seat_release_events WHERE cohort_id = ? "
                    "ORDER BY occurred_ts DESC, created_ts DESC LIMIT ?",
                    (str(cohort_id), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM seat_release_events ORDER BY occurred_ts DESC "
                    "LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["payload"] = json.loads(str(item.pop("payload_json")))
                except (TypeError, ValueError):
                    item["payload"] = {}
                results.append(item)
            return results

    # ---------------------------------------------------------- verification

    def verify_receipt(self, receipt_id: str) -> VerificationReport:
        """Recompute the hash chain and cross-check the ledger state."""
        checks: list[VerificationCheck] = []
        with self.ledger_db._connect() as conn:
            row = conn.execute(
                "SELECT * FROM waitlist_promotion_receipts WHERE receipt_id = ?",
                (str(receipt_id),),
            ).fetchone()
            if row is None:
                checks.append(
                    VerificationCheck(
                        "receipt_exists", False, "receipt row present", "missing",
                        "No promotion receipt with this id",
                    )
                )
                return VerificationReport(
                    receipt_id=str(receipt_id),
                    valid=False,
                    receipt_hash_valid=False,
                    chain_valid=False,
                    state_consistent=False,
                    checks=tuple(checks),
                )

            payload = json.loads(str(row["receipt_json"]))
            stored_hash = str(row["receipt_hash"])
            material = {k: v for k, v in payload.items() if k != "receipt_hash"}
            recomputed = receipt_hash(material)
            hash_ok = recomputed == stored_hash == payload.get("receipt_hash")
            checks.append(
                VerificationCheck(
                    "receipt_hash",
                    hash_ok,
                    f"sha256 match {stored_hash[:12]}...",
                    f"recomputed {recomputed[:12]}...",
                    "Canonical receipt material hash",
                )
            )

            # Walk the per-cohort chain backwards and re-verify every node.
            chain_ok = True
            chain_detail = "genesis receipt"
            cursor_id: str | None = str(row["receipt_id"])
            visited = 0
            while cursor_id and visited < 10000:
                node = conn.execute(
                    "SELECT * FROM waitlist_promotion_receipts WHERE receipt_id = ?",
                    (cursor_id,),
                ).fetchone()
                if node is None:
                    chain_ok = False
                    chain_detail = f"missing chain node {cursor_id}"
                    break
                node_payload = json.loads(str(node["receipt_json"]))
                node_material = {k: v for k, v in node_payload.items() if k != "receipt_hash"}
                node_hash_ok = receipt_hash(node_material) == str(node["receipt_hash"])
                if not node_hash_ok:
                    chain_ok = False
                    chain_detail = f"hash mismatch at {cursor_id}"
                    break
                if node["prev_receipt_id"]:
                    prev = conn.execute(
                        "SELECT receipt_hash FROM waitlist_promotion_receipts WHERE receipt_id = ?",
                        (str(node["prev_receipt_id"]),),
                    ).fetchone()
                    if prev is None or str(prev["receipt_hash"]) != str(node["prev_receipt_hash"]):
                        chain_ok = False
                        chain_detail = f"broken link at {cursor_id}"
                        break
                    if str(prev["receipt_hash"]) != str(node_payload.get("prev_receipt_hash")):
                        chain_ok = False
                        chain_detail = f"payload link mismatch at {cursor_id}"
                        break
                elif node["prev_receipt_hash"] is not None:
                    chain_ok = False
                    chain_detail = f"genesis {cursor_id} carries a prev hash"
                    break
                cursor_id = node["prev_receipt_id"] if node["prev_receipt_id"] else None
                visited += 1
            checks.append(
                VerificationCheck(
                    "hash_chain",
                    chain_ok,
                    "all predecessor hashes link and verify",
                    chain_detail,
                    f"walked {visited} receipt(s)",
                )
            )

            # Entry linkage + single-promotion guard.
            entry = conn.execute(
                "SELECT * FROM waitlist_entries WHERE entry_id = ?",
                (str(row["entry_id"]),),
            ).fetchone()
            entry_ok = (
                entry is not None
                and str(entry["status"]) == ENTRY_PROMOTED
                and str(entry["promotion_receipt_id"]) == str(row["receipt_id"])
                and str(entry["learner_id"]) == str(row["learner_id"])
                and int(entry["queue_seq"]) == int(row["queue_seq"])
            )
            dup_count = conn.execute(
                "SELECT COUNT(*) AS c FROM waitlist_promotion_receipts WHERE entry_id = ?",
                (str(row["entry_id"]),),
            ).fetchone()["c"]
            single_ok = int(dup_count) == 1
            checks.append(
                VerificationCheck(
                    "entry_promotion_link",
                    bool(entry_ok and single_ok),
                    "entry PROMOTED -> this receipt, exactly one receipt per entry",
                    f"entry={'found' if entry else 'missing'}, receipts_for_entry={dup_count}",
                )
            )

            # Source release linkage (drop basis must exist and point back).
            source_ok = True
            source_detail = "no source release"
            src_id = row["source_release_id"]
            if src_id:
                src = conn.execute(
                    "SELECT * FROM seat_release_events WHERE release_id = ?",
                    (str(src_id),),
                ).fetchone()
                if src is None:
                    source_ok = False
                    source_detail = f"source event {src_id} missing"
                elif str(row["source_kind"]) == SOURCE_DROP_RELEASE:
                    back = str(src["promotion_receipt_id"]) if src["promotion_receipt_id"] else None
                    if back != str(row["receipt_id"]):
                        source_ok = False
                        source_detail = (
                            f"drop event {src_id} links receipt {back}, "
                            f"expected {row['receipt_id']}"
                        )
                    else:
                        source_detail = f"drop {src_id} -> {row['receipt_id']}"
                else:
                    source_detail = f"source {row['source_kind']} {src_id} present"
            checks.append(
                VerificationCheck(
                    "source_release_basis",
                    source_ok,
                    "release event exists and links the receipt",
                    source_detail,
                )
            )

            cohort = conn.execute(
                "SELECT cohort_id FROM cohort_inventory WHERE cohort_id = ?",
                (str(row["cohort_id"]),),
            ).fetchone()
            cohort_ok = cohort is not None
            checks.append(
                VerificationCheck(
                    "cohort_exists",
                    cohort_ok,
                    f"cohort {row['cohort_id']} present in inventory",
                    "present" if cohort else "missing",
                )
            )

            state_consistent = bool(entry_ok and single_ok and source_ok and cohort_ok)
            valid = bool(hash_ok and chain_ok and state_consistent)
            return VerificationReport(
                receipt_id=str(receipt_id),
                valid=valid,
                receipt_hash_valid=bool(hash_ok),
                chain_valid=bool(chain_ok),
                state_consistent=state_consistent,
                checks=tuple(checks),
                receipt=payload,
            )

    def verify_cohort_receipts(self, cohort_id: str) -> dict[str, Any]:
        receipts = self.list_promotion_receipts(cohort_id=cohort_id, limit=10000)
        reports = [self.verify_receipt(str(r["receipt_id"])).to_dict() for r in receipts]
        return {
            "cohort_id": cohort_id,
            "receipt_count": len(reports),
            "all_valid": all(r["valid"] for r in reports) if reports else True,
            "reports": reports,
        }
