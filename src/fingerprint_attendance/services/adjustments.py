"""Attendance adjustments: request, approve, reject, cancel.

An adjustment never touches punches. Only approved ones count, and they are applied on top of
the punches whenever a day is processed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import transaction
from django.utils.dateparse import parse_date

from .. import payloads
from ..approvals import get_approval_backend
from ..conf import parse_time_value
from ..constants import AdjustmentSource, AdjustmentStatus
from ..events import after_commit, emit
from ..exceptions import InvalidInput, NotAllowed, PermissionRequired
from ..locks import LockBook, require_unlocked
from ..registry import adjustment_types, attendance_statuses
from ..utils.timeutils import daterange, now
from .audit import log_action

MAX_DAYS = 366
ACTIVE_STATUSES = (AdjustmentStatus.PENDING, AdjustmentStatus.APPROVED)
_UNSAFE_URL = re.compile(r"^\s*(javascript|data|vbscript)\s*:", re.IGNORECASE)
_TEXT_LIMITS = {"reference": 100, "evidence_ref": 500, "reason": 5000}


@dataclass(frozen=True)
class FieldError:
    field: str
    code: str
    message: str


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return parse_date(str(value).strip())
    except ValueError:
        return None


def validate_values(values: dict[str, Any]) -> tuple[dict[str, Any], list[FieldError]]:
    """Check the fields of one adjustment. Returns clean values and every problem found."""
    errors: list[FieldError] = []
    clean: dict[str, Any] = {}

    def bad(field: str, code: str, message: str) -> None:
        errors.append(FieldError(field, code, message))

    def given(field: str) -> bool:
        return values.get(field) not in (None, "")

    start = _as_date(values.get("start_date")) if given("start_date") else None
    if not given("start_date"):
        bad("start_date", "required", "a date is required")
    elif start is None:
        bad("start_date", "bad_date", "not a valid date (use YYYY-MM-DD)")
    end = _as_date(values["end_date"]) if given("end_date") else start
    if given("end_date") and end is None:
        bad("end_date", "bad_date", "not a valid date (use YYYY-MM-DD)")
    if start and end:
        if end < start:
            bad("end_date", "bad_date", "the end date is before the start date")
        elif (end - start).days >= MAX_DAYS:
            bad("end_date", "range_too_long", f"at most {MAX_DAYS} days per adjustment")
    clean["start_date"], clean["end_date"] = start, end

    kind = str(values.get("adjustment_type") or "").strip()
    entry = adjustment_types.get(kind)
    if entry is None:
        bad("adjustment_type", "invalid_type",
            f"unknown type {kind!r}; use one of {', '.join(adjustment_types.keys())}")
    clean["adjustment_type"] = kind

    status = str(values.get("proposed_status") or "").strip()
    if status and status not in attendance_statuses:
        bad("proposed_status", "invalid_status", f"unknown attendance status {status!r}")
    clean["proposed_status"] = status

    clean["credit"] = None
    if given("credit"):
        try:
            credit = Decimal(str(values["credit"]).strip())
            if not credit.is_finite() or not 0 <= credit <= 1 \
                    or credit != credit.quantize(Decimal("0.01")):
                raise InvalidOperation
            clean["credit"] = credit.quantize(Decimal("0.01"))
        except InvalidOperation:
            bad("credit", "invalid_credit", "a number from 0 to 1 with at most two decimals")

    for field in ("clock_in", "clock_out"):
        clean[field] = None
        if given(field):
            value = values[field]
            try:
                clean[field] = value if isinstance(value, time) else parse_time_value(value)
            except ValueError:
                bad(field, "bad_time", "not a valid time (use HH:MM)")
    if clean["clock_in"] is not None and clean["clock_in"] == clean["clock_out"]:
        bad("clock_out", "bad_time", "clock-in and clock-out are the same")

    clean["is_paid"] = values.get("is_paid")
    if clean["is_paid"] not in (None, True, False):
        bad("is_paid", "invalid_boolean", "use yes or no")

    for field, limit in _TEXT_LIMITS.items():
        clean[field] = str(values.get(field) or "").strip()
        if len(clean[field]) > limit:
            bad(field, "too_long", f"at most {limit} characters")
    if _UNSAFE_URL.match(clean["evidence_ref"]):
        bad("evidence_ref", "invalid_url", "only http(s) links or plain references")

    if entry is not None and not entry.meta.get("status") and not any(
            given(f) for f in ("proposed_status", "credit", "clock_in", "clock_out")
    ) and clean["is_paid"] is None:
        bad("adjustment_type", "no_effect",
            f"{kind} needs a status, a credit, a clock-in/out time or a paid flag")
    return clean, errors


def find_overlap(enrollee: Any, start: date, end: date, *, exclude: Any = None) -> Any:
    from ..models import AttendanceAdjustment

    rows = AttendanceAdjustment.objects.filter(
        enrollee=enrollee, status__in=ACTIVE_STATUSES, start_date__lte=end, end_date__gte=start)
    if exclude is not None:
        rows = rows.exclude(pk=exclude.pk)
    return rows.order_by("id").first()


def create_adjustment(enrollee: Any, *, start_date: date | str,
                      end_date: date | str | None = None,
                      adjustment_type: str, proposed_status: str = "", credit: Any = None,
                      clock_in: time | str | None = None, clock_out: time | str | None = None,
                      is_paid: bool | None = None, reason: str = "", reference: str = "",
                      evidence_ref: str = "", source: str = AdjustmentSource.MANUAL,
                      by: Any = None, import_batch: Any = None,
                      metadata: dict[str, Any] | None = None,
                      _locks: LockBook | None = None) -> Any:
    """Request an adjustment. It is always created ``pending`` and has no effect yet."""
    from ..models import AttendanceAdjustment, Enrollee

    if source not in AdjustmentSource.values:
        raise InvalidInput(f"unknown source {source!r}")
    clean, errors = validate_values({
        "start_date": start_date, "end_date": end_date, "adjustment_type": adjustment_type,
        "proposed_status": proposed_status, "credit": credit, "clock_in": clock_in,
        "clock_out": clock_out, "is_paid": is_paid, "reason": reason, "reference": reference,
        "evidence_ref": evidence_ref})
    if errors:
        raise InvalidInput(errors[0].message, code=errors[0].code,
                           details={e.field: e.message for e in errors})
    with transaction.atomic():
        # serialise requests for one person so that two cannot overlap
        Enrollee.objects.select_for_update().filter(pk=enrollee.pk).first()
        require_unlocked(enrollee.owner_key, clean["start_date"], clean["end_date"], book=_locks)
        other = find_overlap(enrollee, clean["start_date"], clean["end_date"])
        if other is not None:
            raise InvalidInput(
                f"overlaps the {other.status} adjustment of {other.start_date} to "
                f"{other.end_date}", code="overlap", details={"adjustment": str(other.uuid)})
        adjustment = AttendanceAdjustment.objects.create(
            enrollee=enrollee, owner_key=enrollee.owner_key, source=source,
            requested_by=_user(by), import_batch=import_batch, metadata=metadata or {}, **clean)
        log_action("adjustment.create", actor=by, obj=adjustment,
                   metadata={"type": adjustment.adjustment_type, "source": source})
    emit("adjustment_created", payloads.adjustment_payload(adjustment), adjustment=adjustment)
    after_commit(lambda: get_approval_backend().submitted(adjustment))
    return adjustment


def _user(by: Any) -> Any:
    from django.contrib.auth import get_user_model

    return by if isinstance(by, get_user_model()) and by.pk else None


def _decide(adjustment: Any, new_status: str, action: str, *, by: Any, note: str, force: bool,
            allowed: Iterable[str]) -> Any:
    from ..models import AttendanceAdjustment

    with transaction.atomic():
        current = (AttendanceAdjustment.objects.select_for_update()
                   .select_related("enrollee").get(pk=adjustment.pk))
        if not force and not getattr(get_approval_backend(), f"can_{action}")(current, by):
            raise PermissionRequired(f"you may not {action} this adjustment")
        old = current.status
        if old not in allowed:
            raise NotAllowed(f"the adjustment is already {old}", code="invalid_transition",
                             details={"status": old})
        if AdjustmentStatus.APPROVED in (old, new_status):  # computed days will change
            require_unlocked(current.owner_key, current.start_date, current.end_date)
        current.status = new_status
        current.decided_by = _user(by)
        current.decided_at = now()
        current.decision_note = note
        current.save(update_fields=["status", "decided_by", "decided_at", "decision_note",
                                    "updated_at"])
        log_action(f"adjustment.{action}", actor=by, obj=current,
                   metadata={"from": old, "note": note})
        _recompute(current, create_empty=new_status == AdjustmentStatus.APPROVED)
    for field in ("status", "decided_by", "decided_at", "decision_note", "updated_at"):
        setattr(adjustment, field, getattr(current, field))
    body = {**payloads.adjustment_payload(current), "old_status": old, "new_status": new_status}
    emit("adjustment_status_changed", body, adjustment=current, old_status=old,
         new_status=new_status)
    if new_status == AdjustmentStatus.APPROVED:
        emit("adjustment_approved", body, adjustment=current)
    elif new_status == AdjustmentStatus.REJECTED:
        emit("adjustment_rejected", body, adjustment=current)
    return adjustment


def _recompute(adjustment: Any, *, create_empty: bool) -> None:
    """Recompute the affected days up to today (later days are computed when they come)."""
    from ..ingestion.pipeline import schedule_processing
    from ..processing.base import get_processor

    processor = get_processor()
    if processor is None:
        return
    today = now().astimezone(processor.zone_for(adjustment.enrollee)).date()
    end = min(adjustment.end_date, today)
    if adjustment.start_date <= end:
        schedule_processing([(adjustment.enrollee_id, d)
                             for d in daterange(adjustment.start_date, end)],
                            force=True, create_empty=create_empty)


def approve(adjustment: Any, *, by: Any = None, note: str = "", force: bool = False) -> Any:
    """Approve a pending adjustment and recompute its days. ``APPROVAL_BACKEND`` must allow
    ``by``; trusted code without a user (a finished workflow) passes ``force=True``."""
    return _decide(adjustment, AdjustmentStatus.APPROVED, "approve", by=by, note=note,
                   force=force, allowed=(AdjustmentStatus.PENDING,))


def reject(adjustment: Any, *, by: Any = None, note: str = "", force: bool = False) -> Any:
    return _decide(adjustment, AdjustmentStatus.REJECTED, "reject", by=by, note=note,
                   force=force, allowed=(AdjustmentStatus.PENDING,))


def cancel(adjustment: Any, *, by: Any = None, note: str = "", force: bool = False) -> Any:
    """Withdraw a pending adjustment, or undo an approved one."""
    return _decide(adjustment, AdjustmentStatus.CANCELLED, "cancel", by=by, note=note,
                   force=force, allowed=ACTIVE_STATUSES)
