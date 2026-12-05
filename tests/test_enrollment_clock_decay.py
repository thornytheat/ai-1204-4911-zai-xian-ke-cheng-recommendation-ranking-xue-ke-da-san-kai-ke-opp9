"""Unit tests for M3 enrollment_clock_decay covering  and WAL persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB
from course_feed_ranker.enrollment_clock_decay.contracts import (
    CohortWindowSpec,
    EnrollmentClockConfig,
)
from course_feed_ranker.enrollment_clock_decay.service import EnrollmentClockDecayService


class TestEnrollmentClockDecay(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CohortLedgerDB(Path(self.tmp.name) / "clock.sqlite3")
        self.service = EnrollmentClockDecayService(self.db, EnrollmentClockConfig())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_half_open_window_exact_boundaries(self) -> None:
        """Half-open [open_ts, close_ts) includes open_ts and excludes close_ts."""
        spec = CohortWindowSpec(cohort_id="COH-BOUND", open_ts=1000, close_ts=5000)

        before = self.service.evaluate_single(spec, now_ts=999)
        at_open = self.service.evaluate_single(spec, now_ts=1000)
        inside = self.service.evaluate_single(spec, now_ts=4999)
        at_close = self.service.evaluate_single(spec, now_ts=5000)

        self.assertFalse(before.is_open)
        self.assertEqual(before.window_state, "UPCOMING")
        self.assertTrue(at_open.is_open)
        self.assertEqual(at_open.window_state, "OPEN")
        self.assertTrue(inside.is_open)
        self.assertFalse(at_close.is_open)
        self.assertEqual(at_close.window_state, "CLOSED")
        self.assertEqual(at_close.urgency_score, 0.0)

    def test_adjacent_windows_partition_without_overlap_or_gap(self) -> None:
        """Adjacent windows [t0, t1) and [t1, t2) assign seam t1 exclusively to second."""
        w1 = CohortWindowSpec("COH-W1", open_ts=1000, close_ts=2000)
        w2 = CohortWindowSpec("COH-W2", open_ts=2000, close_ts=3000)

        self.assertEqual(self.service.resolve_adjacent_membership(1999, [w1, w2]), ["COH-W1"])
        self.assertEqual(self.service.resolve_adjacent_membership(2000, [w1, w2]), ["COH-W2"])
        self.assertEqual(self.service.resolve_adjacent_membership(3000, [w1, w2]), [])

    def test_countdown_urgency_monotonic_near_deadline(self) -> None:
        now_ts = 1796376000
        near = CohortWindowSpec("COH-NEAR", open_ts=now_ts - 3600, close_ts=now_ts + 4 * 3600)
        mid = CohortWindowSpec("COH-MID", open_ts=now_ts - 3600, close_ts=now_ts + 24 * 3600)
        far = CohortWindowSpec("COH-FAR", open_ts=now_ts - 3600, close_ts=now_ts + 180 * 3600)

        r_near = self.service.evaluate_single(near, now_ts)
        r_mid = self.service.evaluate_single(mid, now_ts)
        r_far = self.service.evaluate_single(far, now_ts)

        self.assertEqual(r_near.urgency_tier, "CRITICAL_CLOSING")
        self.assertEqual(r_mid.urgency_tier, "IMMINENT")
        self.assertGreater(r_near.urgency_score, r_mid.urgency_score)
        self.assertGreater(r_mid.urgency_score, r_far.urgency_score)
        self.assertLessEqual(r_near.countdown_boost, self.service.config.deadline_boost_cap)

    def test_invalid_inverted_window_marked_invalid(self) -> None:
        bad = CohortWindowSpec("COH-BAD", open_ts=5000, close_ts=5000)
        res = self.service.evaluate_single(bad, now_ts=5000)
        self.assertFalse(res.is_open)
        self.assertEqual(res.window_state, "INVALID")
        with self.assertRaises(ValueError):
            bad.validate()

    def test_evaluate_and_persist_writes_sqlite_wal_audit(self) -> None:
        now_ts = 1796376000
        specs = [
            CohortWindowSpec("COH-A", open_ts=now_ts - 7200, close_ts=now_ts + 7200),
            CohortWindowSpec("COH-B", open_ts=now_ts - 7200, close_ts=now_ts),
        ]
        results = self.service.evaluate_and_persist("REQ-CLK-1", specs, now_ts)
        self.assertEqual(self.service.filter_open_cohort_ids(results), ["COH-A"])
        health = self.db.health_snapshot()
        self.assertEqual(health["journal_mode"].lower(), "wal")

    def test_far_horizon_urgency_remains_bounded_positive(self) -> None:
        now_ts = 1796376000
        very_far = CohortWindowSpec("COH-DISTANT", open_ts=now_ts - 1000, close_ts=now_ts + 400 * 3600)
        res = self.service.evaluate_single(very_far, now_ts)
        self.assertTrue(res.is_open)
        self.assertEqual(res.urgency_tier, "FAR_HORIZON")
        self.assertGreater(res.urgency_score, 0.0)
        self.assertLessEqual(res.urgency_score, 0.10)


if __name__ == "__main__":
    unittest.main()
