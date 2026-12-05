"""Unit tests for M7 course_rank_receipt covering reconciliation, WAL updates, and atomic JSON."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB, PROJECT_ROOT, load_rank_policy
from course_feed_ranker.course_rank_receipt.contracts import CourseRankRequest
from course_feed_ranker.course_rank_receipt.reconciliation_audit import verify_receipt_digest_integrity
from course_feed_ranker.course_rank_receipt.service import CourseRankReceiptService


class TestCourseRankReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "receipt_ledger.sqlite3"
        self.rcpt_dir = Path(self.tmp.name) / "receipts"
        self.db = CohortLedgerDB(self.db_path)
        self.policy = load_rank_policy()
        self.service = CourseRankReceiptService(self.db, self.policy, self.rcpt_dir)

        sdir = PROJECT_ROOT / "sample_data"
        with (sdir / "course_cohort_catalog.json").open("r", encoding="utf-8") as handle:
            catalog = json.load(handle)
        self.db.bulk_seed_cohorts(catalog["cohorts"], int(catalog["reference_now_ts"]))
        with (sdir / "instructor_exposure_ledger.json").open("r", encoding="utf-8") as handle:
            exp = json.load(handle)
        self.service.fatigue_guard.seed_exposures(exp["exposures"])
        with (sdir / "learner_rank_requests.json").open("r", encoding="utf-8") as handle:
            self.sample_req = json.load(handle)["requests"][0]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_full_request_reconciles_and_passes_all_conservation_checks(self) -> None:
        req = CourseRankRequest.from_dict(self.sample_req)
        receipt = self.service.execute_ranking_request(req)
        self.assertTrue(receipt.conservation_passed)
        self.assertGreater(receipt.slate_size, 0)
        self.assertLessEqual(receipt.slate_size, req.requested_slots)
        # INS-CHEN had 4 exposures (hard cap), COH-DE-302 is full, COH-PHYS-701 closed at seam
        self.assertIn("COH-CS-101", receipt.filtered_out)
        self.assertIn("COH-DE-302", receipt.filtered_out)
        self.assertIn("COH-PHYS-701", receipt.filtered_out)

    def test_atomic_json_receipt_export_is_valid_and_complete(self) -> None:
        req = CourseRankRequest.from_dict(self.sample_req)
        receipt = self.service.execute_ranking_request(req)
        exported = Path(receipt.export_path)
        self.assertTrue(exported.is_file())
        parsed = verify_receipt_digest_integrity(exported)
        self.assertEqual(parsed["receipt_id"], receipt.receipt_id)
        self.assertTrue(parsed["conservation_passed"])
        # No leftover .tmp files in receipt directory
        tmp_leftovers = list(self.rcpt_dir.glob("*.tmp"))
        self.assertEqual(tmp_leftovers, [])

    def test_receipt_persisted_in_sqlite_wal_and_queryable(self) -> None:
        req = CourseRankRequest.from_dict(self.sample_req)
        receipt = self.service.execute_ranking_request(req)
        recent = self.service.list_recent_receipts(limit=5)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["receipt_id"], receipt.receipt_id)
        self.assertTrue(recent[0]["conservation_passed"])

    def test_ledger_version_propagates_and_updates_fatigue_state(self) -> None:
        req = CourseRankRequest.from_dict(self.sample_req)
        r1 = self.service.execute_ranking_request(req, record_exposures=True)
        self.assertGreater(r1.ledger_version_after, r1.ledger_version_before)
        self.assertEqual(r1.exposures_recorded, r1.slate_size)
        first_inst = r1.final_slate[0]["instructor_id"]
        fmap = self.service.fatigue_guard.load_fatigue_map(req.learner_id, req.request_ts)
        self.assertGreaterEqual(fmap[first_inst].exposures_in_window, 1)

    def test_degraded_all_blocked_request_produces_empty_conserved_receipt(self) -> None:
        empty_req = CourseRankRequest(
            request_id="REQ-EMPTY-AUDIT",
            learner_id="LRN-EMPTY",
            request_ts=1796376000,
            requested_slots=4,
            weekly_available_hours=5.0,
            candidate_cohort_ids=("COH-DE-302", "COH-PHYS-701"),
            positive_cohort_ids=(),
        )
        receipt = self.service.execute_ranking_request(empty_req)
        self.assertTrue(receipt.conservation_passed)
        self.assertEqual(receipt.slate_size, 0)
        self.assertEqual(receipt.exposures_recorded, 0)
        self.assertTrue(receipt.evaluation_metrics["empty_slate_guard"])
        self.assertTrue(receipt.evaluation_metrics["empty_positive_guard"])

    def test_verify_receipt_digest_integrity_rejects_corrupt_file(self) -> None:
        bad_file = self.rcpt_dir / "bad.json"
        self.rcpt_dir.mkdir(parents=True, exist_ok=True)
        bad_file.write_text('{"receipt_id": "X"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            verify_receipt_digest_integrity(bad_file)


if __name__ == "__main__":
    unittest.main()
