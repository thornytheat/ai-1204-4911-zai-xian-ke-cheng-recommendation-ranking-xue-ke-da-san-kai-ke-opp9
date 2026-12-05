"""LogSumExp fusion, temperature scaling ECE calibrator, OOD rejection, and batch invariance."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from course_feed_ranker.completion_calibrator.contracts import (
    CalibrationFitReport,
    CalibrationSample,
    CalibratorConfig,
    CompletionPrediction,
    CompletionScoreInput,
)


def stable_log_sum_exp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow/underflow for extreme logits."""
    if not values:
        return 0.0
    finite_vals = [float(v) for v in values if math.isfinite(float(v))]
    if not finite_vals:
        return 0.0
    anchor = max(finite_vals)
    shifted_sum = sum(math.exp(v - anchor) for v in finite_vals)
    return anchor + math.log(shifted_sum)


def stable_sigmoid(logit: float) -> float:
    """Evaluate 1 / (1 + exp(-z)) safely across extreme positive/negative logits."""
    z = float(logit)
    if math.isnan(z):
        return 0.5
    if z >= 0.0:
        if z > 700.0:
            return 1.0
        exp_neg = math.exp(-z)
        return 1.0 / (1.0 + exp_neg)
    if z < -700.0:
        return 0.0
    exp_pos = math.exp(z)
    return exp_pos / (1.0 + exp_pos)


def stable_binary_nll(logit: float, label: int) -> float:
    """Compute log(1 + exp(z)) - y * z stably using softplus branch."""
    z = float(logit)
    y = 1.0 if int(label) > 0 else 0.0
    if z >= 0.0:
        softplus = z + math.log1p(math.exp(-z)) if z < 700.0 else z
    else:
        softplus = math.log1p(math.exp(z)) if z > -700.0 else 0.0
    return softplus - y * z


def fuse_multihead_completion_logits(
    head_logits: Sequence[float],
    prereq_readiness: float,
    weekly_commitment_ratio: float,
) -> float:
    """Fuse multi-head course logits via centered LogSumExp mean plus per-sample adjustments."""
    if not head_logits:
        base_logit = 0.0
    else:
        lse = stable_log_sum_exp(head_logits)
        base_logit = lse - math.log(len(head_logits))
    readiness_term = 0.85 * (float(prereq_readiness) - 0.5)
    load_term = -0.35 * max(0.0, float(weekly_commitment_ratio) - 1.0)
    return base_logit + readiness_term + load_term


