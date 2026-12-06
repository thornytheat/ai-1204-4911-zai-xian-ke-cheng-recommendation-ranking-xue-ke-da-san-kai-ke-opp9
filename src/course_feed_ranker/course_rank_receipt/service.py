"""End-to-end course ranking orchestrator, conservation reconciliation, and receipt service."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from course_feed_ranker.cohort_slot_optimizer.service import CohortSlotOptimizerService
from course_feed_ranker.completion_calibrator.service import CompletionCalibratorService
from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB
from course_feed_ranker.course_rank_receipt.contracts import CourseRankReceipt, CourseRankRequest
from course_feed_ranker.course_rank_receipt.reconciliation_audit import (
    build_conservation_audit,
    export_receipt_json_atomic,
    make_receipt_id,
)
from course_feed_ranker.enrollment_clock_decay.service import EnrollmentClockDecayService
from course_feed_ranker.instructor_fatigue_guard.service import InstructorFatigueGuardService
from course_feed_ranker.learner_skill_matcher.contracts import CourseSkillRequirement
from course_feed_ranker.learner_skill_matcher.service import LearnerSkillMatcherService
from course_feed_ranker.subject_diversity_cap.service import SubjectDiversityCapService
from course_feed_ranker.waitlist_promotion.service import WaitlistPromotionService


class CourseRankReceiptService:
    """Orchestrates M1..M6, verifies conservation, updates exposure ledger, and writes atomic receipts."""

    def __init__(
        self,
        ledger_db: CohortLedgerDB,
        policy: dict[str, Any],
        receipt_dir: str | Path,
        calibrator: CompletionCalibratorService | None = None,
    ) -> None:
        self.ledger_db = ledger_db
        self.policy = policy
        self.receipt_dir = Path(receipt_dir)
        self.skill_matcher = LearnerSkillMatcherService.from_policy(policy)
        self.calibrator = calibrator or CompletionCalibratorService.from_policy(policy)
        self.clock_decay = EnrollmentClockDecayService.from_policy(policy, ledger_db=ledger_db)
        self.fatigue_guard = InstructorFatigueGuardService.from_policy(policy, ledger_db=ledger_db)
        self.slot_optimizer = CohortSlotOptimizerService.from_policy(policy, ledger_db=ledger_db)
        self.diversity_cap = SubjectDiversityCapService.from_policy(policy)
        self.waitlist = WaitlistPromotionService.from_policy(policy, ledger_db=ledger_db)

    def calibrate_from_pairs(self, raw_pairs: Iterable[dict[str, Any]]) -> dict[str, Any]:
        samples = self.calibrator.parse_calibration_samples(raw_pairs)
        report = self.calibrator.fit_temperature(samples)
        return report.to_dict()

    def execute_ranking_request(
        self,
        request: CourseRankRequest,
        record_exposures: bool = True,
    ) -> CourseRankReceipt:
        ledger_ver_before = self.ledger_db.get_ledger_version()
        candidate_ids = list(request.candidate_cohort_ids) if request.candidate_cohort_ids else None
        cohorts = self.ledger_db.list_cohorts(candidate_ids)

        # M1: Causal point-in-time learner profile & SNIPS subject affinity
        skill_events = self.skill_matcher.parse_skill_events(request.skill_events)
        interaction_logs = self.skill_matcher.parse_interaction_logs(request.interaction_logs)
        profile = self.skill_matcher.build_profile(
            learner_id=request.learner_id,
            request_ts=request.request_ts,
            skill_events=skill_events,
            interaction_logs=interaction_logs,
        )
        requirements = [
            CourseSkillRequirement(
                cohort_id=c.cohort_id,
                course_id=c.course_id,
                subject=c.subject,
                prerequisites=c.prerequisites,
                course_hours=c.course_hours,
                weekly_hours_required=c.weekly_hours_required,
            )
            for c in cohorts
        ]
        skill_matches = self.skill_matcher.match_candidates(
            profile=profile,
            requirements=requirements,
            preferred_subjects=request.preferred_subjects,
            weekly_available_hours=request.weekly_available_hours,
        )

        # M2: Numerically stable completion rate fusion, temperature calibration, OOD check
        score_inputs = self.calibrator.build_inputs_from_matches(
            cohort_rows=[c.to_dict() for c in cohorts],
            skill_matches=skill_matches,
        )
        completion_preds = self.calibrator.score_batch_map(score_inputs)

        # M3: Half-open [open, close) enrollment window & countdown urgency (persisted in SQLite WAL)
        window_specs = self.clock_decay.specs_from_records(cohorts)
        window_results = self.clock_decay.evaluate_and_persist(
            request_id=request.request_id,
            specs=window_specs,
            now_ts=request.request_ts,
        )

        # M5: Instructor rolling exposure fatigue & full-cohort gating (SQLite WAL)
        availability_map, _ = self.fatigue_guard.assess_cohorts(
            learner_id=request.learner_id,
            cohorts=cohorts,
            now_ts=request.request_ts,
        )

        # M6: Hamilton largest-remainder newcomer/established slot conservation (SQLite WAL)
        allocation_plan = self.slot_optimizer.build_and_solve_plan(
            request_id=request.request_id,
            learner_id=request.learner_id,
            requested_slots=request.requested_slots,
            now_ts=request.request_ts,
            cohorts=cohorts,
            skill_matches=skill_matches,
            completion_preds=completion_preds,
            window_results=window_results,
            availability_map=availability_map,
        )

        # M4: Sliding-window subject diversity cap & safe ranking evaluation
        diversity_outcome = self.diversity_cap.rerank(
            candidates=allocation_plan.selected_candidates,
            target_size=request.requested_slots,
            positive_cohort_ids=request.positive_cohort_ids,
        )

        # M7: Cross-module reconciliation audit, exposure ledger update, atomic JSON receipt
        checks, conservation_passed = build_conservation_audit(
            allocation_plan=allocation_plan,
            diversity_outcome=diversity_outcome,
            window_results=window_results,
            availability_map=availability_map,
            completion_preds=completion_preds,
        )

        exposures_recorded = 0
        if record_exposures and diversity_outcome.slate:
            exposed_pairs = [
                (item.cohort_id, item.instructor_id) for item in diversity_outcome.slate
            ]
            ledger_ver_after = self.fatigue_guard.record_slate_exposures(
                learner_id=request.learner_id,
                request_id=request.request_id,
                exposed_items=exposed_pairs,
                now_ts=request.request_ts,
            )
            exposures_recorded = len(exposed_pairs)
        else:
            ledger_ver_after = self.ledger_db.get_ledger_version()

        receipt_id = make_receipt_id(
            request_id=request.request_id,
            learner_id=request.learner_id,
            evaluated_ts=request.request_ts,
            ledger_ver=ledger_ver_after,
        )
        ood_abstained_count = sum(1 for pred in completion_preds.values() if pred.abstained)
        future_leak_count = len(profile.leaked_future_events) + profile.leaked_future_logs_dropped

        provisional_receipt = CourseRankReceipt(
            receipt_id=receipt_id,
            request_id=request.request_id,
            learner_id=request.learner_id,
            policy_version=str(self.policy.get("policy_version", "unknown")),
            evaluated_ts=request.request_ts,
            ledger_version_before=ledger_ver_before,
            ledger_version_after=ledger_ver_after,
            allocation_id=allocation_plan.allocation_id,
            requested_slots=request.requested_slots,
            effective_slots=allocation_plan.effective_slots,
            slate_size=len(diversity_outcome.slate),
            bucket_quotas=allocation_plan.bucket_quotas,
            bucket_filled=allocation_plan.bucket_filled,
            final_slate=tuple(item.to_dict() for item in diversity_outcome.slate),
            filtered_out=allocation_plan.filtered_out,
            deferred_cohort_ids=diversity_outcome.deferred_cohort_ids,
            evaluation_metrics=(
                diversity_outcome.metrics.to_dict() if diversity_outcome.metrics else {}
            ),
            conservation_checks=checks,
            conservation_passed=conservation_passed,
            future_leak_blocked_count=future_leak_count,
            ood_abstained_count=ood_abstained_count,
            exposures_recorded=exposures_recorded,
            export_path="",
        )

        export_path = export_receipt_json_atomic(
            export_dir=self.receipt_dir,
            receipt_id=receipt_id,
            payload=provisional_receipt.to_dict(),
        )
        final_receipt = CourseRankReceipt(
            **{**provisional_receipt.__dict__, "export_path": str(export_path)}
        )

        self.ledger_db.save_rank_receipt(
            receipt_id=receipt_id,
            request_id=request.request_id,
            learner_id=request.learner_id,
            ledger_version=ledger_ver_after,
            conservation_passed=conservation_passed,
            slate_size=final_receipt.slate_size,
            payload=final_receipt.to_dict(),
            export_path=str(export_path),
            created_ts=request.request_ts,
        )
        return final_receipt

    def list_recent_receipts(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.ledger_db.list_rank_receipts(limit=limit)
