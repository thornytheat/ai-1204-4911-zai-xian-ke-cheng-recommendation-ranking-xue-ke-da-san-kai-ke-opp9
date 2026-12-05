"""Unit tests for M2 completion_calibrator covering , , and ."""

from __future__ import annotations

import math
import unittest

from course_feed_ranker.completion_calibrator.contracts import (
    CalibrationSample,
    CalibratorConfig,
    CompletionScoreInput,
)
from course_feed_ranker.completion_calibrator.service import CompletionCalibratorService


class TestCompletionCalibrator(unittest.TestCase):
    def setUp(self) -> None:
        self.config = CalibratorConfig()
        self.service = CompletionCalibratorService(self.config)

    def test_extreme_logits_logsumexp_and_sigmoid_stability(self) -> None:
        """Extreme logits +-400 must never raise OverflowError or emit NaN/Inf."""
        high_item = CompletionScoreInput(
            cohort_id="COH-HI",
            subject="computer_science",
            head_logits=(400.0, 399.0, 402.0, 396.5),
            prereq_readiness=0.75,
            course_hours=24.0,
            weekly_commitment_ratio=0.80,
        )
        low_item = CompletionScoreInput(
            cohort_id="COH-LO",
            subject="computer_science",
            head_logits=(-400.0, -402.0, -398.0, -405.0),
            prereq_readiness=0.75,
            course_hours=24.0,
            weekly_commitment_ratio=0.80,
        )
        pred_hi = self.service.score_single(high_item)
        pred_lo = self.service.score_single(low_item)

        self.assertTrue(math.isfinite(pred_hi.fused_logit))
        self.assertTrue(math.isfinite(pred_lo.fused_logit))
        self.assertGreaterEqual(pred_hi.calibrated_probability, 0.999999)
        self.assertLessEqual(pred_hi.calibrated_probability, 1.0)
        self.assertGreaterEqual(pred_lo.calibrated_probability, 0.0)
        self.assertLessEqual(pred_lo.calibrated_probability, 1e-6)

    def test_temperature_scaling_reduces_nll_and_ece(self) -> None:
        """Temperature scaling on overconfident logits must lower NLL and ECE."""
        pairs = [
            CalibrationSample(logit=3.6, completed=1),
            CalibrationSample(logit=3.2, completed=0),
            CalibrationSample(logit=2.9, completed=1),
            CalibrationSample(logit=2.7, completed=0),
            CalibrationSample(logit=2.3, completed=1),
            CalibrationSample(logit=2.1, completed=0),
            CalibrationSample(logit=1.8, completed=1),
            CalibrationSample(logit=1.5, completed=0),
            CalibrationSample(logit=-1.6, completed=1),
            CalibrationSample(logit=-2.0, completed=0),
            CalibrationSample(logit=-2.5, completed=1),
            CalibrationSample(logit=-3.1, completed=0),
            CalibrationSample(logit=-3.4, completed=0),
            CalibrationSample(logit=3.0, completed=1),
        ]
        report = self.service.fit_temperature(pairs)
        self.assertGreater(report.fitted_temperature, 1.0)
        self.assertLess(report.nll_after, report.nll_before)
        self.assertLessEqual(report.ece_after, report.ece_before)
        self.assertAlmostEqual(self.service.active_temperature, report.fitted_temperature, places=6)

    def test_ood_unknown_subject_abstention(self) -> None:
        """Unknown subject taxonomy triggers OOD abstention instead of high confidence."""
        ood_item = CompletionScoreInput(
            cohort_id="COH-OOD",
            subject="esoteric_alchemy_99",
            head_logits=(3.5, 3.4, 3.6, 3.2),
            prereq_readiness=0.72,
            course_hours=24.0,
            weekly_commitment_ratio=0.80,
        )
        pred = self.service.score_single(ood_item)
        self.assertTrue(pred.is_ood)
        self.assertTrue(pred.abstained)
        self.assertIn("unknown_subject", pred.abstention_reason)
        self.assertLessEqual(pred.calibrated_probability, self.config.ood_fallback_probability)

    def test_ood_extreme_feature_zscore_triggers_abstention(self) -> None:
        """Extreme out-of-distribution course hours triggers feature OOD abstention."""
        extreme_feat = CompletionScoreInput(
            cohort_id="COH-HOURS-900",
            subject="mathematics",
            head_logits=(2.0, 1.8, 1.9),
            prereq_readiness=0.70,
            course_hours=900.0,
            weekly_commitment_ratio=0.85,
        )
        pred = self.service.score_single(extreme_feat)
        self.assertTrue(pred.is_ood)
        self.assertTrue(pred.abstained)
        self.assertIn("feature_ood_zscore", pred.abstention_reason)

    def test_batch_invariance_solo_vs_padded_batch_6(self) -> None:
        """Scoring batch=1 yields bit-for-bit identical result to padded batch=6."""
        target = CompletionScoreInput(
            cohort_id="COH-TARGET",
            subject="computer_science",
            head_logits=(1.52, 1.14, 1.21, 0.70),
            prereq_readiness=0.78,
            course_hours=24.0,
            weekly_commitment_ratio=0.75,
        )
        pads = [
            CompletionScoreInput(
                cohort_id=f"PAD-{i}",
                subject="economics",
                head_logits=(float(i * 5 - 10), float(i * 4 - 8)),
                prereq_readiness=0.1 * i,
                course_hours=10.0 * (i + 1),
                weekly_commitment_ratio=0.4 * (i + 1),
                is_padding=True,
            )
            for i in range(1, 6)
        ]
        solo = self.service.score_batch([target])[0]
        padded_batch = self.service.score_batch([target, *pads])
        self.assertEqual(len(padded_batch), 6)
        self.assertEqual(solo.fused_logit, padded_batch[0].fused_logit)
        self.assertEqual(solo.scaled_logit, padded_batch[0].scaled_logit)
        self.assertEqual(solo.calibrated_probability, padded_batch[0].calibrated_probability)
        self.assertEqual(solo.ood_distance, padded_batch[0].ood_distance)

    def test_drop_padding_and_empty_calibration_samples_handling(self) -> None:
        report = self.service.fit_temperature([])
        self.assertEqual(report.sample_count, 0)
        self.assertEqual(report.fitted_temperature, self.config.default_temperature)

        real_item = CompletionScoreInput("COH-REAL", "mathematics", (1.0, 1.2), 0.7, 22.0, 0.8, False)
        pad_item = CompletionScoreInput("PAD-0", "mathematics", (0.0,), 0.5, 20.0, 0.8, True)
        mapped = self.service.score_batch_map([real_item, pad_item])
        self.assertEqual(list(mapped.keys()), ["COH-REAL"])


if __name__ == "__main__":
    unittest.main()