def compute_ece(
    probabilities: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across equal-width confidence bins."""
    n = len(probabilities)
    if n == 0 or n != len(labels):
        return 0.0
    bins = max(1, int(num_bins))
    bucket_probs: list[list[float]] = [[] for _ in range(bins)]
    bucket_labels: list[list[float]] = [[] for _ in range(bins)]
    for prob, lbl in zip(probabilities, labels):
        p = max(0.0, min(1.0, float(prob)))
        idx = min(bins - 1, int(p * bins))
        bucket_probs[idx].append(p)
        bucket_labels[idx].append(1.0 if int(lbl) > 0 else 0.0)
    ece = 0.0
    for probs, lbls in zip(bucket_probs, bucket_labels):
        if not probs:
            continue
        avg_conf = sum(probs) / len(probs)
        avg_acc = sum(lbls) / len(lbls)
        ece += (len(probs) / n) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_scaler(
    samples: Sequence[CalibrationSample],
    config: CalibratorConfig,
) -> CalibrationFitReport:
    """Fit scalar temperature T minimizing NLL over calibration pairs to lower ECE."""
    if not samples:
        return CalibrationFitReport(
            fitted_temperature=config.default_temperature,
            nll_before=0.0,
            nll_after=0.0,
            ece_before=0.0,
            ece_after=0.0,
            sample_count=0,
        )

    def eval_nll(temp: float) -> float:
        safe_t = max(1e-4, temp)
        total = sum(stable_binary_nll(s.logit / safe_t, s.completed) for s in samples)
        return total / len(samples)

    raw_probs = [stable_sigmoid(s.logit) for s in samples]
    labels = [1 if int(s.completed) > 0 else 0 for s in samples]
    nll_before = eval_nll(1.0)
    ece_before = compute_ece(raw_probs, labels, config.ece_bins)

    # Coarse grid followed by golden-section refinement for deterministic convergence
    low = max(0.05, config.temp_search_low)
    high = max(low + 0.1, config.temp_search_high)
    grid_steps = 40
    best_t = 1.0
    best_loss = eval_nll(1.0)
    step = (high - low) / grid_steps
    for i in range(grid_steps + 1):
        cand_t = low + i * step
        loss = eval_nll(cand_t)
        if loss < best_loss:
            best_loss = loss
            best_t = cand_t

    left = max(low, best_t - step)
    right = min(high, best_t + step)
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    c = right - phi * (right - left)
    d = left + phi * (right - left)
    fc = eval_nll(c)
    fd = eval_nll(d)
    for _ in range(36):
        if fc < fd:
            right = d
            d = c
            fd = fc
            c = right - phi * (right - left)
            fc = eval_nll(c)
        else:
            left = c
            c = d
            fc = fd
            d = left + phi * (right - left)
            fd = eval_nll(d)

    fitted_t = (left + right) * 0.5
    nll_after = eval_nll(fitted_t)
    cal_probs = [stable_sigmoid(s.logit / fitted_t) for s in samples]
    ece_after = compute_ece(cal_probs, labels, config.ece_bins)

    return CalibrationFitReport(
        fitted_temperature=fitted_t,
        nll_before=nll_before,
        nll_after=nll_after,
        ece_before=ece_before,
        ece_after=ece_after,
        sample_count=len(samples),
    )


def compute_sample_ood_distance(
    item: CompletionScoreInput,
    config: CalibratorConfig,
) -> tuple[float, bool, str]:
    """Check subject taxonomy membership and frozen z-score distance."""
    if item.subject not in config.known_subjects:
        return 9.99, True, f"unknown_subject:{item.subject}"

    feature_values = {
        "prereq_readiness": float(item.prereq_readiness),
        "course_hours": float(item.course_hours),
        "weekly_commitment_ratio": float(item.weekly_commitment_ratio),
    }
    sq_sum = 0.0
    dims = 0
    for key, val in feature_values.items():
        mean = config.feature_means.get(key, 0.0)
        std = max(1e-6, config.feature_stds.get(key, 1.0))
        z = (val - mean) / std
        sq_sum += z * z
        dims += 1
    rms_z = math.sqrt(sq_sum / max(1, dims))
    if rms_z > config.ood_zscore_threshold:
        return rms_z, True, f"feature_ood_zscore:{rms_z:.3f}"
    return rms_z, False, ""


def score_single_candidate_invariant(
    item: CompletionScoreInput,
    temperature: float,
    config: CalibratorConfig,
) -> CompletionPrediction:
    """Strictly per-sample scoring with zero cross-batch statistics."""
    safe_t = max(0.05, float(temperature))
    fused_logit = fuse_multihead_completion_logits(
        head_logits=item.head_logits,
        prereq_readiness=item.prereq_readiness,
        weekly_commitment_ratio=item.weekly_commitment_ratio,
    )
    raw_prob = stable_sigmoid(fused_logit)
    scaled_logit = fused_logit / safe_t
    cal_prob = stable_sigmoid(scaled_logit)
    ood_dist, is_ood, reason = compute_sample_ood_distance(item, config)

    if is_ood:
        final_prob = min(cal_prob, config.ood_fallback_probability)
        abstained = True
    else:
        final_prob = cal_prob
        abstained = False

    return CompletionPrediction(
        cohort_id=item.cohort_id,
        subject=item.subject,
        fused_logit=fused_logit,
        scaled_logit=scaled_logit,
        raw_probability=raw_prob,
        calibrated_probability=final_prob,
        temperature_used=safe_t,
        ood_distance=ood_dist,
        is_ood=is_ood,
        abstained=abstained,
        abstention_reason=reason,
        is_padding=item.is_padding,
    )


def score_batch_invariant(
    items: Iterable[CompletionScoreInput],
    temperature: float,
    config: CalibratorConfig,
) -> list[CompletionPrediction]:
    """Score a batch while guaranteeing exact sample-wise batch invariance."""
    return [score_single_candidate_invariant(item, temperature, config) for item in items]
