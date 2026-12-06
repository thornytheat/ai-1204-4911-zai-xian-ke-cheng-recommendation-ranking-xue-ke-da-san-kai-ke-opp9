"""Tests for M8 waitlist_promotion: FIFO queue, adjudication policies,
idempotent same-number retries, closed/cancelled gating, concurrency safety,
hash-chained verifiable receipts, and HTTP/CLI surfaces."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from http import HTTPStatus
from pathlib import Path

from course_feed_ranker.api import CourseRankerApp, dispatch
from course_feed_ranker.cli import bootstrap_service, main as cli_main
from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB, LedgerConflictError
from course_feed_ranker.waitlist_promotion import (
    IdempotencyKeyConflictError,
    WaitlistClosedError,
    WaitlistConflictError,
    WaitlistFullError,
    WaitlistNotFoundError,
    WaitlistPolicyConfig,
    WaitlistPromotionService,
)

NOW_TS = 1796400000


def cohort_payload(
    cid: str,
    *,
    remaining: int,
    capacity: int = 10,
    close_ts: int = NOW_TS + 86400,
    open_ts: int = NOW_TS - 86400,
    status: str | None = None,
) -> dict:
    payload = {
        "cohort_id": cid,
        "course_id": f"CRS-{cid}",
        "title": f"Cohort {cid}",
        "subject": "computer_science",
        "instructor_id": f"INS-{cid}",
        "is_newcomer": False,
        "seat_capacity": capacity,
        "remaining_seats": remaining,
        "open_ts": open_ts,
        "close_ts": close_ts,
        "course_hours": 20.0,
        "weekly_hours_required": 4.0,
        "prerequisites": {},
        "head_logits": [1.0],
    }
    if status is not None:
        payload["cohort_status"] = status
    return payload


class WaitlistTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "waitlist.sqlite3"
        self.db = CohortLedgerDB(self.db_path)
        self.svc = WaitlistPromotionService(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def seed_full_cohort(
        self, cid: str, *, learners: list[str] | None = None, capacity: int = 5
    ) -> None:
        self.db.upsert_cohort(
            cohort_payload(cid, remaining=0, capacity=capacity), NOW_TS
        )
        for learner in learners or [f"E{i}" for i in range(capacity)]:
            self.svc.seed_enrollment(cid, learner, NOW_TS)

    def join(self, cid: str, learner: str, key: str | None = None, ts: int = NOW_TS):
        return self.svc.join_waitlist(
            cohort_id=cid, learner_id=learner, now_ts=ts, idempotency_key=key
        )


class TestFifoQueue(WaitlistTestBase):
    def test_join_assigns_stable_fifo_ordinals(self) -> None:
        self.db.upsert_cohort(cohort_payload("C-Q", remaining=0), NOW_TS)
        r1 = self.join("C-Q", "W1", "K-J1")
        r2 = self.join("C-Q", "W2", "K-J2")
        r3 = self.join("C-Q", "W3", "K-J3")
        self.assertEqual([r1["entry"]["queue_seq"], r2["entry"]["queue_seq"], r3["entry"]["queue_seq"]], [1, 2, 3])
        snap = self.svc.queue_snapshot("C-Q", NOW_TS)
        self.assertEqual(snap["waiting_count"], 3)
        self.assertEqual(
            [e["learner_id"] for e in snap["entries"] if e["status"] == "WAITING"],
            ["W1", "W2", "W3"],
        )
        self.assertEqual([e["current_waiting_rank"] for e in snap["entries"]], [1, 2, 3])

    def test_duplicate_active_entry_keeps_original_position(self) -> None:
        self.db.upsert_cohort(cohort_payload("C-DUP", remaining=0), NOW_TS)
        first = self.join("C-DUP", "W1", "K-1")
        again = self.join("C-DUP", "W1", "K-2")
        self.assertTrue(again["duplicate_active_entry"])
        self.assertEqual(again["entry"]["entry_id"], first["entry"]["entry_id"])
        self.assertEqual(again["entry"]["queue_seq"], 1)
        self.assertEqual(self.svc.queue_snapshot("C-DUP")["waiting_count"], 1)

    def test_cancel_entry_removes_from_queue_without_renumbering(self) -> None:
        self.db.upsert_cohort(cohort_payload("C-CAN", remaining=0), NOW_TS)
        self.join("C-CAN", "W1")
        self.join("C-CAN", "W2")
        self.svc.cancel_waitlist_entry(cohort_id="C-CAN", learner_id="W1", now_ts=NOW_TS)
        snap = self.svc.queue_snapshot("C-CAN", NOW_TS)
        waiting = [e for e in snap["entries"] if e["status"] == "WAITING"]
        self.assertEqual([e["learner_id"] for e in waiting], ["W2"])
        # Stable ordinal is preserved (W2 stays seq 2), so no rewrite of order.
        self.assertEqual(waiting[0]["queue_seq"], 2)


class TestImmediateDropPromotion(WaitlistTestBase):
    def test_drop_promotes_head_with_verifiable_receipt(self) -> None:
        self.seed_full_cohort("C1", learners=["A", "B", "C", "D", "E"])
        self.join("C1", "W1", "J1")
        self.join("C1", "W2", "J2")

        result = self.svc.drop_enrollment(
            cohort_id="C1", learner_id="A", now_ts=NOW_TS + 10, idempotency_key="DROP-1"
        )
        self.assertEqual(result["ruling"], "PROMOTED_NEXT")
        receipt = result["promotion"]
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["receipt_id"], "WPR-C1-0001")
        self.assertEqual(receipt["learner_id"], "W1")
        self.assertEqual(receipt["queue_seq"], 1)
        self.assertEqual(receipt["source_release_id"], result["drop_release_id"])
        self.assertEqual(receipt["policy_mode"], "IMMEDIATE_PROMOTE")
        # Fused drop+promote is net seat-conserving on a full cohort.
        self.assertEqual(result["cohort"]["remaining_seats"], 0)
        self.assertEqual(result["cohort"]["cohort_status"], "FULL")
        self.assertGreater(result["cohort"]["version"], 1)

        report = self.svc.verify_receipt(receipt["receipt_id"])
        self.assertTrue(report.valid, [c.to_dict() for c in report.checks])
        self.assertTrue(report.receipt_hash_valid and report.chain_valid and report.state_consistent)

        snap = self.svc.queue_snapshot("C1", NOW_TS + 11)
        statuses = {e["learner_id"]: e["status"] for e in snap["entries"]}
        self.assertEqual(statuses["W1"], "PROMOTED")
        self.assertEqual(statuses["W2"], "WAITING")
        self.assertEqual(snap["promoted_count"], 1)

    def test_drop_with_empty_waitlist_releases_seat_without_receipt(self) -> None:
        self.seed_full_cohort("C-NQ", learners=["A", "B"])
        result = self.svc.drop_enrollment(
            cohort_id="C-NQ", learner_id="A", now_ts=NOW_TS, idempotency_key="DROP-NQ"
        )
        self.assertEqual(result["ruling"], "NO_WAITLIST")
        self.assertIsNone(result["promotion"])
        self.assertEqual(result["cohort"]["remaining_seats"], 1)
        receipts = self.svc.list_promotion_receipts("C-NQ")
        self.assertEqual(receipts, [])
        events = self.svc.list_release_events("C-NQ")
        self.assertEqual(events[0]["disposition"], "NO_WAITLIST")

        # A later promotion cycle fills the released seat from the queue.
        self.join("C-NQ", "W9", "J-W9")
        cycle = self.svc.run_promotion_cycle(cohort_id="C-NQ", now_ts=NOW_TS + 5)
        self.assertEqual(cycle["promoted_count"], 1)
        self.assertEqual(cycle["promotions"][0]["learner_id"], "W9")
        self.assertEqual(cycle["cohort"]["remaining_seats"], 0)

    def test_same_number_retry_returns_original_receipt_and_keeps_next_candidate(self) -> None:
        self.seed_full_cohort("C-IDEM", learners=["A", "B", "C"])
        self.join("C-IDEM", "W1", "J1")
        self.join("C-IDEM", "W2", "J2")
        self.join("C-IDEM", "W3", "J3")

        first = self.svc.drop_enrollment(
            cohort_id="C-IDEM", learner_id="A", now_ts=NOW_TS + 1, idempotency_key="NUM-1001"
        )
        original_id = first["promotion"]["receipt_id"]
        original_hash = first["promotion"]["receipt_hash"]

        # Retry with the same number at a much later timestamp.
        retry = self.svc.drop_enrollment(
            cohort_id="C-IDEM", learner_id="A", now_ts=NOW_TS + 10_000, idempotency_key="NUM-1001"
        )
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["promotion"]["receipt_id"], original_id)
        self.assertEqual(retry["promotion"]["receipt_hash"], original_hash)
        self.assertEqual(len(self.svc.list_promotion_receipts("C-IDEM")), 1)

        # The next drop promotes W2 at stable ordinal 2 — the queue was not
        # rewritten or advanced by the retry.
        second = self.svc.drop_enrollment(
            cohort_id="C-IDEM", learner_id="B", now_ts=NOW_TS + 2, idempotency_key="NUM-1002"
        )
        self.assertEqual(second["promotion"]["learner_id"], "W2")
        self.assertEqual(second["promotion"]["queue_seq"], 2)
        self.assertEqual(second["promotion"]["receipt_id"], "WPR-C-IDEM-0002")
        receipts = self.svc.list_promotion_receipts("C-IDEM")
        self.assertEqual([r["learner_id"] for r in receipts], ["W2", "W1"])  # DESC by receipt_no

    def test_same_key_reused_with_different_payload_is_conflict(self) -> None:
        self.seed_full_cohort("C-KEY", learners=["A"])
        self.join("C-KEY", "W1")
        self.svc.drop_enrollment(
            cohort_id="C-KEY", learner_id="A", now_ts=NOW_TS, idempotency_key="DUP-KEY"
        )
        with self.assertRaises(IdempotencyKeyConflictError):
            self.svc.drop_enrollment(
                cohort_id="C-KEY", learner_id="B", now_ts=NOW_TS, idempotency_key="DUP-KEY"
            )

    def test_second_drop_of_same_enrollment_with_new_key_conflicts(self) -> None:
        self.seed_full_cohort("C-TWODROP", learners=["A"])
        self.join("C-TWODROP", "W1")
        self.svc.drop_enrollment(
            cohort_id="C-TWODROP", learner_id="A", now_ts=NOW_TS, idempotency_key="K1"
        )
        with self.assertRaises(WaitlistConflictError):
            self.svc.drop_enrollment(
                cohort_id="C-TWODROP", learner_id="A", now_ts=NOW_TS + 1, idempotency_key="K2"
            )

    def test_unknown_cohort_raises_not_found(self) -> None:
        with self.assertRaises(WaitlistNotFoundError):
            self.svc.join_waitlist(cohort_id="NOPE", learner_id="W", now_ts=NOW_TS)


class TestLateDropRevocation(WaitlistTestBase):
    def test_revoke_after_final_promotion_requeues_dropper_at_tail(self) -> None:
        self.seed_full_cohort("C-REV", learners=["A", "B", "C", "D", "E"])
        self.join("C-REV", "W1", "J1")
        self.join("C-REV", "W2", "J2")
        self.join("C-REV", "W3", "J3")
        drop = self.svc.drop_enrollment(
            cohort_id="C-REV", learner_id="A", now_ts=NOW_TS + 10, idempotency_key="DROP-A"
        )
        promoted_receipt = drop["promotion"]["receipt_id"]

        revoke = self.svc.revoke_drop(
            cohort_id="C-REV", learner_id="A", now_ts=NOW_TS + 20, idempotency_key="REV-A"
        )
        self.assertEqual(revoke["ruling"], "PROMOTION_FINAL_REQUEUED_TAIL")
        self.assertEqual(revoke["basis_promotion"]["receipt_id"], promoted_receipt)
        self.assertEqual(revoke["requeued_entry"]["learner_id"], "A")
        self.assertEqual(revoke["requeued_entry"]["queue_seq"], 4)

        order = [
            e["learner_id"]
            for e in self.svc.queue_snapshot("C-REV", NOW_TS + 21)["entries"]
            if e["status"] == "WAITING"
        ]
        self.assertEqual(order, ["W2", "W3", "A"])

        # The issued receipt is untouched and still verifies.
        report = self.svc.verify_receipt(promoted_receipt)
        self.assertTrue(report.valid)
        self.assertEqual(len(self.svc.list_promotion_receipts("C-REV")), 1)

        # Revoke retry with the same number replays the same verdict.
        retry = self.svc.revoke_drop(
            cohort_id="C-REV", learner_id="A", now_ts=NOW_TS + 30, idempotency_key="REV-A"
        )
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["ruling"], "PROMOTION_FINAL_REQUEUED_TAIL")
        # No duplicate tail entry was created by the retry.
        a_entries = [
            e for e in self.svc.queue_snapshot("C-REV")["entries"] if e["learner_id"] == "A"
        ]
        self.assertEqual(len(a_entries), 1)

    def test_revoke_after_promotion_honored_via_preexisting_free_seat(self) -> None:
        # Capacity 6 with 5 enrolled and 1 free seat before the drop.
        self.db.upsert_cohort(cohort_payload("C-FREE", remaining=1, capacity=6), NOW_TS)
        for learner in ["A", "B", "C", "D", "E"]:
            self.svc.seed_enrollment("C-FREE", learner, NOW_TS)
        self.join("C-FREE", "W1")
        drop = self.svc.drop_enrollment(
            cohort_id="C-FREE", learner_id="A", now_ts=NOW_TS + 1, idempotency_key="D"
        )
        self.assertEqual(drop["promotion"]["learner_id"], "W1")
        # Net remaining after fused drop+promote equals the original 1 free seat.
        self.assertEqual(drop["cohort"]["remaining_seats"], 1)

        revoke = self.svc.revoke_drop(
            cohort_id="C-FREE", learner_id="A", now_ts=NOW_TS + 2, idempotency_key="R"
        )
        self.assertEqual(revoke["ruling"], "RESTORED_VIA_FREE_SEAT")
        self.assertEqual(revoke["cohort"]["remaining_seats"], 0)
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        try:
            status_a = conn.execute(
                "SELECT status FROM cohort_enrollments WHERE enrollment_id = ?",
                ("ENR-C-FREE-A",),
            ).fetchone()[0]
            status_w1 = conn.execute(
                "SELECT status FROM cohort_enrollments WHERE enrollment_id = ?",
                ("ENR-C-FREE-W1",),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(status_a, "REINSTATED")
        self.assertEqual(status_w1, "PROMOTED")


class TestHoldConfirmationPolicy(WaitlistTestBase):
    def test_hold_then_confirm_promotes_head(self) -> None:
        self.seed_full_cohort("C-HOLD", learners=["A", "B", "C"])
        self.join("C-HOLD", "W1", "J1")
        self.join("C-HOLD", "W2", "J2")
        drop = self.svc.drop_enrollment(
            cohort_id="C-HOLD", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="DH1",
        )
        self.assertEqual(drop["ruling"], "HELD_PENDING_CONFIRM")
        self.assertIsNone(drop["promotion"])
        self.assertEqual(drop["hold"]["status"], "HELD")
        self.assertEqual(drop["cohort"]["remaining_seats"], 1)

        confirm = self.svc.confirm_hold(
            hold_id=drop["hold"]["hold_id"], now_ts=NOW_TS + 10, idempotency_key="CH1"
        )
        self.assertEqual(confirm["ruling"], "PROMOTED_AFTER_CONFIRM")
        self.assertEqual(confirm["promotion"]["learner_id"], "W1")
        self.assertEqual(confirm["promotion"]["policy_mode"], "HOLD_CONFIRM")
        self.assertEqual(confirm["hold"]["status"], "CONFIRMED_PROMOTED")
        self.assertTrue(self.svc.verify_cohort_receipts("C-HOLD")["all_valid"])

        retry = self.svc.confirm_hold(
            hold_id=drop["hold"]["hold_id"], now_ts=NOW_TS + 20, idempotency_key="CH1"
        )
        self.assertTrue(retry["replayed"])
        self.assertEqual(
            retry["promotion"]["receipt_id"], confirm["promotion"]["receipt_id"]
        )

    def test_revoke_before_confirm_restores_drop_and_reverses_seat(self) -> None:
        self.seed_full_cohort("C-HREV", learners=["A", "B", "C"])
        self.join("C-HREV", "W1")
        drop = self.svc.drop_enrollment(
            cohort_id="C-HREV", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="DA",
        )
        revoke = self.svc.revoke_drop(
            cohort_id="C-HREV", learner_id="A", now_ts=NOW_TS + 5, idempotency_key="RA"
        )
        self.assertEqual(revoke["ruling"], "RESTORED_FROM_HOLD")
        self.assertEqual(revoke["cohort"]["remaining_seats"], 0)
        self.assertIsNone(revoke["basis_promotion"])
        holds = self.svc.list_holds("C-HREV")
        self.assertEqual(holds[0]["status"], "CANCELLED_RESTORED")
        self.assertEqual(self.svc.list_promotion_receipts("C-HREV"), [])

    def test_hold_confirm_without_queue_marks_unfulfillable(self) -> None:
        self.seed_full_cohort("C-HNQ", learners=["A"])
        drop = self.svc.drop_enrollment(
            cohort_id="C-HNQ", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="D",
        )
        confirm = self.svc.confirm_hold(hold_id=drop["hold"]["hold_id"], now_ts=NOW_TS + 1)
        self.assertEqual(confirm["ruling"], "HOLD_UNFULFILLABLE_NO_SEAT")
        self.assertIsNone(confirm["promotion"])
        self.assertEqual(confirm["hold"]["status"], "UNFULFILLABLE_NO_SEAT")

    def test_unknown_policy_raises_validation_error(self) -> None:
        self.seed_full_cohort("C-POL", learners=["A"])
        with self.assertRaises(ValueError):
            self.svc.drop_enrollment(
                cohort_id="C-POL", learner_id="A", now_ts=NOW_TS, policy_mode="WHATEVER"
            )

    def test_held_seat_taken_by_new_student_before_confirm_is_adjudicated(self) -> None:
        # The released seat is freely contestable while held: a new learner
        # takes it through the direct entry before confirmation.
        self.seed_full_cohort("C-HRACE", learners=["A", "B", "C"], capacity=3)
        self.join("C-HRACE", "W1", "J1")
        drop = self.svc.drop_enrollment(
            cohort_id="C-HRACE", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="D",
        )
        self.assertEqual(drop["cohort"]["remaining_seats"], 1)

        taken = self.svc.enroll_direct(
            cohort_id="C-HRACE", learner_id="NEW", now_ts=NOW_TS + 1,
            idempotency_key="E1",
        )
        self.assertEqual(taken["cohort"]["remaining_seats"], 0)

        confirm = self.svc.confirm_hold(
            hold_id=drop["hold"]["hold_id"], now_ts=NOW_TS + 2
        )
        self.assertEqual(confirm["ruling"], "HOLD_UNFULFILLABLE_NO_SEAT")
        self.assertIsNone(confirm["promotion"])
        self.assertEqual(confirm["hold"]["status"], "UNFULFILLABLE_NO_SEAT")
        # No receipt was issued for the consumed release.
        self.assertEqual(self.svc.list_promotion_receipts("C-HRACE"), [])

    def test_revoke_held_release_after_seat_consumed_requeues_dropper(self) -> None:
        self.seed_full_cohort("C-HRACE2", learners=["A", "B", "C"], capacity=3)
        self.join("C-HRACE2", "W1")
        drop = self.svc.drop_enrollment(
            cohort_id="C-HRACE2", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="D",
        )
        self.svc.enroll_direct(
            cohort_id="C-HRACE2", learner_id="NEW", now_ts=NOW_TS + 1
        )
        revoke = self.svc.revoke_drop(
            cohort_id="C-HRACE2", learner_id="A", now_ts=NOW_TS + 2,
            idempotency_key="R",
        )
        self.assertEqual(revoke["ruling"], "SEAT_CONSUMED_REQUEUED_TAIL")
        self.assertEqual(revoke["requeued_entry"]["learner_id"], "A")
        order = [
            e["learner_id"]
            for e in self.svc.queue_snapshot("C-HRACE2", NOW_TS + 3)["entries"]
            if e["status"] == "WAITING"
        ]
        self.assertEqual(order, ["W1", "A"])

    def test_expired_hold_promotes_head_by_default(self) -> None:
        self.seed_full_cohort("C-EXP", learners=["A", "B"], capacity=2)
        self.join("C-EXP", "W1", "J1")
        drop = self.svc.drop_enrollment(
            cohort_id="C-EXP", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="D",
        )
        self.assertEqual(drop["hold"]["status"], "HELD")
        # Deadline is NOW + 900s; sweep far after expiry.
        sweep = self.svc.expire_holds(now_ts=NOW_TS + 10_000)
        self.assertEqual(sweep["due_count"], 1)
        self.assertEqual(sweep["promoted_count"], 1)
        self.assertEqual(sweep["resolved"][0]["ruling"], "PROMOTED_AFTER_CONFIRM")
        self.assertEqual(sweep["resolved"][0]["promotion"]["learner_id"], "W1")
        holds = self.svc.list_holds("C-EXP")
        self.assertEqual(holds[0]["status"], "EXPIRED_PROMOTED")
        self.assertTrue(self.svc.verify_cohort_receipts("C-EXP")["all_valid"])
        # A second sweep has nothing due and changes nothing.
        second = self.svc.expire_holds(now_ts=NOW_TS + 20_000)
        self.assertEqual(second["due_count"], 0)
        self.assertEqual(len(self.svc.list_promotion_receipts("C-EXP")), 1)

    def test_expired_hold_release_to_pool_action(self) -> None:
        config = WaitlistPolicyConfig(hold_expiry_action="RELEASE_TO_POOL")
        svc = WaitlistPromotionService(self.db, config)
        self.db.upsert_cohort(cohort_payload("C-EXPR", remaining=0, capacity=2), NOW_TS)
        svc.seed_enrollment("C-EXPR", "A", NOW_TS)
        svc.seed_enrollment("C-EXPR", "B", NOW_TS)
        svc.join_waitlist(cohort_id="C-EXPR", learner_id="W1", now_ts=NOW_TS)
        drop = svc.drop_enrollment(
            cohort_id="C-EXPR", learner_id="A", now_ts=NOW_TS,
            policy_mode="HOLD_CONFIRM", idempotency_key="D",
        )
        self.assertEqual(drop["cohort"]["remaining_seats"], 1)
        sweep = svc.expire_holds(cohort_id="C-EXPR", now_ts=NOW_TS + 10_000)
        self.assertEqual(sweep["due_count"], 1)
        self.assertEqual(sweep["promoted_count"], 0)
        self.assertEqual(sweep["resolved"][0]["ruling"], "EXPIRED_RELEASED")
        holds = svc.list_holds("C-EXPR")
        self.assertEqual(holds[0]["status"], "EXPIRED_RELEASED")
        self.assertEqual(svc.list_promotion_receipts("C-EXPR"), [])
        # The released seat remains in the open pool for the 余座入口.
        snap = svc.queue_snapshot("C-EXPR", NOW_TS + 10_001)
        self.assertEqual(snap["remaining_seats"], 1)
        self.assertEqual(snap["waiting_count"], 1)


class TestClosedAndStoppedGating(WaitlistTestBase):
    def test_past_close_blocks_join_and_promotion(self) -> None:
        self.db.upsert_cohort(
            cohort_payload("C-CLOSED", remaining=0, close_ts=NOW_TS - 1), NOW_TS
        )
        with self.assertRaises(WaitlistClosedError):
            self.join("C-CLOSED", "W1", ts=NOW_TS)
        self.svc.seed_enrollment("C-CLOSED", "A", NOW_TS)
        drop = self.svc.drop_enrollment(
            cohort_id="C-CLOSED", learner_id="A", now_ts=NOW_TS, idempotency_key="D"
        )
        self.assertEqual(drop["ruling"], "BLOCKED_CLOSED")
        self.assertIsNone(drop["promotion"])
        # The seat release is still recorded for audit, but no receipt exists.
        self.assertEqual(self.svc.list_promotion_receipts("C-CLOSED"), [])

        cycle = self.svc.run_promotion_cycle(cohort_id="C-CLOSED", now_ts=NOW_TS)
        self.assertEqual(cycle["ruling"], "BLOCKED_CLOSED")
        self.assertEqual(cycle["promotions"], [])

    def test_cancelled_and_stopped_statuses_block_promotion(self) -> None:
        for status in ("CANCELLED", "STOPPED", "SUSPENDED"):
            cid = f"C-{status}"
            self.db.upsert_cohort(cohort_payload(cid, remaining=0), NOW_TS)
            self.svc.set_cohort_status(cohort_id=cid, cohort_status=status, now_ts=NOW_TS)
            self.svc.seed_enrollment(cid, "A", NOW_TS)
            drop = self.svc.drop_enrollment(
                cohort_id=cid, learner_id="A", now_ts=NOW_TS, idempotency_key=f"D-{status}"
            )
            self.assertEqual(drop["ruling"], "BLOCKED_CLOSED", status)
            self.assertIn("not_promotable", drop["gate_reason"])
            self.assertIsNone(drop["promotion"])

    def test_exact_close_timestamp_is_already_closed(self) -> None:
        # Half-open convention: now_ts == close_ts belongs to the closed side.
        self.db.upsert_cohort(
            cohort_payload("C-BOUND", remaining=0, close_ts=NOW_TS), NOW_TS
        )
        with self.assertRaises(WaitlistClosedError):
            self.join("C-BOUND", "W1", ts=NOW_TS)
        cycle = self.svc.run_promotion_cycle(cohort_id="C-BOUND", now_ts=NOW_TS)
        self.assertEqual(cycle["ruling"], "BLOCKED_CLOSED")
        self.assertEqual(cycle["gate_reason"], "enrollment_window_closed")

    def test_seat_entry_on_closed_cohort_applies_delta_but_skips_promotion(self) -> None:
        self.db.upsert_cohort(
            cohort_payload("C-SE", remaining=0, close_ts=NOW_TS - 1), NOW_TS
        )
        result = self.svc.seat_entry(
            cohort_id="C-SE", delta_seats=3, now_ts=NOW_TS, idempotency_key="SE1"
        )
        self.assertEqual(result["cohort"]["remaining_seats"], 3)
        self.assertEqual(result["ruling"], "BLOCKED_CLOSED")
        self.assertEqual(result["promotions"], [])


class TestConcurrency(WaitlistTestBase):
    def test_concurrent_claims_over_one_seat_issue_exactly_one_receipt(self) -> None:
        self.db.upsert_cohort(cohort_payload("C-RACE1", remaining=1, capacity=20), NOW_TS)
        for i in range(12):
            self.join("C-RACE1", f"Q{i}")
        outcomes: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(16)

        def worker() -> None:
            barrier.wait()
            try:
                outcomes.append(self.svc.promote_next("C-RACE1", now_ts=NOW_TS + 1))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        receipts = [p for r in outcomes for p in r["promotions"]]
        self.assertEqual(errors, [])
        self.assertEqual(len(receipts), 1)
        self.assertEqual(len({r["receipt_id"] for r in receipts}), 1)
        snap = self.svc.queue_snapshot("C-RACE1", NOW_TS + 2)
        self.assertEqual(snap["remaining_seats"], 0)
        self.assertEqual(snap["promoted_count"], 1)
        self.assertEqual(snap["waiting_count"], 11)

    def test_concurrent_fused_drops_each_promote_distinct_head_with_conservation(self) -> None:
        cid = "C-RACE2"
        self.seed_full_cohort(cid, learners=[f"E{i}" for i in range(5)], capacity=5)
        for i in range(8):
            self.join(cid, f"W{i}")
        outcomes: list[tuple[str, object]] = []
        errors: list[str] = []
        barrier = threading.Barrier(9)

        def drop_worker(i: int) -> None:
            barrier.wait()
            try:
                outcomes.append(
                    ("drop", self.svc.drop_enrollment(
                        cohort_id=cid, learner_id=f"E{i}", now_ts=NOW_TS + 1,
                        idempotency_key=f"DROP-E{i}",
                    ))
                )
            except Exception as exc:  # pragma: no cover
                errors.append(repr(exc))

        def enroll_worker() -> None:
            barrier.wait()
            try:
                self.svc.enroll_direct(cohort_id=cid, learner_id="NEW", now_ts=NOW_TS + 1)
                outcomes.append(("enroll", "unexpected-success"))
            except WaitlistFullError:
                outcomes.append(("enroll", "rejected-full"))
            except Exception as exc:  # pragma: no cover
                errors.append(repr(exc))

        threads = [threading.Thread(target=drop_worker, args=(i,)) for i in range(5)]
        threads.append(threading.Thread(target=enroll_worker))
        for k in range(3):
            threads.append(
                threading.Thread(
                    target=lambda k=k: (
                        barrier.wait(),
                        self.svc.run_promotion_cycle(
                            cohort_id=cid, now_ts=NOW_TS + 1, max_promotions=10
                        ),
                    )
                )
            )
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertIn(("enroll", "rejected-full"), outcomes)
        receipts = self.svc.list_promotion_receipts(cid, limit=100)
        self.assertEqual(len(receipts), 5)
        self.assertEqual(len({r["receipt_id"] for r in receipts}), 5)
        self.assertEqual(len({r["learner_id"] for r in receipts}), 5)
        # FIFO order preserved across the serialized critical sections.
        ordered = sorted(receipts, key=lambda r: r["receipt_no"])
        self.assertEqual([r["learner_id"] for r in ordered], [f"W{i}" for i in range(5)])

        conn = sqlite3.connect(self.db_path)
        try:
            counts = dict(
                conn.execute(
                    "SELECT status, COUNT(*) FROM cohort_enrollments GROUP BY status"
                ).fetchall()
            )
            remaining = conn.execute(
                "SELECT remaining_seats FROM cohort_inventory WHERE cohort_id = ?", (cid,)
            ).fetchone()[0]
        finally:
            conn.close()
        active = counts.get("ENROLLED", 0) + counts.get("PROMOTED", 0) + counts.get("REINSTATED", 0)
        self.assertEqual(counts.get("DROPPED"), 5)
        self.assertEqual(active + remaining, 5)  # capacity conservation


class TestReceiptVerificationTamper(WaitlistTestBase):
    def test_tampered_receipt_json_fails_verification(self) -> None:
        self.seed_full_cohort("C-TAMP", learners=["A"])
        self.join("C-TAMP", "W1")
        drop = self.svc.drop_enrollment(
            cohort_id="C-TAMP", learner_id="A", now_ts=NOW_TS, idempotency_key="D"
        )
        rid = drop["promotion"]["receipt_id"]
        self.assertTrue(self.svc.verify_receipt(rid).valid)

        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT receipt_json FROM waitlist_promotion_receipts WHERE receipt_id = ?",
                (rid,),
            ).fetchone()
            payload = json.loads(row[0])
            payload["learner_id"] = "FORGED"
            conn.execute(
                "UPDATE waitlist_promotion_receipts SET receipt_json = ? WHERE receipt_id = ?",
                (json.dumps(payload, ensure_ascii=False), rid),
            )
            conn.commit()
        finally:
            conn.close()
        report = self.svc.verify_receipt(rid)
        self.assertFalse(report.valid)
        self.assertFalse(report.receipt_hash_valid)
        failed = {c.check_name: c.passed for c in report.checks}
        self.assertFalse(failed["receipt_hash"])


class TestSeatEntryEntryPoint(WaitlistTestBase):
    def test_seat_entry_adds_seats_and_promotes_queue_in_one_transaction(self) -> None:
        self.seed_full_cohort("C-SEAT", learners=["E1", "E2"], capacity=2)
        self.join("C-SEAT", "W1", "J1")
        self.join("C-SEAT", "W2", "J2")
        self.join("C-SEAT", "W3", "J3")

        result = self.svc.seat_entry(
            cohort_id="C-SEAT", delta_seats=2, now_ts=NOW_TS + 1,
            idempotency_key="SE-1", expected_version=1,
        )
        self.assertEqual(result["adjustment"]["remaining_before"], 0)
        self.assertEqual(result["adjustment"]["remaining_after"], 2)
        self.assertEqual(result["ruling"], "PROMOTED_CYCLE")
        self.assertEqual(result["promoted_count"], 2)
        self.assertEqual([p["learner_id"] for p in result["promotions"]], ["W1", "W2"])
        # One seat remains because only two seats were entered and two heads
        # consumed them; the third waiter stays queued.
        self.assertEqual(result["cohort"]["remaining_seats"], 0)
        snap = self.svc.queue_snapshot("C-SEAT", NOW_TS + 2)
        self.assertEqual(
            [e["learner_id"] for e in snap["entries"] if e["status"] == "WAITING"],
            ["W3"],
        )
        for receipt in result["promotions"]:
            self.assertTrue(self.svc.verify_receipt(receipt["receipt_id"]).valid)

        # Same-number retry replays the combined adjustment+promotion result:
        # no second seat delta and no extra receipts.
        retry = self.svc.seat_entry(
            cohort_id="C-SEAT", delta_seats=2, now_ts=NOW_TS + 9,
            idempotency_key="SE-1", expected_version=1,
        )
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["promoted_count"], 2)
        self.assertEqual(len(self.svc.list_promotion_receipts("C-SEAT")), 2)

    def test_seat_entry_version_mismatch_conflicts(self) -> None:
        self.db.upsert_cohort(cohort_payload("C-SEATV", remaining=0, capacity=3), NOW_TS)
        with self.assertRaises(LedgerConflictError):
            self.svc.seat_entry(
                cohort_id="C-SEATV", delta_seats=1, now_ts=NOW_TS, expected_version=99
            )

    def test_seat_entry_out_of_bounds_rejected(self) -> None:
        self.db.upsert_cohort(cohort_payload("C-SEATOOB", remaining=9, capacity=10), NOW_TS)
        with self.assertRaises(LedgerConflictError):
            self.svc.seat_entry(cohort_id="C-SEATOOB", delta_seats=5, now_ts=NOW_TS)


class TestHttpAndCliSurface(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "api.sqlite3"
        self.rcpt_dir = Path(self.tmp.name) / "receipts"
        self.service = bootstrap_service(self.db_path, self.rcpt_dir, seed_sample=True)
        self.app = CourseRankerApp(self.service)
        self.now = 1796376100

        # Dedicated API scenario cohort wired through the real app service.
        self.service.ledger_db.upsert_cohort(
            cohort_payload("COH-WL-API", remaining=0, capacity=3, close_ts=NOW_TS + 86400),
            self.now,
        )
        for learner in ("API-E1", "API-E2", "API-E3"):
            self.service.waitlist.seed_enrollment("COH-WL-API", learner, self.now)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_routes_table_contains_waitlist_endpoints(self) -> None:
        status, routes = dispatch("GET", "/routes", None, app=self.app)
        self.assertEqual(status, HTTPStatus.OK)
        paths = {r["path"] for r in routes["routes"]}
        for expected in (
            "/api/v1/waitlist",
            "/api/v1/waitlist/join",
            "/api/v1/waitlist/drop",
            "/api/v1/waitlist/drop-revoke",
            "/api/v1/waitlist/hold/confirm",
            "/api/v1/waitlist/hold/cancel",
            "/api/v1/waitlist/holds/expire",
            "/api/v1/waitlist/promote",
            "/api/v1/waitlist/seat-entry",
            "/api/v1/waitlist/receipts/verify",
            "/api/v1/cohorts/status",
        ):
            self.assertIn(expected, paths)

    def test_http_join_drop_retry_verify_revoke_flow(self) -> None:
        st, resp = dispatch(
            "POST", "/api/v1/waitlist/join",
            {"cohort_id": "COH-WL-API", "learner_id": "API-W1", "now_ts": self.now,
             "idempotency_key": "HTTP-J1"},
            app=self.app,
        )
        self.assertEqual(st, HTTPStatus.OK, resp)
        self.assertEqual(resp["waitlist_join"]["entry"]["queue_seq"], 1)

        st, resp = dispatch(
            "POST", "/api/v1/waitlist/join",
            {"cohort_id": "COH-WL-API", "learner_id": "API-W2", "now_ts": self.now},
            app=self.app,
            headers={"Idempotency-Key": "HTTP-J2-HEADER"},
        )
        self.assertEqual(st, HTTPStatus.OK, resp)
        self.assertEqual(resp["waitlist_join"]["entry"]["queue_seq"], 2)

        drop_body = {
            "cohort_id": "COH-WL-API", "learner_id": "API-E1", "now_ts": self.now + 5,
            "idempotency_key": "HTTP-DROP-1",
        }
        st, resp = dispatch("POST", "/api/v1/waitlist/drop", drop_body, app=self.app)
        self.assertEqual(st, HTTPStatus.OK, resp)
        adj = resp["drop_adjudication"]
        self.assertEqual(adj["ruling"], "PROMOTED_NEXT")
        rid = adj["promotion"]["receipt_id"]
        self.assertEqual(adj["promotion"]["learner_id"], "API-W1")

        # Same-number retry over HTTP returns the original receipt.
        st, retry_resp = dispatch("POST", "/api/v1/waitlist/drop", drop_body, app=self.app)
        self.assertEqual(st, HTTPStatus.OK, retry_resp)
        self.assertTrue(retry_resp["drop_adjudication"]["replayed"])
        self.assertEqual(
            retry_resp["drop_adjudication"]["promotion"]["receipt_id"], rid
        )

        st, verify_resp = dispatch(
            "GET", f"/api/v1/waitlist/receipts/verify?receipt_id={rid}", None, app=self.app
        )
        self.assertEqual(st, HTTPStatus.OK, verify_resp)
        self.assertTrue(verify_resp["valid"])

        st, queue_resp = dispatch(
            "GET", f"/api/v1/waitlist?cohort_id=COH-WL-API&now_ts={self.now + 6}",
            None, app=self.app,
        )
        self.assertEqual(st, HTTPStatus.OK)
        self.assertEqual(
            [e["learner_id"] for e in queue_resp["entries"] if e["status"] == "WAITING"],
            ["API-W2"],
        )

        st, rev_resp = dispatch(
            "POST", "/api/v1/waitlist/drop-revoke",
            {"cohort_id": "COH-WL-API", "learner_id": "API-E1", "now_ts": self.now + 9,
             "idempotency_key": "HTTP-REV-1"},
            app=self.app,
        )
        self.assertEqual(st, HTTPStatus.OK, rev_resp)
        self.assertEqual(
            rev_resp["drop_revocation"]["ruling"], "PROMOTION_FINAL_REQUEUED_TAIL"
        )

        st, list_resp = dispatch(
            "GET", "/api/v1/waitlist/receipts?cohort_id=COH-WL-API", None, app=self.app
        )
        self.assertEqual(st, HTTPStatus.OK)
        self.assertEqual(list_resp["count"], 1)

    def test_http_seats_endpoint_triggers_waitlist_promotion(self) -> None:
        # COH-DE-302 is the seeded full cohort with close_ts 1796448000.
        st, cohorts = dispatch("GET", "/api/v1/cohorts?ids=COH-DE-302", None, app=self.app)
        self.assertEqual(st, HTTPStatus.OK)
        cohort = cohorts["cohorts"][0]
        self.assertEqual(cohort["remaining_seats"], 0)
        version = cohort["version"]

        self.service.waitlist.join_waitlist(
            cohort_id="COH-DE-302", learner_id="SEED-WL-9", now_ts=self.now
        )
        st, resp = dispatch(
            "POST", "/api/v1/cohorts/seats",
            {
                "cohort_id": "COH-DE-302",
                "delta_seats": 1,
                "now_ts": self.now,
                "expected_version": version,
            },
            app=self.app,
        )
        self.assertEqual(st, HTTPStatus.OK, resp)
        cycle = resp["waitlist_promotion"]
        self.assertIsNotNone(cycle)
        self.assertEqual(cycle["promoted_count"], 1)
        self.assertEqual(cycle["promotions"][0]["learner_id"], "SEED-WL-9")
        # The seats response snapshot is post-adjustment (1 free); the fused
        # promotion cycle then consumes it back to 0.
        self.assertEqual(resp["cohort"]["remaining_seats"], 1)
        self.assertEqual(cycle["cohort"]["remaining_seats"], 0)

    def test_http_closed_cohort_join_returns_conflict(self) -> None:
        # COH-PHYS-701 has close_ts == reference now 1796376000 (just closed).
        st, resp = dispatch(
            "POST", "/api/v1/waitlist/join",
            {"cohort_id": "COH-PHYS-701", "learner_id": "X", "now_ts": 1796376000},
            app=self.app,
        )
        self.assertEqual(st, HTTPStatus.CONFLICT)
        self.assertIn("waitlist_conflict", resp["error"])

    def test_http_idempotency_key_header_and_conflict_mapping(self) -> None:
        body = {"cohort_id": "COH-WL-API", "learner_id": "API-HDR", "now_ts": self.now}
        st, r1 = dispatch(
            "POST", "/api/v1/waitlist/join", body, app=self.app,
            headers={"Idempotency-Key": "HEADER-KEY-1"},
        )
        self.assertEqual(st, HTTPStatus.OK, r1)
        st, r2 = dispatch(
            "POST", "/api/v1/waitlist/join", body, app=self.app,
            headers={"Idempotency-Key": "HEADER-KEY-1"},
        )
        self.assertEqual(st, HTTPStatus.OK)
        self.assertTrue(r2["waitlist_join"]["replayed"])

        # Same key, different learner -> 409 idempotency conflict.
        st, r3 = dispatch(
            "POST", "/api/v1/waitlist/join",
            {"cohort_id": "COH-WL-API", "learner_id": "API-OTHER", "now_ts": self.now},
            app=self.app,
            headers={"Idempotency-Key": "HEADER-KEY-1"},
        )
        self.assertEqual(st, HTTPStatus.CONFLICT)
        self.assertIn("idempotency_key_conflict", r3["error"])

    def test_cli_waitlist_command_reports_all_checks_passed(self) -> None:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["waitlist"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "waitlist_demo")
        self.assertTrue(payload["ok"], [c for c in payload["checks"] if not c["passed"]])
        self.assertGreaterEqual(len(payload["checks"]), 15)
        self.assertGreaterEqual(payload["promotion_receipt_count"], 3)


if __name__ == "__main__":
    unittest.main()
