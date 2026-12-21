"""Adjustments, approval, period locks and the events they send."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.core.management import call_command
from rest_framework.test import APIClient

from fingerprint_attendance import services
from fingerprint_attendance.exceptions import (
    InvalidInput,
    NotAllowed,
    PeriodLocked,
    PermissionRequired,
)
from fingerprint_attendance.models import (
    AttendanceAdjustment,
    AttendanceDay,
    AttendancePeriod,
    Enrollee,
    Punch,
    WebhookDelivery,
    WebhookEndpoint,
)
from fingerprint_attendance.utils.timeutils import now
from tests.conftest import local
from tests.test_processing_calendar import LAGOS, backdate, day, punch
from tests.testapp import owners as test_owners

pytestmark = pytest.mark.django_db
API = "/api/fingerprint/v1/"
MONDAY = date(2026, 1, 5)
DAY_SHIFT = {"start": "09:00", "end": "17:00"}
NIGHT_SHIFT = {"start": "22:00", "end": "06:00"}


def request(enrollee, start=MONDAY, **kwargs):
    kwargs.setdefault("adjustment_type", "official_duty")
    return services.create_adjustment(enrollee, start_date=start, **kwargs)


def approved(enrollee, start=MONDAY, **kwargs):
    return services.approve(request(enrollee, start, **kwargs), force=True)


# --------------------------------------------------------------------------- effect on days


def test_only_approval_changes_the_day(make_enrollee, admin_user):
    e = make_enrollee()
    adjustment = request(e, by=admin_user)
    assert adjustment.status == "pending" and not AttendanceDay.objects.exists()
    services.approve(adjustment, by=admin_user, note="fine")
    result = day(e, MONDAY)
    assert (result.status, result.credit, result.origin) == \
        ("official_duty", Decimal("1.00"), "adjustment")
    assert adjustment.decided_by == admin_user and adjustment.decision_note == "fine"
    services.cancel(adjustment, by=admin_user)
    assert day(e, MONDAY).status == "absent" and day(e, MONDAY).credit == 0


def test_missed_clock_out_keeps_the_punches(make_enrollee, make_device, fpa):
    fpa(DEFAULT_SCHEDULE=DAY_SHIFT)
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 9))
    assert day(e, MONDAY).status == "incomplete"
    before = list(Punch.objects.values())
    adjustment = approved(e, adjustment_type="missed_clock_out", clock_out="17:00")
    result = day(e, MONDAY)
    assert result.status == "present" and result.credit == 1
    assert result.last_out == datetime(2026, 1, 5, 17, tzinfo=LAGOS)
    assert result.worked_minutes == 480 and result.punch_count == 1
    assert result.extra["adjustment_ids"] == [str(adjustment.uuid)]
    assert list(Punch.objects.values()) == before


def test_overnight_shift_with_an_adjustment(make_enrollee, make_device, fpa):
    """The approved clock-out of a night shift is on the following morning."""
    fpa(DEFAULT_SCHEDULE=NIGHT_SHIFT, DAY_BOUNDARY_RESOLVER="shift_aware")
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 22, 0))
    approved(e, adjustment_type="missed_clock_out", clock_out="06:00")
    result = day(e, MONDAY)
    assert result.last_out == datetime(2026, 1, 6, 6, tzinfo=LAGOS)
    assert result.worked_minutes == 480 and result.status == "present"
    # punches of the next night do not change it
    punch(e, d, local(2026, 1, 6, 22), local(2026, 1, 7, 6))
    assert day(e, MONDAY).worked_minutes == 480
    assert day(e, date(2026, 1, 6)).worked_minutes == 480
    # both times approved, nothing punched at all
    approved(e, date(2026, 1, 8), adjustment_type="device_fault", clock_in="22:00",
             clock_out="05:00")
    assert day(e, date(2026, 1, 8)).worked_minutes == 420
    assert "early_leave" in day(e, date(2026, 1, 8)).statuses


def test_range_skips_days_off(make_enrollee):
    e = make_enrollee()
    approved(e, date(2026, 1, 8), end_date=date(2026, 1, 13), adjustment_type="sick",
             reference="MED-1")
    found = dict(AttendanceDay.objects.values_list("work_date", "status"))
    assert found[date(2026, 1, 9)] == "on_leave" and found[date(2026, 1, 10)] == "off"
    assert found[date(2026, 1, 12)] == "on_leave"
    sick = day(e, date(2026, 1, 9))
    assert (sick.absence_type, sick.absence_credit, sick.absence_reference) == \
        ("sick", Decimal("1.00"), "MED-1")
    # asked for exactly that Saturday, it applies
    approved(e, date(2026, 1, 17), adjustment_type="official_duty")
    assert day(e, date(2026, 1, 17)).status == "official_duty"


def test_status_credit_and_paid_flag(make_enrollee, make_device, fpa):
    fpa(DEFAULT_SCHEDULE=DAY_SHIFT)
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 11), local(2026, 1, 5, 17))
    assert day(e, MONDAY).statuses == ["late"] or day(e, MONDAY).status == "late"
    approved(e, adjustment_type="half_day", is_paid=False)
    result = day(e, MONDAY)
    assert result.status == "half_day" and result.credit == Decimal("0.50")
    assert not result.is_paid and "late" not in result.statuses and result.late_minutes == 0
    tuesday = date(2026, 1, 6)
    approved(e, tuesday, adjustment_type="other", credit="0.25")
    assert (day(e, tuesday).status, day(e, tuesday).credit) == ("present", Decimal("0.25"))


def test_future_days_are_computed_when_they_come(make_enrollee):
    e = make_enrollee()
    tomorrow = now().astimezone(LAGOS).date() + timedelta(days=1)
    approved(e, tomorrow)
    assert not AttendanceDay.objects.exists()


def test_takes_effect_without_process_on_ingest(make_enrollee, make_device, fpa):
    fpa(PROCESS_ON_INGEST=False)
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 9), local(2026, 1, 5, 17))
    assert not AttendanceDay.objects.exists()
    approved(e)
    assert day(e, MONDAY).status == "official_duty"
    # punch corrections too (they were silently ignored in 0.1.0)
    services.adjust_punch(Punch.objects.first(), action="void")
    assert day(e, MONDAY).punch_count == 1


def test_punch_moved_to_a_distant_day_is_found(make_enrollee, make_device):
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 9), local(2026, 1, 5, 17))
    target = date(2026, 1, 9)
    services.adjust_punch(Punch.objects.order_by("punched_at").first(), action="set_time",
                          new_punched_at=datetime(2026, 1, 9, 9))
    assert day(e, target).punch_count == 1 and day(e, MONDAY).punch_count == 1


# --------------------------------------------------------------------------- validation


@pytest.mark.parametrize(("values", "code"), [
    ({"adjustment_type": "holiday"}, "invalid_type"),
    ({"end_date": "2026-01-01"}, "bad_date"),
    ({"end_date": "2028-01-01"}, "range_too_long"),
    ({"start_date": "2026-02-30"}, "bad_date"),
    ({"start_date": None}, "required"),
    ({"credit": "1.5"}, "invalid_credit"),
    ({"credit": "0.333"}, "invalid_credit"),
    ({"credit": "NaN"}, "invalid_credit"),
    ({"proposed_status": "sleeping"}, "invalid_status"),
    ({"clock_in": "25:00"}, "bad_time"),
    ({"clock_in": "09:00", "clock_out": "09:00"}, "bad_time"),
    ({"reference": "x" * 101}, "too_long"),
    ({"evidence_ref": "javascript:alert(1)"}, "invalid_url"),
    ({"adjustment_type": "device_fault"}, "no_effect"),
    ({"is_paid": "maybe"}, "invalid_boolean"),
    ({"source": "fax"}, "invalid"),
])
def test_invalid_requests(make_enrollee, values, code):
    body = {"start_date": MONDAY, "adjustment_type": "sick", **values}
    with pytest.raises(InvalidInput) as error:
        services.create_adjustment(make_enrollee(), **body)
    assert error.value.code == code


def test_overlaps_are_refused(make_enrollee, admin_user):
    e, other = make_enrollee(), make_enrollee()
    first = request(e, end_date=date(2026, 1, 7))
    with pytest.raises(InvalidInput) as error:
        request(e, date(2026, 1, 7))
    assert error.value.code == "overlap"
    request(other, date(2026, 1, 7))
    services.reject(first, by=admin_user)
    request(e, date(2026, 1, 7))


# --------------------------------------------------------------------------- approval


def grant(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return type(user).objects.get(pk=user.pk)


def test_permissions(make_enrollee, staff_user, django_user_model):
    e = make_enrollee()
    adjustment = request(e, by=staff_user)
    for action in (services.approve, services.reject):
        for by in (staff_user, None):
            with pytest.raises(PermissionRequired):
                action(adjustment, by=by)
    other = django_user_model.objects.create_user("other", password="pw")
    with pytest.raises(PermissionRequired):
        services.cancel(adjustment, by=other)
    other = grant(other, "approve_attendanceadjustment")
    services.approve(adjustment, by=other)
    with pytest.raises(PermissionRequired):  # own request, but no longer pending
        services.cancel(adjustment, by=staff_user)
    with pytest.raises(NotAllowed) as error:
        services.approve(adjustment, by=other)
    assert error.value.code == "invalid_transition"
    mine = request(e, date(2026, 1, 6), by=staff_user)
    assert services.cancel(mine, by=staff_user).status == "cancelled"


def test_custom_backend(make_enrollee, admin_user, django_user_model, fpa):
    fpa(APPROVAL_BACKEND="tests.testapp.owners.RecordingBackend")
    test_owners.SUBMITTED.clear()
    adjustment = request(make_enrollee(), by=admin_user)
    assert adjustment in test_owners.SUBMITTED and adjustment.status == "pending"
    with pytest.raises(PermissionRequired):
        services.approve(adjustment, by=admin_user)
    boss = django_user_model.objects.create_superuser("boss", "boss@example.com", "pw")
    assert services.approve(adjustment, by=boss).status == "approved"


def test_base_backend_contract():
    from fingerprint_attendance.approvals import BaseApprovalBackend

    backend = BaseApprovalBackend()
    backend.submitted(None)
    for check in (backend.can_approve, backend.can_reject, backend.can_cancel):
        with pytest.raises(NotImplementedError):
            check(None, None)


# --------------------------------------------------------------------------- locks


def test_locked_period(make_enrollee, make_device, fpa):
    fpa(DEFAULT_SCHEDULE=DAY_SHIFT)
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 9), local(2026, 1, 5, 17))
    waiting = request(e, date(2026, 1, 6))
    done = approved(e, date(2026, 1, 7))
    period = services.lock_period(date(2026, 1, 1), date(2026, 1, 31), name="January")
    before = list(AttendanceDay.objects.order_by("pk").values())
    # new requests, and decisions that would change days
    with pytest.raises(PeriodLocked):
        request(e, date(2026, 1, 30), end_date=date(2026, 2, 2))
    with pytest.raises(PeriodLocked):
        services.approve(waiting, force=True)
    with pytest.raises(PeriodLocked):
        services.cancel(done, force=True)
    services.reject(waiting, force=True)  # changes nothing, so it is allowed
    # punches
    with pytest.raises(PeriodLocked):
        services.create_manual_punch(e, datetime(2026, 1, 5, 20))
    with pytest.raises(PeriodLocked):
        services.adjust_punch(Punch.objects.first(), action="void")
    punch(e, d, local(2026, 1, 5, 21))
    late = Punch.objects.get(punched_at=datetime(2026, 1, 5, 21, tzinfo=LAGOS))
    assert late.has_flag("locked_period")
    # everything that recomputes
    services.create_policy("Strict", effective_from=date(2026, 1, 1), grace_in_minutes=0,
                           credit_rules=[{"credit": "0.1"}])
    services.calendar_changed(date(2026, 1, 1), date(2026, 1, 31))
    assert services.recompute(start=date(2026, 1, 1), end=date(2026, 1, 31)) == 0
    assert services.generate_absences(MONDAY, force=True) == 0
    assert list(AttendanceDay.objects.order_by("pk").values()) == before
    stored = day(e, MONDAY)
    with pytest.raises(PeriodLocked):
        stored.save()
    with pytest.raises(PeriodLocked):
        services.delete_enrollee(e)
    # unlocking is explicit, and brings the late punch in when asked
    services.unlock_period(period, recompute=True)
    result = day(e, MONDAY)
    assert result.punch_count == 3 and result.policy_version == "Strict v1"
    assert result.credit == Decimal("0.10")


def test_lock_transitions(admin_user):
    start, end = date(2026, 1, 1), date(2026, 1, 31)
    period = services.lock_period(start, end, by=admin_user)
    with pytest.raises(InvalidInput) as error:
        services.lock_period(end, date(2026, 2, 5))
    assert error.value.code == "period_overlap"
    with pytest.raises(InvalidInput):
        services.lock_period(end, start)
    with pytest.raises(NotAllowed):
        services.relock_period(period)
    services.unlock_period(period, by=admin_user, note="late payslip")
    with pytest.raises(NotAllowed):
        services.unlock_period(period)
    again = services.relock_period(period, by=admin_user)
    assert again.status == "locked" and again.note == "late payslip"
    assert again.unlocked_by == admin_user
    assert "[locked]" in str(again)


def test_locked_while_a_batch_runs(make_enrollee, make_device):
    """The processor has cached "not locked"; the save itself still refuses."""
    from fingerprint_attendance.processing.base import get_processor

    e = make_enrollee()
    make_device()
    processor = get_processor()
    assert not processor.is_locked(e, MONDAY)
    AttendancePeriod.objects.create(start_date=MONDAY, end_date=MONDAY, status="locked")
    assert processor.process_days(e, [MONDAY], create_empty=True) == []
    assert not AttendanceDay.objects.exists()


def test_purged_punches_do_not_turn_into_absence(make_enrollee, make_device, fpa):
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 9), local(2026, 1, 5, 17))
    fpa(RETENTION_PUNCHES_DAYS=30)
    call_command("fpa_purge_retention")
    assert not Punch.objects.exists()
    services.recompute(start=MONDAY, end=MONDAY)
    assert day(e, MONDAY).status == "present"


# --------------------------------------------------------------------------- API


def test_api_flow(api, make_enrollee, staff_user):
    e = make_enrollee()
    body = {"employee": e.employee.staff_number, "start_date": "2026-01-05",
            "adjustment_type": "training", "reference": "T-1",
            "evidence_ref": "https://files.example.com/1"}
    created = api.post(f"{API}attendance-adjustments/", body, format="json")
    assert created.status_code == 201, created.content
    item = created.json()
    assert (item["status"], item["source"], item["end_date"]) == \
        ("pending", "api", "2026-01-05")
    assert item["enrollee"] == str(e.uuid) and item["employee"] == e.employee.staff_number
    url = f"{API}attendance-adjustments/{item['id']}/"
    staff = APIClient()
    staff.force_authenticate(staff_user)
    assert staff.post(f"{url}approve/").status_code == 403
    done = api.post(f"{url}approve/", {"note": "ok"}, format="json").json()
    assert done["status"] == "approved" and done["decision_note"] == "ok"
    assert api.post(f"{url}reject/").status_code == 409
    assert api.patch(url, {"credit": "0"}, format="json").status_code == 405
    assert api.delete(url).status_code == 405
    days = api.get(f"{API}attendance-days/", {"enrollee": e.uuid}).json()["results"]
    assert days[0]["status"] == "training" and days[0]["credit"] == "1.00"
    assert api.post(f"{url}cancel/").json()["status"] == "cancelled"
    listed = api.get(f"{API}attendance-adjustments/", {
        "status": "cancelled", "from": "2026-01-05", "to": "2026-01-05"}).json()
    assert listed["count"] == 1
    second = api.post(f"{API}attendance-adjustments/", {**body, "start_date": "2026-01-06"},
                      format="json").json()
    rejected = api.post(f"{API}attendance-adjustments/{second['id']}/reject/")
    assert rejected.json()["status"] == "rejected"


def test_api_errors(api, make_enrollee, make_employee):
    url = f"{API}attendance-adjustments/"
    base = {"start_date": "2026-01-05", "adjustment_type": "sick"}
    assert "enrollee or employee" in str(api.post(url, base, format="json").json())
    unknown = {**base, "employee": make_employee().staff_number}
    assert "not enrolled" in str(api.post(url, unknown, format="json").json())
    bad = {**base, "enrollee": str(make_enrollee().uuid), "credit": "3"}
    assert api.post(url, bad, format="json").status_code == 400


def test_period_api(api, staff_user, make_enrollee, make_device):
    body = {"start_date": "2026-01-01", "end_date": "2026-01-31", "name": "January"}
    staff = APIClient()
    staff.force_authenticate(staff_user)
    assert staff.post(f"{API}attendance-periods/", body, format="json").status_code == 403
    period = api.post(f"{API}attendance-periods/", body, format="json").json()
    assert period["status"] == "locked"
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 30, 9), local(2026, 2, 2, 9))
    recompute = f"{API}attendance-days/recompute/"
    locked = api.post(recompute, {"start": "2026-01-05", "end": "2026-01-06"}, format="json")
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "period_locked"
    part = api.post(recompute, {"start": "2026-01-31", "end": "2026-02-02"}, format="json")
    assert part.json() == {"days_computed": 1, "locked_dates": ["2026-01-31"]}
    url = f"{API}attendance-periods/{period['id']}/"
    opened = api.post(f"{url}unlock/", {"note": "fix", "recompute": True}, format="json")
    assert opened.json()["status"] == "unlocked"
    assert day(e, date(2026, 1, 30)).punch_count == 1
    assert api.post(f"{url}lock/").json()["status"] == "locked"
    assert api.delete(url).status_code == 405


# --------------------------------------------------------------------------- events


def test_events(make_enrollee, admin_user, fpa):
    from fingerprint_attendance import signals

    fpa(WEBHOOKS_ENABLED=True)
    WebhookEndpoint.objects.create(name="all", url="https://x.test")
    names = ["adjustment_created", "adjustment_approved", "adjustment_rejected",
             "adjustment_status_changed", "attendance_computed", "period_locked",
             "period_unlocked"]
    seen = []

    def receiver(event, payload, **kwargs):
        seen.append((event, payload))

    for name in names:
        getattr(signals, name).connect(receiver)
    broadcast = []
    try:
        with mock.patch("fingerprint_attendance.webhooks.delivery.deliver"), \
                mock.patch("fingerprint_attendance.realtime.backends.NullRealtimeBackend."
                           "broadcast", lambda self, event, payload: broadcast.append(event)):
            e = make_enrollee()
            services.approve(request(e), by=admin_user)
            services.reject(request(e, date(2026, 1, 6)), by=admin_user)
            services.unlock_period(services.lock_period(date(2025, 1, 1), date(2025, 1, 2)))
    finally:
        for name in names:
            getattr(signals, name).disconnect(receiver)
    assert {event for event, _ in seen} == set(names)
    for event, payload in seen:
        assert "owner_key" in payload, event
    changed = next(p for event, p in seen if event == "adjustment_status_changed")
    assert (changed["old_status"], changed["new_status"]) == ("pending", "approved")
    assert set(names) <= set(WebhookDelivery.objects.values_list("event", flat=True))
    assert set(names) - {"adjustment_status_changed"} <= set(broadcast)


# --------------------------------------------------------------------------- admin


def test_admin(client, admin_user, make_enrollee):
    client.force_login(admin_user)
    base = "/admin/fingerprint_attendance/"
    e = make_enrollee()
    form = {"enrollee": e.pk, "start_date": "2026-01-05", "end_date": "2026-01-05",
            "adjustment_type": "sick", "proposed_status": "", "credit": "", "clock_in": "",
            "clock_out": "", "is_paid": "unknown", "reason": "", "reference": "",
            "evidence_ref": ""}
    assert client.post(f"{base}attendanceadjustment/add/", form).status_code == 302
    adjustment = AttendanceAdjustment.objects.get()
    assert adjustment.requested_by == admin_user
    again = client.post(f"{base}attendanceadjustment/add/", form, follow=True)
    assert "Overlaps the pending" in again.content.decode()
    assert AttendanceAdjustment.objects.count() == 1
    action = {"action": "approve", "_selected_action": [adjustment.pk]}
    client.post(f"{base}attendanceadjustment/", action)
    adjustment.refresh_from_db()
    assert adjustment.status == "approved"
    client.post(f"{base}attendanceadjustment/", {**action, "action": "cancel"})
    client.post(f"{base}attendanceadjustment/", {**action, "action": "reject"})
    adjustment.refresh_from_db()
    assert adjustment.status == "cancelled"
    period = {"name": "Jan", "start_date": "2026-01-01", "end_date": "2026-01-31", "note": "",
              "metadata": "{}"}
    client.post(f"{base}attendanceperiod/add/", period)
    saved = AttendancePeriod.objects.get()
    for name, status in (("unlock", "unlocked"), ("lock", "locked")):
        client.post(f"{base}attendanceperiod/", {"action": name, "_selected_action": [saved.pk]})
        saved.refresh_from_db()
        assert saved.status == status
    for name in ("attendanceadjustment", "attendanceperiod", "attendancepolicy",
                 "attendanceimport", "attendanceday"):
        assert client.get(f"{base}{name}/").status_code == 200
    assert client.get(f"{base}attendanceperiod/{saved.pk}/change/").status_code == 200


def test_generate_absences_respects_approved_future_leave(make_enrollee):
    e = make_enrollee()
    backdate(e)
    AttendanceAdjustment.objects.create(enrollee=e, start_date=MONDAY, end_date=MONDAY,
                                        adjustment_type="training", status="approved")
    services.generate_absences(MONDAY, force=True)
    assert day(e, MONDAY).status == "training"
    assert str(AttendanceAdjustment.objects.get()).startswith("training 2026-01-05")
    assert Enrollee.objects.get().attendance_adjustments.count() == 1
