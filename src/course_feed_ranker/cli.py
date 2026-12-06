"""CLI entrypoint for course_feed_ranker supporting demo, degraded, rank, cohort, and receipts."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from course_feed_ranker.completion_calibrator.contracts import CompletionScoreInput
from course_feed_ranker.core.cohort_ledger_db import (
    CohortLedgerDB,
    PROJECT_ROOT,
    load_rank_policy,
)
from course_feed_ranker.course_rank_receipt.contracts import CourseRankRequest
from course_feed_ranker.course_rank_receipt.service import CourseRankReceiptService
from course_feed_ranker.learner_skill_matcher.contracts import CourseSkillRequirement
from course_feed_ranker.waitlist_promotion.scenario import build_waitlist_demo_report


def _sample_dir() -> Path:
    return Path(os.environ.get("COURSE_RANKER_SAMPLE_DIR") or (PROJECT_ROOT / "sample_data"))


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def bootstrap_service(
    db_path: str | Path,
    receipt_dir: str | Path,
    policy_path: str | Path | None = None,
    seed_sample: bool = True,
) -> CourseRankReceiptService:
    policy = load_rank_policy(policy_path)
    ledger = CohortLedgerDB(db_path)
    service = CourseRankReceiptService(ledger_db=ledger, policy=policy, receipt_dir=receipt_dir)
    if seed_sample:
        sdir = _sample_dir()
        catalog = _load_json(sdir / "course_cohort_catalog.json")
        if not ledger.list_cohorts():
            ledger.bulk_seed_cohorts(catalog["cohorts"], int(catalog["reference_now_ts"]))
        exposures = _load_json(sdir / "instructor_exposure_ledger.json")
        if ledger.health_snapshot()["exposure_count"] == 0:
            service.fatigue_guard.seed_exposures(exposures["exposures"])
        cal_data = _load_json(sdir / "completion_calibration_samples.json")
        service.calibrate_from_pairs(cal_data["calibration_pairs"])
    return service


def run_demo_command(db_path: str | Path | None = None, receipt_dir: str | Path | None = None) -> dict[str, Any]:
    sdir = _sample_dir()
    with tempfile.TemporaryDirectory(prefix="course_rank_demo_") as tmp_dir:
        resolved_db = Path(db_path) if db_path else (Path(tmp_dir) / "demo.sqlite3")
        resolved_rcpt = Path(receipt_dir) if receipt_dir else (Path(tmp_dir) / "receipts")
        service = bootstrap_service(resolved_db, resolved_rcpt, seed_sample=True)
        requests_data = _load_json(sdir / "learner_rank_requests.json")
        receipts = []
        for req_dict in requests_data["requests"]:
            req = CourseRankRequest.from_dict(req_dict)
            rcpt = service.execute_ranking_request(req)
            receipts.append(rcpt.to_dict())
        cal_report = (
            service.calibrator.last_fit_report.to_dict()
            if service.calibrator.last_fit_report
            else {}
        )
        return {
            "mode": "demo",
            "calibration": cal_report,
            "ledger_health": service.ledger_db.health_snapshot(),
            "receipts": receipts,
        }


def run_degraded_command() -> dict[str, Any]:
    sdir = _sample_dir()
    scenarios = _load_json(sdir / "degraded_edge_scenarios.json")
    with tempfile.TemporaryDirectory(prefix="course_rank_degraded_") as tmp_dir:
        service = bootstrap_service(
            Path(tmp_dir) / "degraded.sqlite3",
            Path(tmp_dir) / "receipts",
            seed_sample=True,
        )

        # 1. Extreme logits +-400
        ext = scenarios["extreme_logit_case"]
        pred_high = service.calibrator.score_single(
            CompletionScoreInput(
                cohort_id=ext["cohort_id"] + "-HI",
                subject=ext["subject"],
                head_logits=tuple(ext["head_logits_high"]),
                prereq_readiness=ext["prereq_readiness"],
                course_hours=ext["course_hours"],
                weekly_commitment_ratio=ext["weekly_commitment_ratio"],
            )
        )
        pred_low = service.calibrator.score_single(
            CompletionScoreInput(
                cohort_id=ext["cohort_id"] + "-LO",
                subject=ext["subject"],
                head_logits=tuple(ext["head_logits_low"]),
                prereq_readiness=ext["prereq_readiness"],
                course_hours=ext["course_hours"],
                weekly_commitment_ratio=ext["weekly_commitment_ratio"],
            )
        )

        # 2. OOD unknown subject
        ood = scenarios["ood_unknown_subject_case"]
        pred_ood = service.calibrator.score_single(
            CompletionScoreInput(
                cohort_id=ood["cohort_id"],
                subject=ood["subject"],
                head_logits=tuple(ood["head_logits"]),
                prereq_readiness=ood["prereq_readiness"],
                course_hours=ood["course_hours"],
                weekly_commitment_ratio=ood["weekly_commitment_ratio"],
            )
        )

        # 3. Future completion timestamp leak
        leak = scenarios["future_completion_leak_case"]
        leak_events = service.skill_matcher.parse_skill_events(leak["skill_events"])
        leak_profile = service.skill_matcher.build_profile(
            learner_id=leak["learner_id"],
            request_ts=int(leak["request_ts"]),
            skill_events=leak_events,
            interaction_logs=[],
        )
        leak_match = service.skill_matcher.match_candidates(
            profile=leak_profile,
            requirements=[
                CourseSkillRequirement(
                    cohort_id="COH-LEAK-CHECK",
                    course_id="CRS-LEAK",
                    subject="computer_science",
                    prerequisites=leak["prerequisites"],
                )
            ],
        )["COH-LEAK-CHECK"]

        # 4. Closed & full cohorts -> empty slate & empty positive safe metrics
        empty_case = scenarios["closed_and_full_cohorts_case"]
        empty_receipt = service.execute_ranking_request(CourseRankRequest.from_dict(empty_case))

        # 5. Batch=1 vs padded Batch=6 invariance
        bi = scenarios["batch_invariance_case"]
        target = CompletionScoreInput(
            cohort_id=bi["target_candidate"]["cohort_id"],
            subject=bi["target_candidate"]["subject"],
            head_logits=tuple(bi["target_candidate"]["head_logits"]),
            prereq_readiness=bi["target_candidate"]["prereq_readiness"],
            course_hours=bi["target_candidate"]["course_hours"],
            weekly_commitment_ratio=bi["target_candidate"]["weekly_commitment_ratio"],
        )
        pads = [
            CompletionScoreInput(
                cohort_id=p["cohort_id"],
                subject=p["subject"],
                head_logits=tuple(p["head_logits"]),
                prereq_readiness=p["prereq_readiness"],
                course_hours=p["course_hours"],
                weekly_commitment_ratio=p["weekly_commitment_ratio"],
                is_padding=bool(p.get("is_padding", True)),
            )
            for p in bi["padding_candidates"]
        ]
        solo_pred = service.calibrator.score_batch([target])[0]
        padded_pred = service.calibrator.score_batch([target, *pads])[0]
        batch_invariant = (
            solo_pred.calibrated_probability == padded_pred.calibrated_probability
            and solo_pred.fused_logit == padded_pred.fused_logit
        )

        return {
            "mode": "degraded",
            "extreme_logits": {
                "high": pred_high.to_dict(),
                "low": pred_low.to_dict(),
            },
            "ood_subject": pred_ood.to_dict(),
            "future_leak_guard": {
                "leaked_events_blocked": len(leak_profile.leaked_future_events),
                "match_assessment": leak_match.to_dict(),
            },
            "empty_slate_and_positives": {
                "slate_size": empty_receipt.slate_size,
                "filtered_out": empty_receipt.filtered_out,
                "evaluation_metrics": empty_receipt.evaluation_metrics,
                "conservation_passed": empty_receipt.conservation_passed,
            },
            "batch_invariance": {
                "batch_1_prob": solo_pred.calibrated_probability,
                "batch_6_prob": padded_pred.calibrated_probability,
                "exact_match": batch_invariant,
            },
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="course_feed_ranker.cli",
        description="Online course recommendation fine ranking and constrained reranking CLI.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("COURSE_RANKER_DB", ""),
        help="Optional SQLite WAL ledger file path.",
    )
    parser.add_argument(
        "--receipt-dir",
        default=os.environ.get("COURSE_RANKER_RECEIPT_DIR", ""),
        help="Optional directory for atomic JSON receipts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run standard sample ranking workflow.")
    sub.add_parser("degraded", help="Run degraded boundary scenarios.")

    rank_p = sub.add_parser("rank", help="Rank candidates from a request JSON file.")
    rank_p.add_argument("--request", required=True, help="Path to request JSON payload.")

    sub.add_parser("cohort", help="Inspect cohort inventory and WAL ledger status.")

    sub.add_parser(
        "waitlist",
        help="Run the verifiable waitlist drop/promotion adjudication scenario.",
    )

    rcpt_p = sub.add_parser("receipts", help="List persisted ranking receipts.")
    rcpt_p.add_argument("--limit", type=int, default=10, help="Maximum receipts to list.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "demo":
        output = run_demo_command(args.db or None, args.receipt_dir or None)
    elif args.command == "degraded":
        output = run_degraded_command()
    elif args.command == "rank":
        req_payload = _load_json(Path(args.request))
        if "requests" in req_payload and isinstance(req_payload["requests"], list):
            req_dict = req_payload["requests"][0]
        else:
            req_dict = req_payload
        with tempfile.TemporaryDirectory(prefix="course_rank_cli_") as tmp_dir:
            db_target = args.db or str(Path(tmp_dir) / "cli.sqlite3")
            rcpt_target = args.receipt_dir or str(Path(tmp_dir) / "receipts")
            service = bootstrap_service(db_target, rcpt_target, seed_sample=True)
            receipt = service.execute_ranking_request(CourseRankRequest.from_dict(req_dict))
            output = {"mode": "rank", "receipt": receipt.to_dict()}
    elif args.command == "cohort":
        with tempfile.TemporaryDirectory(prefix="course_rank_cohort_") as tmp_dir:
            db_target = args.db or str(Path(tmp_dir) / "cohort.sqlite3")
            rcpt_target = args.receipt_dir or str(Path(tmp_dir) / "receipts")
            service = bootstrap_service(db_target, rcpt_target, seed_sample=True)
            cohorts = [c.to_dict() for c in service.ledger_db.list_cohorts()]
            output = {
                "mode": "cohort",
                "ledger_health": service.ledger_db.health_snapshot(),
                "cohorts": cohorts,
            }
    elif args.command == "waitlist":
        output = build_waitlist_demo_report(args.db or None)
    elif args.command == "receipts":
        with tempfile.TemporaryDirectory(prefix="course_rank_rcpt_") as tmp_dir:
            db_target = args.db or str(Path(tmp_dir) / "receipts.sqlite3")
            rcpt_target = args.receipt_dir or str(Path(tmp_dir) / "receipts")
            service = bootstrap_service(db_target, rcpt_target, seed_sample=True)
            output = {
                "mode": "receipts",
                "receipts": service.list_recent_receipts(limit=args.limit),
            }
    else:
        parser.error(f"Unsupported command: {args.command}")
        return 2

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
