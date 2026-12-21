"""Attendance policies: which version applies to a day, and what it does.

Selection: group key, then shift, then global; within a scope, the version with the latest
``effective_from`` not after the day. Without any policy, results are those of 0.1.0.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from .. import owners
from ..conf import import_object, parse_time_value, settings
from ..constants import PolicyScope, RoundingMode
from ..exceptions import InvalidInput
from ..registry import attendance_statuses
from .base import StatusContext

ZERO, ONE = Decimal("0"), Decimal("1")
#: statuses that earn no credit unless registered with ``credit=...``
NO_CREDIT = frozenset({"", "absent", "incomplete", "off", "on_leave"})
CREDIT_RULE_KEYS = {"credit", "in_before", "min_worked_minutes"}


def to_credit(value: Any) -> Decimal:
    """A credit with two decimal places."""
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate_credit_rules(rules: Any) -> list[dict[str, Any]]:
    """Return normalised rules or raise ``ValueError``."""
    if not isinstance(rules, list):
        raise ValueError("credit_rules must be a list")
    result = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or "credit" not in rule or set(rule) - CREDIT_RULE_KEYS:
            raise ValueError(f"rule {index + 1}: expected credit and optionally in_before and "
                             "min_worked_minutes")
        try:
            credit = to_credit(rule["credit"])
        except InvalidOperation:
            raise ValueError(f"rule {index + 1}: credit must be a number") from None
        if not ZERO <= credit <= ONE:
            raise ValueError(f"rule {index + 1}: credit must be between 0 and 1")
        clean: dict[str, Any] = {"credit": str(credit)}
        if rule.get("in_before") is not None:
            try:
                clean["in_before"] = parse_time_value(rule["in_before"]).strftime("%H:%M:%S")
            except ValueError:
                raise ValueError(f"rule {index + 1}: in_before must be HH:MM") from None
        if rule.get("min_worked_minutes") is not None:
            minutes = rule["min_worked_minutes"]
            if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
                raise ValueError(f"rule {index + 1}: min_worked_minutes must be a whole number")
            clean["min_worked_minutes"] = minutes
        result.append(clean)
    return result


def custom_rule(name: str) -> Any:
    """The callable registered under ``name`` in ``POLICY_CUSTOM_RULES``. Policies store only
    the name, so whoever edits policies cannot make the server import arbitrary code."""
    path = (settings.POLICY_CUSTOM_RULES or {}).get(name)
    if path is None:
        raise InvalidInput(f"{name!r} is not listed in POLICY_CUSTOM_RULES",
                           code="unknown_custom_rule")
    return import_object(path, setting="POLICY_CUSTOM_RULES")


# --------------------------------------------------------------------------- selection


class PolicyBook:
    """Policies of each owner, read once and kept for one batch of work."""

    def __init__(self) -> None:
        self._policies: dict[str | None, list[Any]] = {}

    def _for_owner(self, owner_key: str | None) -> list[Any]:
        if owner_key not in self._policies:
            from ..models import AttendancePolicy

            policies = AttendancePolicy.objects.order_by("-effective_from", "-version")
            self._policies[owner_key] = list(owners.scope(policies, owner_key))
        return self._policies[owner_key]

    def select(self, enrollee: Any, day: date, shift: Any) -> Any:
        policies = [p for p in self._for_owner(enrollee.owner_key if owners.enabled() else None)
                    if p.effective_from <= day]
        if not policies:
            return None
        group_key = None
        if settings.POLICY_GROUP_RESOLVER and any(p.scope == PolicyScope.GROUP for p in policies):
            group_key = settings.import_("POLICY_GROUP_RESOLVER")(enrollee, day)
        shift_keys = {shift.name, str((shift.metadata or {}).get("schedule_id") or "")} - {""} \
            if shift is not None else set()
        for scope, targets in ((PolicyScope.GROUP, {str(group_key)} if group_key else set()),
                               (PolicyScope.SHIFT, shift_keys), (PolicyScope.GLOBAL, {""})):
            for policy in policies:
                if policy.scope == scope and policy.target in targets:
                    return policy
        return None


# --------------------------------------------------------------------------- application


def round_time(value: datetime, minutes: int, mode: str, zone: ZoneInfo) -> datetime:
    """Round a clock time to a multiple of ``minutes`` since local midnight."""
    if not minutes:
        return value
    local = value.astimezone(zone)
    seconds = local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6
    step = minutes * 60
    below = int(seconds // step) * step
    if mode == RoundingMode.DOWN:
        target = below
    elif mode == RoundingMode.UP:
        target = below if seconds == below else below + step
    else:
        target = below + step if seconds - below >= step / 2 else below
    return value + timedelta(seconds=target - seconds)


def apply_to_shift(policy: Any, shift: Any) -> Any:
    """The expected shift with the policy's grace and unpaid break."""
    if policy is None or shift is None:
        return shift
    changes: dict[str, timedelta] = {}
    for attr, minutes in (("grace_in", policy.grace_in_minutes),
                          ("grace_out", policy.grace_out_minutes),
                          ("break_duration", policy.unpaid_break_minutes)):
        if minutes is not None:
            changes[attr] = timedelta(minutes=minutes)
    return replace(shift, **changes) if changes else shift


