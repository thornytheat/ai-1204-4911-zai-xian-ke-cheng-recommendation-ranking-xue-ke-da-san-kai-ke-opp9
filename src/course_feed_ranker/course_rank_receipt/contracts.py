"""Public contracts for end-to-end course ranking requests and reconciled audit receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CourseRankRequest:
    request_id: str
    learner_id: str
    request_ts: int
    requested_slots: int
    weekly_available_hours: float
    preferred_subjects: tuple[str, ...] = field(default_factory=tuple)
    skill_events: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    interaction_logs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    candidate_cohort_ids: tuple[str, ...] = field(default_factory=tuple)
    positive_cohort_ids: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CourseRankRequest":
        return cls(
            request_id=str(payload["request_id"]),
            learner_id=str(payload["learner_id"]),
            request_ts=int(payload["request_ts"]),
            requested_slots=int(payload.get("requested_slots", 6)),
            weekly_available_hours=float(payload.get("weekly_available_hours", 5.0)),
            preferred_subjects=tuple(str(s) for s in (payload.get("preferred_subjects") or [])),
            skill_events=tuple(dict(e) for e in (payload.get("skill_events") or [])),
            interaction_logs=tuple(dict(e) for e in (payload.get("interaction_logs") or [])),
            candidate_cohort_ids=tuple(
                str(c) for c in (payload.get("candidate_cohort_ids") or [])
            ),
            positive_cohort_ids=tuple(
                str(c) for c in (payload.get("positive_cohort_ids") or [])
            ),
        )


@dataclass(frozen=True)
class ConservationCheckItem:
    check_name: str
    passed: bool
    expected: str
    actual: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CourseRankReceipt:
    receipt_id: str
    request_id: str
    learner_id: str
    policy_version: str
    evaluated_ts: int
    ledger_version_before: int
    ledger_version_after: int
    allocation_id: str
    requested_slots: int
    effective_slots: int
    slate_size: int
    bucket_quotas: dict[str, int]
    bucket_filled: dict[str, int]
    final_slate: tuple[dict[str, Any], ...]
    filtered_out: dict[str, str]
    deferred_cohort_ids: tuple[str, ...]
    evaluation_metrics: dict[str, Any]
    conservation_checks: tuple[ConservationCheckItem, ...]
    conservation_passed: bool
    future_leak_blocked_count: int
    ood_abstained_count: int
    exposures_recorded: int
    export_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "learner_id": self.learner_id,
            "policy_version": self.policy_version,
            "evaluated_ts": self.evaluated_ts,
            "ledger_version_before": self.ledger_version_before,
            "ledger_version_after": self.ledger_version_after,
            "allocation_id": self.allocation_id,
            "requested_slots": self.requested_slots,
            "effective_slots": self.effective_slots,
            "slate_size": self.slate_size,
            "bucket_quotas": dict(self.bucket_quotas),
            "bucket_filled": dict(self.bucket_filled),
            "final_slate": [dict(item) for item in self.final_slate],
            "filtered_out": dict(self.filtered_out),
            "deferred_cohort_ids": list(self.deferred_cohort_ids),
            "evaluation_metrics": dict(self.evaluation_metrics),
            "conservation_checks": [chk.to_dict() for chk in self.conservation_checks],
            "conservation_passed": self.conservation_passed,
            "future_leak_blocked_count": self.future_leak_blocked_count,
            "ood_abstained_count": self.ood_abstained_count,
            "exposures_recorded": self.exposures_recorded,
            "export_path": self.export_path,
        }
