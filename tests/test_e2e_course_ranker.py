"""End-to-end tests for CLI commands, HTTP API dispatch, and cross-module state propagation."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from http import HTTPStatus
from pathlib import Path

from course_feed_ranker.api import CourseRankerApp, dispatch
from course_feed_ranker.cli import bootstrap_service, main as cli_main
from course_feed_ranker.core.cohort_ledger_db import PROJECT_ROOT


class TestEndToEndCourseRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "e2e.sqlite3"
        self.rcpt_dir = Path(self.tmp.name) / "receipts"
        self.service = bootstrap_service(self.db_path, self.rcpt_dir, seed_sample=True)
        self.app = CourseRankerApp(self.service)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cli_demo_emits_valid_json_with_conserved_receipts(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(len(payload["receipts"]), 2)
        for rcpt in payload["receipts"]:
            self.assertTrue(rcpt["conservation_passed"])
            self.assertGreater(rcpt["slate_size"], 0)
        self.assertLessEqual(payload["calibration"]["ece_after"], payload["calibration"]["ece_before"])

    def test_cli_degraded_exercises_all_edge_scenarios(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        self.assertTrue(payload["ood_subject"]["abstained"])
        self.assertEqual(payload["future_leak_guard"]["leaked_events_blocked"], 2)
        self.assertEqual(payload["empty_slate_and_positives"]["slate_size"], 0)
        self.assertTrue(payload["empty_slate_and_positives"]["conservation_passed"])
        self.assertTrue(payload["batch_invariance"]["exact_match"])

    def test_http_dispatch_healthz_routes_and_cohorts(self) -> None:
        status_h, health = dispatch("GET", "/healthz", None, app=self.app)
        self.assertEqual(status_h, HTTPStatus.OK)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["ledger"]["journal_mode"].lower(), "wal")

        status_r, routes = dispatch("GET", "/routes", None, app=self.app)
        self.assertEqual(status_r, HTTPStatus.OK)
        route_paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/rank", route_paths)
        self.assertIn("/api/v1/calibrate", route_paths)

        status_c, cohorts = dispatch("GET", "/api/v1/cohorts", None, app=self.app)
        self.assertEqual(status_c, HTTPStatus.OK)
        self.assertGreaterEqual(cohorts["count"], 10)

    def test_http_dispatch_rank_calibrate_and_receipts(self) -> None:
        sdir = PROJECT_ROOT / "sample_data"
        with (sdir / "completion_calibration_samples.json").open("r", encoding="utf-8") as handle:
            cal_payload = json.load(handle)
        st_cal, cal_resp = dispatch("POST", "/api/v1/calibrate", cal_payload, app=self.app)
        self.assertEqual(st_cal, HTTPStatus.OK)
        self.assertIn("fitted_temperature", cal_resp["calibration_report"])

        with (sdir / "learner_rank_requests.json").open("r", encoding="utf-8") as handle:
            req_payload = json.load(handle)["requests"][0]
        st_rank, rank_resp = dispatch("POST", "/api/v1/rank", req_payload, app=self.app)
        self.assertEqual(st_rank, HTTPStatus.OK)
        self.assertTrue(rank_resp["receipt"]["conservation_passed"])

        st_rcpt, rcpt_resp = dispatch("GET", "/api/v1/receipts?limit=5", None, app=self.app)
        self.assertEqual(st_rcpt, HTTPStatus.OK)
        self.assertEqual(rcpt_resp["count"], 1)

    def test_seat_depletion_propagates_across_http_rank_calls(self) -> None:
        # Deplete COH-CS-103 seats to 0 via POST /api/v1/cohorts/seats, then verify /api/v1/rank excludes it
        _, before_data = dispatch("GET", "/api/v1/cohorts?ids=COH-CS-103", None, app=self.app)
        rem = before_data["cohorts"][0]["remaining_seats"]
        ver = before_data["cohorts"][0]["version"]

        st_upd, upd_resp = dispatch(
            "POST",
            "/api/v1/cohorts/seats",
            {
                "cohort_id": "COH-CS-103",
                "delta_seats": -rem,
                "now_ts": 1796376010,
                "expected_version": ver,
            },
            app=self.app,
        )
        self.assertEqual(st_upd, HTTPStatus.OK)
        self.assertEqual(upd_resp["cohort"]["cohort_status"], "FULL")

        sdir = PROJECT_ROOT / "sample_data"
        with (sdir / "learner_rank_requests.json").open("r", encoding="utf-8") as handle:
            req_payload = json.load(handle)["requests"][0]
        st_rank, rank_resp = dispatch("POST", "/api/v1/rank", req_payload, app=self.app)
        self.assertEqual(st_rank, HTTPStatus.OK)
        ranked_ids = {item["cohort_id"] for item in rank_resp["receipt"]["final_slate"]}
        self.assertNotIn("COH-CS-103", ranked_ids)
        self.assertIn("COH-CS-103", rank_resp["receipt"]["filtered_out"])

    def test_cli_cohort_and_receipts_and_rank_subcommands(self) -> None:
        for argv in (
            ["cohort"],
            ["receipts", "--limit", "5"],
            ["rank", "--request", str(PROJECT_ROOT / "sample_data" / "learner_rank_requests.json")],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(argv)
            self.assertEqual(code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["mode"], argv[0])


if __name__ == "__main__":
    unittest.main()
