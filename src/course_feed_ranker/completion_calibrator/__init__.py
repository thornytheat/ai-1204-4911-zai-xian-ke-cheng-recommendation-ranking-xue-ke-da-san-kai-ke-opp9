"""M2: Numerically stable completion probability calibration with ECE reduction, OOD guard, and batch invariance."""

from __future__ import annotations

from course_feed_ranker.completion_calibrator.contracts import (
    CalibrationFitReport,
    CalibrationSample,
    CalibratorConfig,
    CompletionPrediction,
    CompletionScoreInput,
)
from course_feed_ranker.completion_calibrator.service import CompletionCalibratorService

__all__ = [
    "CalibrationFitReport",
    "CalibrationSample",
    "CalibratorConfig",
    "CompletionPrediction",
    "CompletionScoreInput",
    "CompletionCalibratorService",
]