def worked_time(policy: Any, shift: Any, first_in: datetime | None,
                last_out: datetime | None) -> timedelta | None:
    if first_in is None or last_out is None:
        return None
    worked = max(last_out - first_in, timedelta(0))
    pause = shift.break_duration if shift is not None else timedelta(0)
    if policy is not None:
        if shift is None and policy.unpaid_break_minutes:
            pause = timedelta(minutes=policy.unpaid_break_minutes)
        if worked < timedelta(minutes=policy.break_after_minutes):
            pause = timedelta(0)
    return max(worked - pause, timedelta(0)) if pause else worked


def status_credit(status: str, *, worked: bool) -> Decimal:
    """Credit of a status when no rule says otherwise."""
    entry = attendance_statuses.get(status)
    if entry is not None and entry.meta.get("credit") is not None:
        return to_credit(entry.meta["credit"])
    return ONE if worked and status not in NO_CREDIT else ZERO


def _rule_matches(rule: dict[str, Any], ctx: StatusContext) -> bool:
    if rule.get("in_before") is not None:
        limit = datetime.combine(ctx.work_date, parse_time_value(rule["in_before"]),
                                 tzinfo=ctx.zone)
        if ctx.first_in is None or ctx.first_in >= limit:
            return False
    needed = rule.get("min_worked_minutes")
    return needed is None or (ctx.worked is not None
                              and ctx.worked >= timedelta(minutes=int(needed)))


def punch_credit(ctx: StatusContext) -> Decimal:
    """Credit earned by being at work (absence credit is added separately)."""
    policy = ctx.policy
    works_today = ctx.day_info.is_working or ctx.day_info.day_type == "leave"
    if policy is not None and not works_today and not policy.credit_non_working_days:
        return ZERO
    if policy is not None and policy.credit_rules:
        if not ctx.has_punches:
            return ZERO
        for rule in policy.credit_rules:
            if _rule_matches(rule, ctx):
                return to_credit(rule["credit"])
        return ZERO
    return status_credit(ctx.statuses[0] if ctx.statuses else "", worked=ctx.has_punches)


def compute_credit(ctx: StatusContext) -> None:
    """Set ``ctx.credit`` and ``ctx.absence_credit``."""
    earned = punch_credit(ctx)
    if ctx.policy is not None and ctx.policy.custom_rule:
        earned = to_credit(custom_rule(ctx.policy.custom_rule)(ctx, ctx.policy, earned))
    if ctx.absence is not None:
        # an absence only fills what the person did not earn by working
        ctx.absence_credit = to_credit(max(min(ctx.absence.effective_credit, ONE - earned), ZERO))
        earned += ctx.absence_credit
    ctx.credit = to_credit(earned)


def overtime(ctx: StatusContext) -> tuple[int, int, int]:
    """Overtime minutes as ``(normal, rest day, public holiday)``. Zero without a policy."""
    policy = ctx.policy
    if policy is None or ctx.worked is None:
        return 0, 0, 0
    worked = minutes_of(ctx.worked)
    day_type = ctx.day_info.day_type
    off = not ctx.day_info.is_working and day_type != "leave"
    if off:
        extra = worked
    else:
        planned = minutes_of(ctx.shift.planned_duration) if ctx.shift is not None \
            else policy.standard_minutes
        extra = max(worked - planned, 0) if planned is not None else 0
    if extra < policy.overtime_after_minutes:
        extra = 0
    if day_type == "public_holiday":
        return 0, 0, extra
    return (0, extra, 0) if off else (extra, 0, 0)


def minutes_of(value: timedelta | None) -> int:
    return int(value.total_seconds() // 60) if value is not None else 0
