"""Public contracts for the class waitlist queue and verifiable seat promotion.

The domain adjudicates one question raised by pre-class drops: when a drop
releases a seat, should that release take effect immediately for the existing
FIFO waitlist (``IMMEDIATE_PROMOTE``), or be retained in a pending-confirmation
hold before distribution (``HOLD_CONFIRM``)?  Every adjudication emits a
hash-chained promotion receipt that can be independently verified.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Policy modes and their accepted aliases (request payloads may use any).
# ---------------------------------------------------------------------------

POLICY_IMMEDIATE_PROMOTE = "IMMEDIATE_PROMOTE"
POLICY_HOLD_CONFIRM = "HOLD_CONFIRM"

POLICY_ALIASES: dict[str, str] = {
    "IMMEDIATE": POLICY_IMMEDIATE_PROMOTE,
    "IMMEDIATE_PROMOTE": POLICY_IMMEDIATE_PROMOTE,
    "RELEASE_FIRST": POLICY_IMMEDIATE_PROMOTE,
    "RELEASE_IMMEDIATELY": POLICY_IMMEDIATE_PROMOTE,
    "PROMOTE_ON_RELEASE": POLICY_IMMEDIATE_PROMOTE,
    "WAITLIST_FIRST": POLICY_IMMEDIATE_PROMOTE,
    "DIRECT": POLICY_IMMEDIATE_PROMOTE,
    "HOLD": POLICY_HOLD_CONFIRM,
    "HOLD_CONFIRM": POLICY_HOLD_CONFIRM,
    "PENDING_CONFIRM": POLICY_HOLD_CONFIRM,
    "CONFIRM_BEFORE_DISTRIBUTE": POLICY_HOLD_CONFIRM,
    "DEFERRED": POLICY_HOLD_CONFIRM,
}

# ---------------------------------------------------------------------------
# Queue / enrollment / hold / receipt state machines.
# ---------------------------------------------------------------------------

ENTRY_WAITING = "WAITING"
ENTRY_PROMOTED = "PROMOTED"
ENTRY_CANCELLED = "CANCELLED"
ENTRY_EXPIRED = "EXPIRED"

ENROLL_ENROLLED = "ENROLLED"
ENROLL_PROMOTED = "PROMOTED"
ENROLL_REINSTATED = "REINSTATED"
ENROLL_DROPPED = "DROPPED"
ACTIVE_ENROLLMENT_STATUSES = frozenset(
    {ENROLL_ENROLLED, ENROLL_PROMOTED, ENROLL_REINSTATED}
)

HOLD_HELD = "HELD"
HOLD_CONFIRMED = "CONFIRMED_PROMOTED"
HOLD_CANCELLED_RESTORED = "CANCELLED_RESTORED"
HOLD_CANCELLED_SEAT_CONSUMED = "CANCELLED_SEAT_CONSUMED"
HOLD_SEAT_CONSUMED = HOLD_CANCELLED_SEAT_CONSUMED
HOLD_BLOCKED_CLOSED = "BLOCKED_CLOSED"
HOLD_NO_SEAT = "UNFULFILLABLE_NO_SEAT"
HOLD_EXPIRED_PROMOTED = "EXPIRED_PROMOTED"
HOLD_EXPIRED_RELEASED = "EXPIRED_RELEASED"

RECEIPT_ISSUED = "ISSUED"

# Adjudication rulings returned to callers.
RULING_PROMOTED_NEXT = "PROMOTED_NEXT"
RULING_HELD_PENDING = "HELD_PENDING_CONFIRM"
RULING_NO_WAITLIST = "NO_WAITLIST"
RULING_BLOCKED_CLOSED = "BLOCKED_CLOSED"
RULING_RESTORED_FROM_HOLD = "RESTORED_FROM_HOLD"
RULING_RESTORED_VIA_FREE_SEAT = "RESTORED_VIA_FREE_SEAT"
RULING_FINAL_REQUEUED_TAIL = "PROMOTION_FINAL_REQUEUED_TAIL"
RULING_FINAL_DENIED = "PROMOTION_FINAL_DENIED"
RULING_SEAT_CONSUMED_REQUEUED = "SEAT_CONSUMED_REQUEUED_TAIL"
RULING_PROMOTED_AFTER_CONFIRM = "PROMOTED_AFTER_CONFIRM"
RULING_HOLD_NO_SEAT = "HOLD_UNFULFILLABLE_NO_SEAT"
RULING_NO_PROMOTION = "NO_PROMOTION"
RULING_DUPLICATE_QUEUE_ENTRY = "DUPLICATE_ACTIVE_ENTRY"

SOURCE_DROP_RELEASE = "DROP_RELEASE"
SOURCE_SEAT_ENTRY = "SEAT_ENTRY"
SOURCE_SEAT_ADJUST = "SEAT_ADJUSTMENT"
SOURCE_HOLD_CONFIRM = "HOLD_CONFIRM"
SOURCE_HOLD_EXPIRY = "HOLD_EXPIRY"
SOURCE_MANUAL_PROMOTE = "MANUAL_PROMOTE"
SOURCE_CYCLE = "PROMOTION_CYCLE"


def normalize_policy(value: str | None, default: str) -> str:
    """Normalize a caller-supplied policy mode, accepting Chinese-free aliases."""
    if value is None or str(value).strip() == "":
        return default
    key = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    if key in POLICY_ALIASES:
        return POLICY_ALIASES[key]
    # Also accept the exact canonical constants already upper-cased.
    if key in (POLICY_IMMEDIATE_PROMOTE, POLICY_HOLD_CONFIRM):
        return key
    raise ValueError(
        f"Unknown waitlist release policy: {value!r}; "
        f"expected {POLICY_IMMEDIATE_PROMOTE} or {POLICY_HOLD_CONFIRM}"
    )


@dataclass(frozen=True)
class WaitlistPolicyConfig:
    """Policy knobs for waitlist adjudication (loaded from policy JSON)."""

    default_release_policy: str = POLICY_IMMEDIATE_PROMOTE
    hold_confirmation_seconds: int = 900
    promote_on_seat_entry: bool = True
    max_promotions_per_cycle: int = 100
    closed_statuses: tuple[str, ...] = (
        "CANCELLED",
        "STOPPED",
        "SUSPENDED",
        "CLOSED",
        "TERMINATED",
    )
    # What happens to a HELD release when its confirmation deadline passes.
    hold_expiry_action: str = "PROMOTE_NEXT"  # or RELEASE_TO_POOL

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> "WaitlistPolicyConfig":
        sec = (policy or {}).get("waitlist_promotion") or {}
        default = normalize_policy(
            sec.get("default_release_policy"), POLICY_IMMEDIATE_PROMOTE
        )
        expiry = str(sec.get("hold_expiry_action", "PROMOTE_NEXT")).upper()
        if expiry not in ("PROMOTE_NEXT", "RELEASE_TO_POOL"):
            raise ValueError(f"Invalid hold_expiry_action: {expiry}")
        closed = tuple(str(s).upper() for s in sec.get("closed_statuses") or cls().closed_statuses)
        return cls(
            default_release_policy=default,
            hold_confirmation_seconds=int(sec.get("hold_confirmation_seconds", 900)),
            promote_on_seat_entry=bool(sec.get("promote_on_seat_entry", True)),
            max_promotions_per_cycle=int(sec.get("max_promotions_per_cycle", 100)),
            closed_statuses=closed,
            hold_expiry_action=expiry,
        )


@dataclass(frozen=True)
class PromotionReceipt:
    """Immutable, hash-chained record of one verified waitlist promotion."""

    receipt_id: str
    receipt_no: int
    cohort_id: str
    entry_id: str
    learner_id: str
    queue_seq: int
    source_release_id: str | None
    source_kind: str
    policy_mode: str
    status: str
    remaining_before: int
    remaining_after: int
    cohort_version_before: int
    cohort_version_after: int
    prev_receipt_id: str | None
    prev_receipt_hash: str | None
    receipt_hash: str
    issued_ts: int
    idempotency_key: str | None = None

    def hash_material(self) -> dict[str, Any]:
        """Canonical fields covered by ``receipt_hash`` (hash itself excluded)."""
        return {
            "receipt_id": self.receipt_id,
            "receipt_no": self.receipt_no,
            "cohort_id": self.cohort_id,
            "entry_id": self.entry_id,
            "learner_id": self.learner_id,
            "queue_seq": self.queue_seq,
            "source_release_id": self.source_release_id,
            "source_kind": self.source_kind,
            "policy_mode": self.policy_mode,
            "status": self.status,
            "remaining_before": self.remaining_before,
            "remaining_after": self.remaining_after,
            "cohort_version_before": self.cohort_version_before,
            "cohort_version_after": self.cohort_version_after,
            "prev_receipt_id": self.prev_receipt_id,
            "prev_receipt_hash": self.prev_receipt_hash,
            "issued_ts": self.issued_ts,
            "idempotency_key": self.idempotency_key,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.hash_material()
        data["receipt_hash"] = self.receipt_hash
        return data


@dataclass(frozen=True)
class VerificationCheck:
    check_name: str
    passed: bool
    expected: str
    actual: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class VerificationReport:
    receipt_id: str
    valid: bool
    receipt_hash_valid: bool
    chain_valid: bool
    state_consistent: bool
    checks: tuple[VerificationCheck, ...] = field(default_factory=tuple)
    receipt: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "valid": self.valid,
            "receipt_hash_valid": self.receipt_hash_valid,
            "chain_valid": self.chain_valid,
            "state_consistent": self.state_consistent,
            "checks": [c.to_dict() for c in self.checks],
            "receipt": self.receipt,
        }
