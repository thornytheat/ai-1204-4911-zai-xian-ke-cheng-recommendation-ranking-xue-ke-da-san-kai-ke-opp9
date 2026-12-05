"""Unit tests for M6 cohort_slot_optimizer covering Hamilton largest-remainder conservation."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from course_feed_ranker.cohort_slot_optimizer.contracts import SlotOptimizerConfig
from course_feed_ranker.cohort_slot_optimizer.service import CohortSlotOptimizerService
from course_feed_ranker.completion_calibrator.contracts import CompletionPrediction
from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB
from course_feed_ranker.enrollment_clock_decay.contracts import WindowUrgencyResult
from course_feed_ranker.instructor_fatigue_guard.contracts import CohortAvailabilityAssessment
from course_feed_ranker.learner_skill_matcher.contracts import SkillMatchAssessment


class TestCohortSlotOptimizer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CohortLedgerDB(Path(self.tmp.name) / "slots.sqlite3")
        self.service = CohortSlotOptimizerService(self.db, SlotOptimizerConfig())
        self.now_ts = 1796376000

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hamilton_largest_remainder_exact_conservation(self) -> None:
        """Exact Decimal Hamilton largest-remainder conserves integer slots without drift."""
        shares = {
            "bucket_a": Decimal("0.3333333333"),
            "bucket_b": Decimal("0.3333333333"),
            "bucket_c": Decimal("0.3333333334"),
        }
        alloc = self.service.allocate_quotas(total_slots=10, shares=shares)
        self.assertEqual(sum(alloc.values()), 10)
        self.assertEqual(alloc["bucket_c"], 4)
        self.assertEqual(alloc["bucket_a"], 3)
        self.assertEqual(alloc["bucket_b"], 3)

    def test_hamilton_respects_capacity_overflow_redistribution(self) -> None:
        """Excess quota from a capacity-capped bucket redistributes cleanly to uncapped buckets."""
        shares = {"newcomer": Decimal("0.50"), "established": Decimal("0.50")}
        caps = {"newcomer": 1, "established": 5}
        alloc = self.service.allocate_quotas(total_slots=6, shares=shares, capacities=caps)
        self.assertEqual(alloc["newcomer"], 1)
        self.assertEqual(alloc["established"], 5)
        self.assertEqual(sum(alloc.values()), 6)

    def test_hamilton_zero_slots_and_zero_capacity_edge_cases(self) -> None:
        """Zero requested slots or zero capacities returns conserved all-zero dict."""
        shares = {"newcomer": Decimal("0.35"), "established": Decimal("0.65")}
        self.assertEqual(self.service.allocate_quotas(0, shares), {"established": 0, "newcomer": 0})
        self.assertEqual(
            self.service.allocate_quotas(5, shares, {"newcomer": 0, "established": 0}),
            {"established": 0, "newcomer": 0},
        )

    def test_build_and_solve_plan_allocates_newcomer_and_established_cohorts(self) -> None:
        raw_cohorts = [
            {
                "cohort_id": f"COH-N{i}",
                "course_id": f"CRS-N{i}",
                "title": f"Newcomer {i}",
                "subject": "computer_science",
                "instructor_id": f"INS-N{i}",
                "is_newcomer": True,
                "seat_capacity": 20,
                "remaining_seats": 5,
                "open_ts": self.now_ts - 3600,
                "close_ts": self.now_ts + 36000,
                "head_logits": [1.0],
            }
            for i in range(1, 4)
        ] + [
            {
                "cohort_id": f"COH-E{i}",
                "course_id": f"CRS-E{i}",
                "title": f"Established {i}",
                "subject": "mathematics",
                "instructor_id": f"INS-E{i}",
                "is_newcomer": False,
                "seat_capacity": 30,
                "remaining_seats": 10,
                "open_ts": self.now_ts - 3600,
                "close_ts": self.now_ts + 36000,
                "head_logits": [1.2],
            }
            for i in range(1, 5)
        ]
        self.db.bulk_seed_cohorts(raw_cohorts, self.now_ts)
        cohorts = self.db.list_cohorts()
        matches = {
            c.cohort_id: SkillMatchAssessment(c.cohort_id, c.course_id, c.subject, 0.8, 0.0, (), 0.7, 0.7, 0.8, 0.8, 0)
            for c in cohorts
        }
        preds = {
            c.cohort_id: CompletionPrediction(c.cohort_id, c.subject, 1.0, 0.8, 0.73, 0.70, 1.25, 0.4, False, False, "")
            for c in cohorts
        }
        wins = {
            c.cohort_id: WindowUrgencyResult(c.cohort_id, self.now_ts, c.open_ts, c.close_ts, True, "OPEN", 10.0, 0.7, 0.25, "IMMINENT")
            for c in cohorts
        }
        avails = {
            c.cohort_id: CohortAvailabilityAssessment(c.cohort_id, c.instructor_id, c.remaining_seats, c.seat_capacity, "OPEN", c.version, False, False, 0.0, 0, True, "")
            for c in cohorts
        }

        plan = self.service.build_and_solve_plan(
            request_id="REQ-SLOT-1",
            learner_id="L1",
            requested_slots=6,
            now_ts=self.now_ts,
            cohorts=cohorts,
            skill_matches=matches,
            completion_preds=preds,
            window_results=wins,
            availability_map=avails,
        )
        self.assertTrue(plan.quota_conserved)
        self.assertEqual(plan.effective_slots, 6)
        self.assertEqual(plan.bucket_quotas, {"established": 4, "newcomer": 2})
        self.assertEqual(plan.bucket_filled, {"established": 4, "newcomer": 2})
        self.assertEqual(len(plan.selected_candidates), 6)

    def test_closed_full_and_ood_candidates_are_filtered_out(self) -> None:
        self.db.bulk_seed_cohorts(
            [
                {
                    "cohort_id": "COH-CLOSED",
                    "course_id": "C1",
                    "title": "Closed",
                    "subject": "mathematics",
                    "instructor_id": "I1",
                    "is_newcomer": False,
                    "seat_capacity": 10,
                    "remaining_seats": 5,
                    "open_ts": self.now_ts - 7200,
                    "close_ts": self.now_ts,
                    "head_logits": [1.0],
                },
                {
                    "cohort_id": "COH-OOD",
                    "course_id": "C2",
                    "title": "OOD",
                    "subject": "unknown_x",
                    "instructor_id": "I2",
                    "is_newcomer": True,
                    "seat_capacity": 10,
                    "remaining_seats": 5,
                    "open_ts": self.now_ts - 7200,
                    "close_ts": self.now_ts + 7200,
                    "head_logits": [1.0],
                },
            ],
            self.now_ts,
        )
        cohorts = self.db.list_cohorts()
        wins = {
            "COH-CLOSED": WindowUrgencyResult("COH-CLOSED", self.now_ts, 0, self.now_ts, False, "CLOSED", 0.0, 0.0, 0.0, "CLOSED"),
            "COH-OOD": WindowUrgencyResult("COH-OOD", self.now_ts, 0, self.now_ts + 7200, True, "OPEN", 2.0, 0.9, 0.35, "CRITICAL_CLOSING"),
        }
        avails = {
            c.cohort_id: CohortAvailabilityAssessment(c.cohort_id, c.instructor_id, 5, 10, "OPEN", 1, False, False, 0.0, 0, True, "")
            for c in cohorts
        }
        preds = {
            "COH-CLOSED": CompletionPrediction("COH-CLOSED", "mathematics", 1.0, 0.8, 0.7, 0.65, 1.2, 0.3, False, False, ""),
            "COH-OOD": CompletionPrediction("COH-OOD", "unknown_x", 1.0, 0.8, 0.7, 0.12, 1.2, 9.9, True, True, "unknown_subject:unknown_x"),
        }
        plan = self.service.build_and_solve_plan(
            request_id="REQ-FILT",
            learner_id="L1",
            requested_slots=4,
            now_ts=self.now_ts,
            cohorts=cohorts,
            skill_matches={},
            completion_preds=preds,
            window_results=wins,
            availability_map=avails,
        )
        self.assertEqual(plan.effective_slots, 0)
        self.assertIn("COH-CLOSED", plan.filtered_out)
        self.assertIn("COH-OOD", plan.filtered_out)

    def test_slot_allocation_persists_monotonic_ledger_version(self) -> None:
        v0 = self.db.get_ledger_version()
        plan = self.service.build_and_solve_plan(
            request_id="REQ-VER",
            learner_id="L1",
            requested_slots=3,
            now_ts=self.now_ts,
            cohorts=[],
            skill_matches={},
            completion_preds={},
            window_results={},
            availability_map={},
        )
        self.assertGreater(plan.ledger_version, v0)
        self.assertTrue(plan.quota_conserved)


if __name__ == "__main__":
    unittest.main()
