"""Public contracts for completion rate calibration, OOD abstention, and batch-invariant scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CalibratorConfig:
    default_temperature: float = 1.35
    temp_search_low: float = 0.25
    temp_search_high: float = 4.5
    ece_bins: int = 10
    ood_zscore_threshold: float = 3.5
    ood_fallback_probability: float = 0.12
    known_subjects: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {
                "mathematics",
                "computer_science",
                "data_engineering",
                "economics",
                "product_design",
                "applied_physics",
                "english_writing",
            }
        )
    )
    feature_means: dict[str, float] = field(
        default_factory=lambda: {
            "prereq_readiness": 0.68,
            "course_hours": 24.0,
            "weekly_commitment_ratio": 0.85,
        }
    )
    feature_stds: dict[str, float] = field(
        default_factory=lambda: {
            "prereq_readiness": 0.18,
            "course_hours": 10.0,
            "weekly_commitment_ratio": 0.35,
        }
    )

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "CalibratorConfig":
        sec = policy.get("completion_calibrator") or {}
        known = frozenset(sec.get("known_subjects") or cls().known_subjects)
        means = {str(k): float(v) for k, v in (sec.get("feature_means") or cls().feature_means).items()}
        stds = {str(k): float(v) for k, v in (sec.get("feature_stds") or cls().feature_stds).items()}
        return cls(
            default_temperature=float(sec.get("default_temperature", 1.35)),
            temp_search_low=float(sec.get("temp_search_low", 0.25)),
            temp_search_high=float(sec.get("temp_search_high", 4.5)),
            ece_bins=int(sec.get("ece_bins", 10)),
            ood_zscore_threshold=float(sec.get("ood_zscore_threshold", 3.5)),
            ood_fallback_probability=float(sec.get("ood_fallback_probability", 0.12)),
            known_subjects=known,
            feature_means=means,
            feature_stds=stds,
        )


@dataclass(frozen=True)
class CalibrationSample:
    logit: float
    completed: int


@dataclass(frozen=True)
class CompletionScoreInput:
    cohort_id: str
    subject: str
    head_logits: tuple[float, ...]
    prereq_readiness: float
    course_hours: float
    weekly_commitment_ratio: float
    is_padding: bool = False


@dataclass(frozen=True)
class CalibrationFitReport:
    fitted_temperature: float
    nll_before: float
    nll_after: float
    ece_before: float
    ece_after: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fitted_temperature": round(self.fitted_temperature, 6),
            "nll_before": round(self.nll_before, 6),
            "nll_after": round(self.nll_after, 6),
            "ece_before": round(self.ece_before, 6),
            "ece_after": round(self.ece_after, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class CompletionPrediction:
    cohort_id: str
    subject: str
    fused_logit: float
    scaled_logit: float
    raw_probability: float
    calibrated_probability: float
    temperature_used: float
    ood_distance: float
    is_ood: bool
    abstained: bool
    abstention_reason: str
    is_padding: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "subject": self.subject,
            "fused_logit": round(self.fused_logit, 6),
            "scaled_logit": round(self.scaled_logit, 6),
            "raw_probability": round(self.raw_probability, 6),
            "calibrated_probability": round(self.calibrated_probability, 6),
            "temperature_used": round(self.temperature_used, 6),
            "ood_distance": round(self.ood_distance, 6),
            "is_ood": self.is_ood,
            "abstained": self.abstained,
            "abstention_reason": self.abstention_reason,
            "is_padding": self.is_padding,
        }
