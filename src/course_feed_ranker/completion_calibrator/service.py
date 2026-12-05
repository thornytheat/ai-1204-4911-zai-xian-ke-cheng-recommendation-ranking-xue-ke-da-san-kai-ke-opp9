"""Service facade for completion probability fusion, calibration, and OOD abstention."""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from course_feed_ranker.completion_calibrator.contracts import (
    CalibrationFitReport,
    CalibrationSample,
    CalibratorConfig,
    CompletionPrediction,
    CompletionScoreInput,
)
from course_feed_ranker.completion_calibrator.logit_temperature_calibrator import (
    fit_temperature_scaler,
    score_batch_invariant,
    score_single_candidate_invariant,
)
from course_feed_ranker.learner_skill_matcher.contracts import SkillMatchAssessment


class CompletionCalibratorService:
    """Manages scalar temperature fitting and batch-invariant completion scoring."""

    def __init__(self, config: CalibratorConfig | None = None) -> None:
        self.config = config or CalibratorConfig()
        self._temperature = self.config.default_temperature
        self._last_fit_report: CalibrationFitReport | None = None

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "CompletionCalibratorService":
        return cls(CalibratorConfig.from_policy(policy))

    @property
    def active_temperature(self) -> float:
        return self._temperature

    @property
    def last_fit_report(self) -> CalibrationFitReport | None:
        return self._last_fit_report

    def parse_calibration_samples(
        self, raw_pairs: Iterable[dict[str, Any]]
    ) -> list[CalibrationSample]:
        return [
            CalibrationSample(logit=float(row["logit"]), completed=int(row["completed"]))
            for row in raw_pairs
        ]

    def fit_temperature(self, samples: Sequence[CalibrationSample]) -> CalibrationFitReport:
        report = fit_temperature_scaler(samples, self.config)
        self._temperature = report.fitted_temperature
        self._last_fit_report = report
        return report

    def build_inputs_from_matches(
        self,
        cohort_rows: Iterable[dict[str, Any]],
        skill_matches: dict[str, SkillMatchAssessment],
    ) -> list[CompletionScoreInput]:
        inputs: list[CompletionScoreInput] = []
        for row in cohort_rows:
            cid = str(row["cohort_id"])
            match = skill_matches.get(cid)
            readiness = match.prereq_readiness if match else 0.5
            commit_ratio = match.weekly_commitment_ratio if match else 0.8
            inputs.append(
                CompletionScoreInput(
                    cohort_id=cid,
                    subject=str(row["subject"]),
                    head_logits=tuple(float(v) for v in (row.get("head_logits") or [0.0])),
                    prereq_readiness=readiness,
                    course_hours=float(row.get("course_hours", 20.0)),
                    weekly_commitment_ratio=commit_ratio,
                    is_padding=bool(row.get("is_padding", False)),
                )
            )
        return inputs

    def score_single(self, item: CompletionScoreInput) -> CompletionPrediction:
        return score_single_candidate_invariant(item, self._temperature, self.config)

    def score_batch(
        self,
        items: Iterable[CompletionScoreInput],
        drop_padding: bool = False,
    ) -> list[CompletionPrediction]:
        preds = score_batch_invariant(items, self._temperature, self.config)
        if drop_padding:
            return [p for p in preds if not p.is_padding]
        return preds

    def score_batch_map(
        self, items: Iterable[CompletionScoreInput]
    ) -> dict[str, CompletionPrediction]:
        preds = self.score_batch(items, drop_padding=True)
        return {p.cohort_id: p for p in preds}
