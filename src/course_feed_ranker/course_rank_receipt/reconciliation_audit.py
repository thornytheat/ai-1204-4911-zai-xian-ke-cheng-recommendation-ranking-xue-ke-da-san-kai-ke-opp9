"""Cross-module conservation auditor and atomic JSON receipt writer."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from course_feed_ranker.cohort_slot_optimizer.contracts import SlotAllocationPlan
from course_feed_ranker.completion_calibrator.contracts import CompletionPrediction
from course_feed_ranker.course_rank_receipt.contracts import ConservationCheckItem
from course_feed_ranker.enrollment_clock_decay.contracts import WindowUrgencyResult
from course_feed_ranker.instructor_fatigue_guard.contracts import CohortAvailabilityAssessment
from course_feed_ranker.subject_diversity_cap.contracts import SubjectDiversityOutcome


def build_conservation_audit(
    allocation_plan: SlotAllocationPlan,
    diversity_outcome: SubjectDiversityOutcome,
    window_results: Mapping[str, WindowUrgencyResult],
    availability_map: Mapping[str, CohortAvailabilityAssessment],
    completion_preds: Mapping[str, CompletionPrediction],
) -> tuple[tuple[ConservationCheckItem, ...], bool]:
    """Verify cross-module seat, quota, window, fatigue, and diversity invariants."""
    checks: list[ConservationCheckItem] = []

    quota_sum = sum(allocation_plan.bucket_quotas.values())
    filled_sum = sum(allocation_plan.bucket_filled.values())
    quota_ok = (
        quota_sum == allocation_plan.effective_slots
        and filled_sum == allocation_plan.effective_slots
        and allocation_plan.quota_conserved
    )
    checks.append(
        ConservationCheckItem(
            check_name="hamilton_slot_quota_conservation",
            passed=quota_ok,
            expected=str(allocation_plan.effective_slots),
            actual=f"quotas={quota_sum},filled={filled_sum}",
            detail="Newcomer + established integer slots must sum exactly to effective_slots.",
        )
    )

    slate = diversity_outcome.slate
    accounted_count = len(slate) + len(diversity_outcome.deferred_cohort_ids)
    slate_conservation_ok = accounted_count == len(allocation_plan.selected_candidates)
    checks.append(
        ConservationCheckItem(
            check_name="rerank_candidate_partition_conservation",
            passed=slate_conservation_ok,
            expected=str(len(allocation_plan.selected_candidates)),
            actual=f"slate={len(slate)}+deferred={len(diversity_outcome.deferred_cohort_ids)}",
            detail="Every allocated candidate must be either placed in final slate or accounted in deferred.",
        )
    )

    bad_seats = [
        item.cohort_id
        for item in slate
        if item.remaining_seats <= 0
        or (item.cohort_id in availability_map and not availability_map[item.cohort_id].eligible)
    ]
    checks.append(
        ConservationCheckItem(
            check_name="zero_full_or_fatigued_cohort_in_slate",
            passed=len(bad_seats) == 0,
            expected="0",
            actual=str(len(bad_seats)),
            detail="Final slate must contain zero full cohorts and zero hard-fatigued instructors.",
        )
    )

    bad_windows = [
        item.cohort_id
        for item in slate
        if item.cohort_id in window_results and not window_results[item.cohort_id].is_open
    ]
    checks.append(
        ConservationCheckItem(
            check_name="half_open_enrollment_window_membership",
            passed=len(bad_windows) == 0,
            expected="0",
            actual=str(len(bad_windows)),
            detail="Every ranked cohort must strictly belong to open [open_ts, close_ts) interval.",
        )
    )

    ood_leaks = [
        item.cohort_id
        for item in slate
        if item.cohort_id in completion_preds and completion_preds[item.cohort_id].abstained
    ]
    checks.append(
        ConservationCheckItem(
            check_name="ood_abstained_exclusion",
            passed=len(ood_leaks) == 0,
            expected="0",
            actual=str(len(ood_leaks)),
            detail="OOD-abstained courses must not slip into final slate.",
        )
    )

    violations = (
        diversity_outcome.metrics.window_violation_count if diversity_outcome.metrics else 0
    )
    checks.append(
        ConservationCheckItem(
            check_name="subject_sliding_window_diversity",
            passed=violations == 0,
            expected="0",
            actual=str(violations),
            detail="No contiguous sliding window may exceed the configured per-subject cap.",
        )
    )

    all_passed = all(c.passed for c in checks)
    return tuple(checks), all_passed


def make_receipt_id(request_id: str, learner_id: str, evaluated_ts: int, ledger_ver: int) -> str:
    raw = f"{request_id}|{learner_id}|{evaluated_ts}|{ledger_ver}".encode("utf-8")
    return f"RCPT-{hashlib.sha256(raw).hexdigest()[:12].upper()}"


def export_receipt_json_atomic(
    export_dir: str | Path,
    receipt_id: str,
    payload: Mapping[str, Any],
) -> Path:
    """Write receipt JSON atomically using temporary file + fsync + os.replace."""
    target_dir = Path(export_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"{receipt_id}.json"

    encoded = (json.dumps(dict(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{receipt_id}.", suffix=".tmp", dir=str(target_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(target_path))
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def verify_receipt_digest_integrity(receipt_path: str | Path) -> dict[str, Any]:
    """Load exported receipt JSON and verify required reconciliation keys exist."""
    path = Path(receipt_path)
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    required = {
        "receipt_id",
        "request_id",
        "learner_id",
        "ledger_version_after",
        "conservation_passed",
        "final_slate",
    }
    missing = sorted(required - set(data.keys()))
    if missing:
        raise ValueError(f"Receipt {path} missing required keys: {', '.join(missing)}")
    return data
