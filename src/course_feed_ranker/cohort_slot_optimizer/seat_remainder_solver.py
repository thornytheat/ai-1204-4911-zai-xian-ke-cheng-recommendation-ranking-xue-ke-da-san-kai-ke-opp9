"""Exact Decimal Hamilton largest-remainder slot allocation and utility solver."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Mapping, Sequence

from course_feed_ranker.cohort_slot_optimizer.contracts import (
    AllocatedCohortCandidate,
    SlotOptimizerConfig,
)


def allocate_hamilton_largest_remainder(
    total_slots: int,
    target_shares: Mapping[str, Decimal],
    capacities: Mapping[str, int] | None = None,
) -> dict[str, int]:
    """Allocate integer slots with exact Decimal conservation using Hamilton's method.

    Guarantees:
    - sum(result.values()) == min(total_slots, sum(capacities)) when capacities are provided
    - Exact conservation without float rounding loss or phantom slots
    - Deterministic tie-breaking by descending fractional remainder, then ascending bucket key.
    """
    n_slots = max(0, int(total_slots))
    keys = sorted(target_shares.keys())
    if not keys or n_slots == 0:
        return {k: 0 for k in keys}

    normalized_caps: dict[str, int] = {}
    for k in keys:
        if capacities is None:
            normalized_caps[k] = n_slots
        else:
            normalized_caps[k] = max(0, int(capacities.get(k, 0)))

    total_cap = sum(normalized_caps.values())
    effective_target = min(n_slots, total_cap)
    if effective_target == 0:
        return {k: 0 for k in keys}

    allocation = {k: 0 for k in keys}
    remaining = effective_target

    # Iteratively apply Hamilton largest remainder over uncapped active buckets
    while remaining > 0:
        active = [k for k in keys if allocation[k] < normalized_caps[k]]
        if not active:
            break
        weight_sum = sum((max(Decimal("0"), Decimal(str(target_shares[k]))) for k in active), Decimal("0"))
        if weight_sum <= Decimal("0"):
            active_weights = {k: Decimal("1") for k in active}
            weight_sum = Decimal(len(active))
        else:
            active_weights = {k: max(Decimal("0"), Decimal(str(target_shares[k]))) for k in active}

        exact_quotas: dict[str, Decimal] = {}
        floors: dict[str, int] = {}
        remainders: dict[str, Decimal] = {}
        for k in active:
            exact_q = (Decimal(remaining) * active_weights[k]) / weight_sum
            floor_q = int(exact_q.to_integral_value(rounding=ROUND_DOWN))
            room = normalized_caps[k] - allocation[k]
            granted = min(floor_q, room)
            exact_quotas[k] = exact_q
            floors[k] = granted
            remainders[k] = exact_q - Decimal(floor_q)

        allocated_this_pass = sum(floors.values())
        for k in active:
            allocation[k] += floors[k]
        remaining -= allocated_this_pass

        if remaining <= 0:
            break

        # Distribute leftover slots strictly by largest remainder with deterministic key tie-break
        ranked_active = sorted(
            (k for k in active if allocation[k] < normalized_caps[k]),
            key=lambda key: (-remainders[key], -active_weights[key], key),
        )
        if not ranked_active:
            break
        progressed = False
        for k in ranked_active:
            if remaining <= 0:
                break
            if allocation[k] < normalized_caps[k]:
                allocation[k] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break

    return allocation


def compute_candidate_utility(
    calibrated_completion: float,
    skill_match_score: float,
    urgency_score: float,
    countdown_boost: float,
    fatigue_penalty: float,
    is_ood_abstained: bool,
    config: SlotOptimizerConfig,
) -> float:
    """Compute scalar ranking utility combining completion, skill fit, countdown urgency, and fatigue."""
    base = (
        config.weight_completion * float(calibrated_completion)
        + config.weight_skill_match * float(skill_match_score)
        + config.weight_urgency * float(urgency_score)
        + 0.30 * float(countdown_boost)
        - config.weight_fatigue_penalty * float(fatigue_penalty)
    )
    if is_ood_abstained:
        base *= 0.25
    return max(0.0, round(base, 8))


def solve_bucketed_cohort_selection(
    candidates: Sequence[AllocatedCohortCandidate],
    requested_slots: int,
    config: SlotOptimizerConfig,
) -> tuple[list[AllocatedCohortCandidate], dict[str, int], dict[str, int]]:
    """Select optimal cohorts honoring exact Hamilton newcomer/established slot quotas."""
    newcomers = sorted(
        [c for c in candidates if c.is_newcomer and c.remaining_seats > 0],
        key=lambda item: (-item.utility_score, -item.urgency_score, item.cohort_id),
    )
    established = sorted(
        [c for c in candidates if (not c.is_newcomer) and c.remaining_seats > 0],
        key=lambda item: (-item.utility_score, -item.urgency_score, item.cohort_id),
    )

    capacities = {
        "newcomer": len(newcomers),
        "established": len(established),
    }
    shares = {
        "newcomer": config.newcomer_share,
        "established": config.established_share,
    }
    bucket_quotas = allocate_hamilton_largest_remainder(
        total_slots=requested_slots,
        target_shares=shares,
        capacities=capacities,
    )

    chosen_newcomers = newcomers[: bucket_quotas["newcomer"]]
    chosen_established = established[: bucket_quotas["established"]]
    combined = sorted(
        chosen_newcomers + chosen_established,
        key=lambda item: (-item.utility_score, -item.urgency_score, item.cohort_id),
    )
    bucket_filled = {
        "newcomer": len(chosen_newcomers),
        "established": len(chosen_established),
    }
    return combined, bucket_quotas, bucket_filled
