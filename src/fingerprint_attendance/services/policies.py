"""Attendance policies. A version is never edited: create the next one instead."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, ProtectedError

from .. import owners
from ..constants import PolicyScope
from ..exceptions import InvalidInput, NotAllowed
from ..processing.policy import custom_rule, validate_credit_rules
from ..utils.timeutils import now
from .attendance import calendar_changed
from .audit import log_action

RECOMPUTE_DAYS = 400
_MINUTES = ("grace_in_minutes", "grace_out_minutes", "round_in_minutes", "round_out_minutes",
            "unpaid_break_minutes", "paid_break_minutes", "break_after_minutes",
            "standard_minutes", "overtime_after_minutes")


def create_policy(name: str, *, effective_from: date, scope: str = PolicyScope.GLOBAL,
                  target: str = "", owner_key: str | None = None, by: Any = None,
                  recompute: bool = True, **rules: Any) -> Any:
    """Create the next version of the policy for ``(scope, target)``.

    Days from ``effective_from`` until today are recomputed (at most 400 days back), except in
    locked periods. ``rules`` are the other :class:`AttendancePolicy` fields.
    """
    from ..models import AttendancePolicy
    from .adjustments import _user

    owner_key = owners.required_owner(owner_key)
    target = str(target or "").strip()
    if scope == PolicyScope.GLOBAL and target:
        raise InvalidInput("a global policy has no target", details={"target": "must be empty"})
    if scope != PolicyScope.GLOBAL and not target:
        raise InvalidInput("a target is required for this scope", details={"target": "required"})
    fields = {f.name for f in AttendancePolicy._meta.concrete_fields}
    unknown = set(rules) - (fields - {"id", "uuid", "version", "created_by", "created_at",
                                      "updated_at"})
    if unknown:
        raise InvalidInput(f"unknown policy fields {sorted(unknown)}")
    for field in _MINUTES:
        value = rules.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or not 0 <= value <= 1440):
            raise InvalidInput(f"{field} must be 0 to 1440", details={field: "0 to 1440"})
    try:
        rules["credit_rules"] = validate_credit_rules(rules.get("credit_rules", []))
    except ValueError as exc:
        raise InvalidInput(str(exc), details={"credit_rules": str(exc)}) from exc
    if rules.get("custom_rule"):
        custom_rule(rules["custom_rule"])
    with transaction.atomic():
        same = AttendancePolicy.objects.filter(owner_key=owner_key, scope=scope, target=target)
        version = int(same.aggregate(m=Max("version"))["m"] or 0) + 1
        policy = AttendancePolicy(name=name, effective_from=effective_from, scope=scope,
                                  target=target, owner_key=owner_key, version=version,
                                  created_by=_user(by), **rules)
        try:
            policy.full_clean()
        except ValidationError as exc:
            raise InvalidInput("invalid policy", details=exc.message_dict) from exc
        policy.save()
        log_action("policy.create", actor=by, obj=policy,
                   metadata={"effective_from": effective_from.isoformat()})
    today = now().date() + timedelta(days=1)  # some timezones are already in tomorrow
    if recompute and effective_from <= today:
        calendar_changed(max(effective_from, today - timedelta(days=RECOMPUTE_DAYS)), today,
                         reason=f"policy {policy.label}", owner_key=owner_key)
    return policy


def delete_policy(policy: Any, *, by: Any = None) -> None:
    """Delete a version no attendance day was computed with."""
    label = policy.label
    try:
        with transaction.atomic():
            log_action("policy.delete", actor=by, obj=policy)
            policy.delete()
    except ProtectedError:
        raise NotAllowed(f"{label} was used to compute attendance; create a new version instead",
                         code="policy_in_use") from None
