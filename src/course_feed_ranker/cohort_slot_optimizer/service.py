"""Service facade for seat-aware cohort slot allocation persisted to SQLite WAL."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any, Iterable, Mapping

from course_feed_ranker.cohort_slot_optimizer.contracts import (
    AllocatedCohortCandidate,
    SlotAllocationPlan,
    SlotOptimizerConfig,
)
from course_feed_ranker.cohort_slot_optimizer.seat_remainder_solver import (
    allocate_hamilton_largest_remainder,
    compute_candidate_utility,
    solve_bucketed_cohort_selection,
)
from course_feed_ranker.completion_calibrator.contracts import CompletionPrediction
from course_feed_ranker.core.cohort_ledger_db import CohortInventoryRecord, CohortLedgerDB
from course_feed_ranker.enrollment_clock_decay.contracts import WindowUrgencyResult
from course_feed_ranker.instructor_fatigue_guard.contracts import CohortAvailabilityAssessment
from course_feed_ranker.learner_skill_matcher.contracts import SkillMatchAssessment


class CohortSlotOptimizerService:
    """Consumes seat balances, window urgency, calibration, and fatigue to solve conserved slots."""

    def __init__(
        self,
        ledger_db: CohortLedgerDB | None = None,
        config: SlotOptimizerConfig | None = None,
    ) -> None:
        self.ledger_db = ledger_db
        self.config = config or SlotOptimizerConfig()

    @classmethod
    def from_policy(
        cls, policy: dict[str, Any], ledger_db: CohortLedgerDB | None = None
    ) -> "CohortSlotOptimizerService":
        return cls(ledger_db=ledger_db, config=SlotOptimizerConfig.from_policy(policy))

    def allocate_quotas(
        self,
        total_slots: int,
        shares: Mapping[str, Decimal],
        capacities: Mapping[str, int] | None = None,
    ) -> dict[str, int]:
        return allocate_hamilton_largest_remainder(total_slots, shares, capacities)

    def build_and_solve_plan(
        self,
        request_id: str,
        learner_id: str,
        requested_slots: int,
        now_ts: int,
        cohorts: Iterable[CohortInventoryRecord],
        skill_matches: Mapping[str, SkillMatchAssessment],
        completion_preds: Mapping[str, CompletionPrediction],
        window_results: Mapping[str, WindowUrgencyResult],
        availability_map: Mapping[str, CohortAvailabilityAssessment],
    ) -> SlotAllocationPlan:
        eligible_candidates: list[AllocatedCohortCandidate] = []
        filtered_out: dict[str, str] = {}

        for cohort in cohorts:
            cid = cohort.cohort_id
            win = window_results.get(cid)
            avail = availability_map.get(cid)
            comp = completion_preds.get(cid)
            match = skill_matches.get(cid)

            if win is None or not win.is_open:
                state = win.window_state if win else "MISSING_WINDOW"
                filtered_out[cid] = f"window_closed:{state}"
                continue
            if avail is None or not avail.eligible:
                reason = avail.block_reason if avail else "availability_missing"
                filtered_out[cid] = reason
                continue
            if comp is not None and comp.abstained:
                filtered_out[cid] = f"ood_abstained:{comp.abstention_reason}"
                continue

            cal_prob = comp.calibrated_probability if comp else 0.5
            skill_score = match.combined_skill_score if match else 0.5
            utility = compute_candidate_utility(
                calibrated_completion=cal_prob,
                skill_match_score=skill_score,
                urgency_score=win.urgency_score,
                countdown_boost=win.countdown_boost,
                fatigue_penalty=avail.fatigue_penalty,
                is_ood_abstained=bool(comp.abstained) if comp else False,
                config=self.config,
            )
            eligible_candidates.append(
                AllocatedCohortCandidate(
                    cohort_id=cid,
                    course_id=cohort.course_id,
                    title=cohort.title,
                    subject=cohort.subject,
                    instructor_id=cohort.instructor_id,
                    is_newcomer=cohort.is_newcomer,
                    remaining_seats=avail.remaining_seats,
                    cohort_version=avail.cohort_version,
                    calibrated_completion=cal_prob,
                    skill_match_score=skill_score,
                    urgency_score=win.urgency_score,
                    countdown_boost=win.countdown_boost,
                    fatigue_penalty=avail.fatigue_penalty,
                    utility_score=utility,
                    allocated_bucket="newcomer" if cohort.is_newcomer else "established",
                    is_ood_abstained=bool(comp.abstained) if comp else False,
                )
            )

        selected, bucket_quotas, bucket_filled = solve_bucketed_cohort_selection(
            candidates=eligible_candidates,
            requested_slots=requested_slots,
            config=self.config,
        )
        effective_slots = min(max(0, int(requested_slots)), len(eligible_candidates))
        quota_conserved = (
            sum(bucket_quotas.values()) == effective_slots
            and sum(bucket_filled.values()) == effective_slots
            and len(selected) == effective_slots
        )

        digest = hashlib.sha256(
            f"{request_id}:{learner_id}:{now_ts}:{len(selected)}".encode("utf-8")
        ).hexdigest()[:10]
        allocation_id = f"ALLOC-{digest.upper()}"
        ledger_version = 1

        plan = SlotAllocationPlan(
            allocation_id=allocation_id,
            request_id=request_id,
            learner_id=learner_id,
            ledger_version=ledger_version,
            requested_slots=int(requested_slots),
            effective_slots=effective_slots,
            bucket_quotas=bucket_quotas,
            bucket_filled=bucket_filled,
            selected_candidates=tuple(selected),
            filtered_out=filtered_out,
            quota_conserved=quota_conserved,
        )

        if self.ledger_db is not None:
            ledger_version = self.ledger_db.save_slot_allocation(
                allocation_id=allocation_id,
                request_id=request_id,
                learner_id=learner_id,
                requested_slots=int(requested_slots),
                allocated_slots=effective_slots,
                newcomer_quota=bucket_quotas.get("newcomer", 0),
                established_quota=bucket_quotas.get("established", 0),
                payload=plan.to_dict(),
                created_ts=now_ts,
            )
            plan = SlotAllocationPlan(
                allocation_id=plan.allocation_id,
                request_id=plan.request_id,
                learner_id=plan.learner_id,
                ledger_version=ledger_version,
                requested_slots=plan.requested_slots,
                effective_slots=plan.effective_slots,
                bucket_quotas=plan.bucket_quotas,
                bucket_filled=plan.bucket_filled,
                selected_candidates=plan.selected_candidates,
                filtered_out=plan.filtered_out,
                quota_conserved=plan.quota_conserved,
            )

        return plan
