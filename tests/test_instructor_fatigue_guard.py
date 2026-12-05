"""Unit tests for M5 instructor_fatigue_guard covering SQLite WAL ledger and seat states."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB, LedgerConflictError
from course_feed_ranker.instructor_fatigue_guard.contracts import FatigueGuardConfig
from course_feed_ranker.instructor_fatigue_guard.service import InstructorFatigueGuardService


def _cohort_payload(cid: str, instructor: str, remaining: int, capacity: int = 30) -> dict:
    return {
        "cohort_id": cid,
        "course_id": f"CRS-{cid}",
        "title": f"Cohort {cid}",
        "subject": "computer_science",
        "instructor_id": instructor,
        "is_newcomer": False,
        "seat_capacity": capacity,
        "remaining_seats": remaining,
        "open_ts": 1796000000,
        "close_ts": 1796500000,
        "course_hours": 20.0,
        "weekly_hours_required": 4.0,
        "prerequisites": {},
        "head_logits": [1.0],
    }


class TestInstructorFatigueGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CohortLedgerDB(Path(self.tmp.name) / "fatigue.sqlite3")
        self.cfg = FatigueGuardConfig(
            lookback_hours=72.0,
            soft_exposure_cap=2,
            hard_exposure_cap=4,
            penalty_per_exposure=0.16,
        )
        self.service = InstructorFatigueGuardService(self.db, self.cfg)
        self.now_ts = 1796376000

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hard_exposure_cap_blocks_instructor_cohorts(self) -> None:
        self.db.upsert_cohort(_cohort_payload("COH-1", "INS-A", remaining=10), self.now_ts)
        self.service.seed_exposures(
            [
                {"learner_id": "L1", "instructor_id": "INS-A", "cohort_id": "COH-1", "exposed_ts": self.now_ts - i * 600}
                for i in range(1, 5)
            ]
        )
        cohorts = self.db.list_cohorts(["COH-1"])
        assessments, fatigue_map = self.service.assess_cohorts("L1", cohorts, self.now_ts)
        self.assertTrue(fatigue_map["INS-A"].hard_suppressed)
        self.assertFalse(assessments["COH-1"].eligible)
        self.assertIn("instructor_hard_fatigue", assessments["COH-1"].block_reason)

    def test_exposures_outside_lookback_window_do_not_trigger_fatigue(self) -> None:
        self.db.upsert_cohort(_cohort_payload("COH-2", "INS-OLD", remaining=10), self.now_ts)
        old_ts = self.now_ts - int(80 * 3600)
        self.service.seed_exposures(
            [
                {"learner_id": "L1", "instructor_id": "INS-OLD", "cohort_id": "COH-2", "exposed_ts": old_ts - i * 100}
                for i in range(5)
            ]
        )
        assessments, _ = self.service.assess_cohorts("L1", self.db.list_cohorts(["COH-2"]), self.now_ts)
        self.assertTrue(assessments["COH-2"].eligible)
        self.assertEqual(assessments["COH-2"].exposures_in_window, 0)

    def test_full_cohort_with_zero_seats_is_strictly_blocked(self) -> None:
        self.db.upsert_cohort(_cohort_payload("COH-FULL", "INS-B", remaining=0), self.now_ts)
        assessments, _ = self.service.assess_cohorts("L1", self.db.list_cohorts(["COH-FULL"]), self.now_ts)
        self.assertTrue(assessments["COH-FULL"].is_full)
        self.assertFalse(assessments["COH-FULL"].eligible)
        self.assertIn("cohort_unavailable", assessments["COH-FULL"].block_reason)

    def test_soft_exposure_cap_applies_progressive_penalty_without_blocking(self) -> None:
        self.db.upsert_cohort(_cohort_payload("COH-SOFT", "INS-C", remaining=8), self.now_ts)
        self.service.seed_exposures(
            [
                {"learner_id": "L2", "instructor_id": "INS-C", "cohort_id": "COH-SOFT", "exposed_ts": self.now_ts - 1200},
                {"learner_id": "L2", "instructor_id": "INS-C", "cohort_id": "COH-SOFT", "exposed_ts": self.now_ts - 600},
            ]
        )
        assessments, fatigue_map = self.service.assess_cohorts("L2", self.db.list_cohorts(["COH-SOFT"]), self.now_ts)
        self.assertEqual(fatigue_map["INS-C"].fatigue_state, "SOFT_PENALIZED")
        self.assertTrue(assessments["COH-SOFT"].eligible)
        self.assertAlmostEqual(assessments["COH-SOFT"].fatigue_penalty, 0.16, places=6)

    def test_seat_decrement_transitions_to_full_and_increments_version(self) -> None:
        rec = self.db.upsert_cohort(_cohort_payload("COH-DEC", "INS-D", remaining=2), self.now_ts)
        updated, ver1 = self.service.adjust_cohort_seats("COH-DEC", -2, self.now_ts + 10, expected_version=rec.version)
        self.assertEqual(updated.remaining_seats, 0)
        self.assertEqual(updated.cohort_status, "FULL")
        self.assertEqual(updated.version, rec.version + 1)
        self.assertGreater(ver1, 1)

        with self.assertRaises(LedgerConflictError):
            self.service.adjust_cohort_seats("COH-DEC", -1, self.now_ts + 20)

    def test_record_slate_exposures_updates_ledger_for_subsequent_requests(self) -> None:
        self.db.upsert_cohort(_cohort_payload("COH-PROG", "INS-E", remaining=12), self.now_ts)
        ver_before = self.db.get_ledger_version()
        ver_after = self.service.record_slate_exposures(
            learner_id="L3",
            request_id="REQ-1",
            exposed_items=[("COH-PROG", "INS-E"), ("COH-PROG", "INS-E")],
            now_ts=self.now_ts,
        )
        self.assertGreater(ver_after, ver_before)
        fmap = self.service.load_fatigue_map("L3", self.now_ts)
        self.assertEqual(fmap["INS-E"].exposures_in_window, 2)


if __name__ == "__main__":
    unittest.main()
