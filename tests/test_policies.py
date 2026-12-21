"""Policies and credits, timezones, the absence provider, roster days and the summary."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from fingerprint_attendance import services
from fingerprint_attendance.calendar.absences import AbsenceInfo, BaseAbsenceProvider
from fingerprint_attendance.exceptions import InvalidInput, NotAllowed
from fingerprint_attendance.models import (
    AttendanceDay,
    AttendancePolicy,
    DeviceGroup,
    Holiday,
    ShiftAssignment,
    WorkSchedule,
)
from fingerprint_attendance.models.abstract import ImmutableRecordError
from tests.conftest import local
from tests.test_processing_calendar import LAGOS, backdate, day, punch
from tests.testapp import owners as test_owners
from tests.testapp.owners import ABSENCES

pytestmark = pytest.mark.django_db
API = "/api/fingerprint/v1/"
MONDAY, SATURDAY = date(2026, 1, 5), date(2026, 1, 10)
START = date(2026, 1, 1)
SHIFT = {"start": "09:00", "end": "17:00", "break_minutes": 60, "grace_in_minutes": 5}
NEW_YORK = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _reset():
    ABSENCES.clear()
    test_owners.SUBMITTED.clear()


# --------------------------------------------------------------------------- policies


def test_without_a_policy(make_enrollee, make_device, fpa):
    """The 0.1.0 result, plus the new columns."""
    fpa(DEFAULT_SCHEDULE=SHIFT)
    e, d = make_enrollee(), make_device()
    punch(e, d, local(2026, 1, 5, 9, 20), local(2026, 1, 5, 19),
          local(2026, 1, 10, 9), local(2026, 1, 10, 12))
    result = day(e, MONDAY)
    assert result.status == "late" and result.credit == Decimal("1.00")
    assert (result.worked_minutes, result.late_minutes, result.early_leave_minutes) == \
        (520, 20, 0)
    assert result.overtime_minutes == 0 and result.origin == "punch"
    assert result.policy is None and result.policy_version == ""
    saturday = day(e, SATURDAY)
    assert saturday.status == "worked_on_off_day" and saturday.credit == 1
    assert saturday.overtime_rest_day_minutes == 0


def test_credit_rules_and_rounding(make_enrollee, make_device, fpa):
    fpa(DEFAULT_SCHEDULE=SHIFT)
    e, d = make_enrollee(), make_device()
    policy = services.create_policy(
        "Office", effective_from=START, grace_in_minutes=15, round_in_minutes=15,
        round_out_minutes=30, round_out_mode="down", unpaid_break_minutes=30,
        paid_break_minutes=15, break_after_minutes=300, overtime_after_minutes=30,
        credit_rules=[
            {"credit": "1", "in_before": "09:30", "min_worked_minutes": 400},
            {"credit": "0.5", "min_worked_minutes": 200}])
    punch(e, d, local(2026, 1, 5, 9, 12), local(2026, 1, 5, 19, 20),  # Monday
          local(2026, 1, 6, 10, 0), local(2026, 1, 6, 17, 0),  # too late for a full credit
          local(2026, 1, 7, 9, 0), local(2026, 1, 7, 11, 0),  # too short for any
          local(2026, 1, 8, 9, 0), local(2026, 1, 8, 13, 0))  # no break under five hours
    result = day(e, MONDAY)
    # the real clock times are stored; 09:12 counts as 09:15 and 19:20 as 19:00
    assert result.first_in == datetime(2026, 1, 5, 9, 12, tzinfo=LAGOS)
    assert result.last_out == datetime(2026, 1, 5, 19, 20, tzinfo=LAGOS)
    assert result.worked_minutes == 9 * 60 + 45 - 30
    assert result.status == "present" and result.credit == 1
    assert result.policy == policy and result.policy_version == "Office v1"
    assert result.extra["paid_break_minutes"] == 15
    assert result.overtime_minutes == result.worked_minutes - (8 * 60 - 30)
    assert day(e, date(2026, 1, 6)).credit == Decimal("0.50")
    assert day(e, date(2026, 1, 7)).credit == 0
    assert day(e, date(2026, 1, 8)).worked_minutes == 240
    assert day(e, date(2026, 1, 8)).credit == Decimal("0.50")


@pytest.mark.parametrize(("mode", "expected"), [("nearest", 5), ("up", 10), ("down", 5)])
def test_rounding_modes(mode, expected):
    from fingerprint_attendance.processing.policy import round_time

    value = datetime(2026, 1, 5, 9, 6, 30, tzinfo=LAGOS)
    assert round_time(value, 5, mode, LAGOS).minute == expected
    exact = datetime(2026, 1, 5, 9, 5, tzinfo=LAGOS)
    assert round_time(exact, 5, mode, LAGOS) == exact
    assert round_time(value, 0, mode, LAGOS) == value


def test_overtime_categories(make_enrollee, make_device):
    """Without a shift, ``standard_minutes`` says what a normal day is."""
    e, d = make_enrollee(), make_device()
    Holiday.objects.create(date=date(2026, 1, 6), name="Festival")
    services.create_policy("OT", effective_from=START, standard_minutes=480)
    for number in (5, 6, 10):
        punch(e, d, local(2026, 1, number, 8), local(2026, 1, number, 18))
    normal, holiday, rest = day(e, MONDAY), day(e, date(2026, 1, 6)), day(e, SATURDAY)

    def overtime(row):
        return (row.overtime_minutes, row.overtime_rest_day_minutes,
                row.overtime_holiday_minutes)

    assert overtime(normal) == (120, 0, 0)
    assert overtime(holiday) == (0, 0, 600)
    assert overtime(rest) == (0, 600, 0)
    assert normal.credit == 1 and rest.credit == 0 and holiday.credit == 0
    services.create_policy("OT", effective_from=START, credit_non_working_days=True)
    assert day(e, SATURDAY).credit == 1


def test_versions_and_priority(make_enrollee, make_device, fpa):
    fpa(DEFAULT_SCHEDULE={**SHIFT, "name": "Early"},
        POLICY_GROUP_RESOLVER="tests.test_policies.group_of")
    e, d = make_enrollee(pin="5"), make_device()
    for number in (5, 6, 12):
        punch(e, d, local(2026, 1, number, 9), local(2026, 1, number, 17))

    def versions():
        return [day(e, date(2026, 1, n)).policy_version for n in (5, 6, 12)]

    services.create_policy("All", effective_from=START)
    assert versions() == ["All v1"] * 3
    services.create_policy("All", effective_from=date(2026, 1, 6))
    assert versions() == ["All v1", "All v2", "All v2"]
    services.create_policy("Shift", effective_from=date(2026, 1, 12), scope="shift",
                           target="Early")
    assert versions()[2] == "Shift v1"
    services.create_policy("Other", effective_from=START, scope="shift", target="Night")
    assert versions() == ["All v1", "All v2", "Shift v1"]
    services.create_policy("Grade", effective_from=date(2026, 1, 6), scope="group", target="g5")
    assert versions() == ["All v1", "Grade v1", "Grade v1"]


def group_of(enrollee, work_date):
    return f"g{enrollee.device_pin}"


def test_policy_for_a_schedule_row(make_enrollee, make_device, fpa):
    fpa(SCHEDULE_MODELS_ENABLED=True, SCHEDULE_PROVIDER="database")
    e, d = make_enrollee(), make_device()
    schedule = WorkSchedule.objects.create(name="Shop", start_time="09:00", end_time="17:00")
    ShiftAssignment.objects.create(schedule=schedule, enrollee=e, start_date=START)
    services.create_policy("ById", effective_from=START, scope="shift",
                           target=str(schedule.uuid))
    punch(e, d, local(2026, 1, 5, 9), local(2026, 1, 5, 17))
    assert day(e, MONDAY).policy_version == "ById v1"
    services.create_policy("ByName", effective_from=date(2026, 1, 2), scope="shift",
                           target="Shop")
    assert day(e, MONDAY).policy_version == "ByName v1"


def test_custom_rule(make_enrollee, make_device, fpa):
    fpa(POLICY_CUSTOM_RULES={"double": "tests.testapp.owners.double_shift_bonus"})
    e, d = make_enrollee(), make_device()
    services.create_policy("Double", effective_from=START, custom_rule="double")
    punch(e, d, local(2026, 1, 5, 6), local(2026, 1, 5, 21),
          local(2026, 1, 6, 9), local(2026, 1, 6, 17))
    assert day(e, MONDAY).credit == 2 and day(e, date(2026, 1, 6)).credit == 1


@pytest.mark.parametrize("values", [
    {"target": "x"}, {"scope": "shift"}, {"scope": "planet", "target": "x"}, {"colour": 1},
    {"round_in_minutes": -1}, {"grace_in_minutes": "5"}, {"round_in_mode": "sideways"},
    {"custom_rule": "os.system"}, {"credit_rules": {}}, {"credit_rules": [{}]},
    {"credit_rules": [{"credit": "x"}]}, {"credit_rules": [{"credit": 2}]},
    {"credit_rules": [{"credit": 1, "in_before": "soon"}]},
    {"credit_rules": [{"credit": 1, "min_worked_minutes": "many"}]},
    {"credit_rules": [{"credit": 1, "weather": "fine"}]},
])
def test_invalid_policies(values):
    with pytest.raises(InvalidInput):
        services.create_policy("P", effective_from=START, **values)
    assert not AttendancePolicy.objects.exists()


def test_policies_are_immutable_and_protected(make_enrollee, make_device):
    policy = services.create_policy("P", effective_from=START)
    unused = services.create_policy("Q", effective_from=date(2040, 1, 1))
    with pytest.raises(ImmutableRecordError):
        policy.save()
    punch(make_enrollee(), make_device(), local(2026, 1, 5, 9))
    with pytest.raises(NotAllowed) as error:
        services.delete_policy(policy)
    assert error.value.code == "policy_in_use"
    services.delete_policy(unused)
    assert AttendancePolicy.objects.get() == policy and str(policy) == "P v1"


def test_policy_api_and_admin(api, client, admin_user):
    body = {"name": "Std", "effective_from": "2026-01-01",
            "credit_rules": [{"credit": "0.5", "in_before": "10:00"}]}
    first = api.post(f"{API}attendance-policies/", body, format="json")
    assert first.status_code == 201, first.content
    assert first.json()["version"] == 1
    assert first.json()["credit_rules"] == [{"credit": "0.50", "in_before": "10:00:00"}]
    assert api.post(f"{API}attendance-policies/", body, format="json").json()["version"] == 2
    url = f"{API}attendance-policies/{first.json()['id']}/"
    assert api.put(url, body, format="json").status_code == 405
    assert api.delete(url).status_code == 204
    bad = api.post(f"{API}attendance-policies/", {**body, "custom_rule": "os.system"},
                   format="json")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "unknown_custom_rule"
    client.force_login(admin_user)
    form = {"name": "Admin", "scope": "global", "target": "", "effective_from": "2026-02-01",
            "round_in_minutes": 0, "round_in_mode": "nearest", "round_out_minutes": 0,
            "round_out_mode": "nearest", "paid_break_minutes": 0, "break_after_minutes": 0,
            "overtime_after_minutes": 0, "credit_rules": "[]", "metadata": "{}"}
    page = client.post("/admin/fingerprint_attendance/attendancepolicy/add/", form)
    assert page.status_code == 302
    assert AttendancePolicy.objects.get(name="Admin").version == 3


def test_custom_rules_are_checked(fpa):
    from fingerprint_attendance.checks import check_settings

    fpa(POLICY_CUSTOM_RULES={"a": "nowhere.at.all", "b": "tests.testapp.owners.KEYS",
                             "c": "tests.testapp.owners.double_shift_bonus"})
    assert [m.id for m in check_settings()].count("fpa.E025") == 2


# --------------------------------------------------------------------------- timezones


def test_days_in_the_site_timezone(make_enrollee, make_device, fpa):
    """A New York evening shift is one day there, although it crosses midnight in Lagos."""
    fpa(DEFAULT_SCHEDULE={"start": "14:00", "end": "22:00"}, ATTENDANCE_ZONE_RESOLVER="site")
    site = DeviceGroup.objects.create(name="New York", timezone="America/New_York")
    here, there = make_enrollee(), make_enrollee(groups=[site])
    lagos, york = make_device(), make_device()
    york.groups.add(site)  # the device takes its site's timezone as well
    for person, device in ((here, lagos), (there, york)):
        punch(person, device, local(2026, 1, 5, 14, 10), local(2026, 1, 5, 22))
    result = day(there, MONDAY)
    assert AttendanceDay.objects.filter(enrollee=there).count() == 1
    assert result.first_in == datetime(2026, 1, 5, 14, 10, tzinfo=NEW_YORK)
    assert (result.late_minutes, result.worked_minutes) == (10, 470)
    assert day(here, MONDAY).first_in == datetime(2026, 1, 5, 14, 10, tzinfo=LAGOS)


def test_one_timezone_unless_asked(make_enrollee, make_device):
    site = DeviceGroup.objects.create(name="New York", timezone="America/New_York")
    e, d = make_enrollee(groups=[site]), make_device(timezone="America/New_York")
    punch(e, d, local(2026, 1, 5, 14), local(2026, 1, 5, 22))
    assert AttendanceDay.objects.count() == 2  # 0.1.0 behaviour


def test_overnight_shift_in_another_timezone(make_enrollee, make_device, fpa):
    fpa(DEFAULT_SCHEDULE={"start": "22:00", "end": "06:00"}, DAY_BOUNDARY_RESOLVER="shift_aware",
        ATTENDANCE_ZONE_RESOLVER="tests.testapp.owners.lagos_or_new_york")
    e, other = make_enrollee(pin="77"), make_enrollee(pin="78")
    punch(e, make_device(timezone="America/New_York"), local(2026, 1, 5, 22),
          local(2026, 1, 6, 6, 30))
    punch(other, make_device(), local(2026, 1, 5, 22), local(2026, 1, 6, 6, 30))
    for person in (e, other):
        row = AttendanceDay.objects.get(enrollee=person)
        assert row.work_date == MONDAY and row.worked_minutes == 510
    services.recompute(start=MONDAY, end=MONDAY)
    assert AttendanceDay.objects.count() == 2


def test_offset_boundary_uses_the_zone(make_enrollee, make_device, fpa):
    fpa(DAY_BOUNDARY_RESOLVER="offset", DAY_START_TIME="04:00",
        ATTENDANCE_ZONE_RESOLVER="tests.testapp.owners.lagos_or_new_york")
    e = make_enrollee(pin="77")
    punch(e, make_device(timezone="America/New_York"), local(2026, 1, 5, 18),
          local(2026, 1, 6, 3, 30))
    assert AttendanceDay.objects.get().work_date == MONDAY


def test_absences_follow_local_midnight(make_enrollee, fpa, monkeypatch):
    fpa(ATTENDANCE_ZONE_RESOLVER="tests.testapp.owners.lagos_or_new_york")
    york, lagos = make_enrollee(pin="77"), make_enrollee(pin="78")
    backdate(york, lagos)
    # 06:30 in Lagos on Tuesday; still before the cut-off and half past midnight in New York
    moment = datetime(2026, 1, 6, 6, 30, tzinfo=LAGOS)
    monkeypatch.setattr("fingerprint_attendance.services.attendance.now", lambda: moment)
    services.generate_absences()
    assert day(lagos, MONDAY).status == "absent"
    assert not AttendanceDay.objects.filter(enrollee=york, work_date=date(2026, 1, 6)).exists()


def test_group_timezone_is_validated(api):
    bad = api.post(f"{API}device-groups/", {"name": "A", "timezone": "Mars/Base"}, format="json")
    assert bad.status_code == 400
    good = api.post(f"{API}device-groups/", {"name": "A", "timezone": "Europe/Paris"},
                    format="json")
    assert good.json()["timezone"] == "Europe/Paris"


# --------------------------------------------------------------------------- absences


@pytest.fixture
def absences(fpa):
    fpa(ABSENCE_PROVIDER="tests.testapp.owners.ListAbsenceProvider", DEFAULT_SCHEDULE=SHIFT)


def test_provided_absence_is_never_absent(absences, make_enrollee):
    e = make_enrollee()
    backdate(e)
    ABSENCES.append(AbsenceInfo(MONDAY, "annual", reference="L-7"))
    ABSENCES.append({"date": date(2026, 1, 6), "type": "study", "paid": False})
    for number in (5, 6, 7):
        services.generate_absences(date(2026, 1, number), force=True)
    result = day(e, MONDAY)
    assert (result.status, result.day_type, result.origin) == ("on_leave", "leave", "absence")
    assert (result.absence_type, result.absence_reference) == ("annual", "L-7")
    assert result.credit == 1 and result.is_paid
    unpaid = day(e, date(2026, 1, 6))
    assert unpaid.credit == 0 and not unpaid.is_paid and unpaid.status == "on_leave"
    assert day(e, date(2026, 1, 7)).status == "absent"


def test_half_day_absence_fills_the_rest(absences, make_enrollee, make_device):
    services.create_policy("Half", effective_from=START, credit_rules=[
        {"credit": "1", "min_worked_minutes": 400}, {"credit": "0.5", "min_worked_minutes": 60}])
    e, d = make_enrollee(), make_device()
    for number in (5, 6):
        ABSENCES.append(AbsenceInfo(date(2026, 1, number), "annual", Decimal("0.5")))
    punch(e, d, local(2026, 1, 5, 13), local(2026, 1, 5, 17),
          local(2026, 1, 6, 9), local(2026, 1, 6, 17))
    half = day(e, MONDAY)
    assert half.credit == 1 and half.absence_credit == Decimal("0.50")
    assert "late" not in half.statuses  # the morning off was approved
    full = day(e, date(2026, 1, 6))
    assert full.credit == 1 and full.absence_credit == 0


def test_two_half_days(absences, make_enrollee):
    e = make_enrollee()
    ABSENCES.extend([AbsenceInfo(MONDAY, "annual", Decimal("0.5")),
                     AbsenceInfo(MONDAY, "sick", Decimal("0.5"), paid=False)])
    from fingerprint_attendance.processing.base import get_processor

    result = get_processor().process_range(e, MONDAY, MONDAY, create_empty=True)[0]
    assert result.credit == 1 and result.absence_type == "annual"


def test_absence_with_a_custom_calendar(make_enrollee, fpa):
    fpa(ABSENCE_PROVIDER="tests.testapp.owners.ListAbsenceProvider",
        CALENDAR_PROVIDER="tests.test_policies.AlwaysOpen")
    e = make_enrollee()
    backdate(e)
    ABSENCES.append(AbsenceInfo(SATURDAY, "annual"))
    services.generate_absences(SATURDAY, force=True)
    assert day(e, SATURDAY).status == "on_leave"


class AlwaysOpen:
    def get_day_info(self, enrollee, day):
        from fingerprint_attendance.calendar.types import DayInfo

        return DayInfo(day, "workday")


def test_base_provider_contract():
    with pytest.raises(NotImplementedError):
        BaseAbsenceProvider().get_absences(None, MONDAY, MONDAY)


# --------------------------------------------------------------------------- roster


def test_roster_defines_workdays(make_enrollee, make_device, api, fpa):
    fpa(SCHEDULE_MODELS_ENABLED=True, SCHEDULE_PROVIDER="database",
        ROSTER_DEFINES_WORKDAYS=True)
    rostered, other = make_enrollee(), make_enrollee()
    backdate(rostered, other)
    weekend = WorkSchedule.objects.create(name="Weekend", start_time="09:00",
                                          end_time="17:00", weekdays=[5, 6])
    ShiftAssignment.objects.create(schedule=weekend, enrollee=rostered, start_date=START)
    for number in (9, 10):
        services.generate_absences(date(2026, 1, number), force=True)
    assert day(rostered, date(2026, 1, 9)).status == "off"
    assert day(rostered, SATURDAY).status == "absent"
    assert day(other, date(2026, 1, 9)).status == "absent"  # no roster: the calendar decides
    assert day(other, SATURDAY).status == "off"
    days = api.get(f"{API}calendar/", {"enrollee": rostered.uuid, "from": "2026-01-09",
                                       "to": "2026-01-10"}).json()["days"]
    assert [d["day_type"] for d in days] == ["off", "workday"]


# --------------------------------------------------------------------------- summary


def test_summary(absences, make_enrollee, make_device, api):
    e, idle = make_enrollee(name="=cmd()"), make_enrollee()
    backdate(e, idle)
    d = make_device()
    Holiday.objects.create(date=date(2026, 1, 8), name="Festival")
    services.create_policy("P", effective_from=START)
    ABSENCES.extend([AbsenceInfo(date(2026, 1, 6), "annual", Decimal("0.5")),
                     AbsenceInfo(date(2026, 1, 7), "study", paid=False)])
    punch(e, d, local(2026, 1, 5, 9, 30), local(2026, 1, 5, 19),
          local(2026, 1, 8, 9), local(2026, 1, 8, 12),
          local(2026, 1, 9, 9),
          local(2026, 1, 10, 9), local(2026, 1, 10, 11))
    for number in range(5, 12):
        services.generate_absences(date(2026, 1, number), force=True)
    row, quiet = sorted(services.summary([e, idle.employee], MONDAY, date(2026, 1, 13)),
                        key=lambda r: r["enrollee"] != str(e.uuid))
    # Mon worked, Tue half leave, Wed unpaid leave, Thu holiday, Fri one punch; 12-13 missing
    assert row["scheduled_days"] == 6 and row["missing_days"] == 2
    assert row["present_days"] == 4 and row["incomplete_days"] == 1
    assert row["paid_absences"] == {"annual": {"days": 1, "credit": Decimal("0.50")}}
    assert row["unpaid_absences"] == Decimal("1.00") and row["absent_days"] == 0
    assert row["paid_holidays"] == 1 and row["total_credit"] == Decimal("1.50")
    assert row["late_count"] == 1 and row["late_minutes"] == 30
    assert row["overtime_minutes"] == {"normal": 90, "rest_day": 60, "public_holiday": 120}
    assert row["worked_minutes"] == 8 * 60 + 30 + 120 + 60 and row["locked"] is False
    assert quiet["absent_days"] == 2 and quiet["present_days"] == 0
    services.lock_period(MONDAY, date(2026, 1, 13))
    query = {"from": "2026-01-05", "to": "2026-01-13", "enrollee": str(e.uuid)}
    url = f"{API}attendance-summary/"
    body = api.get(url, query).json()["results"]
    assert len(body) == 1 and float(body[0]["total_credit"]) == 1.5
    assert body[0]["locked"] is True
    response = api.get(url, {**query, "output": "csv"})
    assert "attachment" in response["Content-Disposition"]
    table = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert table[0]["total_credit"] == "1.50" and table[0]["paid_absence_annual"] == "0.50"
    assert table[0]["display_name"].startswith("'=")  # not run as a formula
    openpyxl = pytest.importorskip("openpyxl")
    response = api.get(url, {**query, "output": "xlsx"})
    sheet = openpyxl.load_workbook(io.BytesIO(response.content)).active
    assert sheet.max_row == 2 and sheet["A1"].value == "employee_code"
    assert api.get(url, {**query, "output": "pdf"}).status_code == 400
    assert api.get(url, {"from": "x"}).status_code == 400
    assert api.get(url, {"from": "2026-01-01", "to": "2028-01-01"}).status_code == 400


def test_summary_edges(make_enrollee):
    e = make_enrollee()
    with pytest.raises(InvalidInput):
        services.summary(None, date(2026, 1, 2), date(2026, 1, 1))
    with pytest.raises(InvalidInput):
        services.summary(None, date(2026, 1, 1), date(2028, 1, 1))
    # days before someone was enrolled are not "missing"
    row = services.summary(None, START, date(2026, 1, 31))[0]
    assert row["scheduled_days"] == 0 and row["missing_days"] == 0
    # a day computed by 0.1.0, without the new columns
    AttendanceDay.objects.create(enrollee=e, work_date=MONDAY, status="on_leave",
                                 statuses=["on_leave"], day_type="leave")
    AttendanceDay.objects.create(enrollee=e, work_date=date(2026, 1, 6), status="present",
                                 statuses=["present"], day_type="workday",
                                 first_in=datetime(2026, 1, 6, 9, tzinfo=LAGOS),
                                 worked_duration=timedelta(hours=8))
    row = services.summary(None, START, date(2026, 1, 31))[0]
    assert row["paid_absences"] == {"leave": {"days": 1, "credit": Decimal("1.00")}}
    assert row["present_days"] == 1 and row["worked_minutes"] == 480


def test_a_month_takes_few_queries(make_enrollee, make_device, django_assert_max_num_queries):
    from fingerprint_attendance.processing.base import get_processor

    e, d = make_enrollee(), make_device()
    punch(e, d, *(local(2026, 1, n, h) for n in range(1, 32) for h in (9, 17)))
    services.create_policy("P", effective_from=START, recompute=False)
    processor = get_processor()
    with django_assert_max_num_queries(31 * 6 + 15):
        processor.process_range(e, START, date(2026, 1, 31))
