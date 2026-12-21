"""Spreadsheet import: templates, validation, error report, commit."""

from __future__ import annotations

import io
import sys
import zipfile
from datetime import date, datetime, time
from decimal import Decimal
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from fingerprint_attendance import services
from fingerprint_attendance.exceptions import DependencyMissing, InvalidInput, NotAllowed
from fingerprint_attendance.models import (
    AttendanceAdjustment,
    AttendanceDay,
    AttendanceImport,
    Punch,
)
from fingerprint_attendance.services.imports import COLUMNS

pytestmark = pytest.mark.django_db
API = "/api/fingerprint/v1/attendance-imports/"
MARKER = "#fpa-template,adjustments,1"
HEADER = ",".join(COLUMNS["adjustments"])


def sheet(*rows, marker=MARKER, header=HEADER, sep=","):
    return "\r\n".join([marker, header, *rows]).replace(",", sep).encode()


def preview(*rows, kind="adjustments", **kwargs):
    return services.preview_import(kind, sheet(*rows, **kwargs), filename="may.csv")


def codes(batch):
    return {row["row"]: [(e["column"], e["code"]) for e in row["errors"]]
            for row in batch.rejected}


@pytest.fixture
def people(make_enrollee):
    return [make_enrollee(staff_number=number) for number in ("007", "E-2", "E-3")]


# --------------------------------------------------------------------------- templates


@pytest.mark.parametrize("kind", ["adjustments", "manual_punches"])
@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
def test_templates_can_be_uploaded_again(kind, file_format, people):
    if file_format == "xlsx":
        pytest.importorskip("openpyxl")
    content, content_type = services.import_template(kind, file_format)
    assert file_format in content_type or "spreadsheetml" in content_type
    with pytest.raises(InvalidInput) as error:  # valid, only empty
        services.preview_import(kind, content)
    assert error.value.code == "empty_file"


def test_unknown_kind_and_format():
    for args in (("payslips",), ("adjustments", "pdf")):
        with pytest.raises(InvalidInput):
            services.import_template(*args)


# --------------------------------------------------------------------------- validation


def test_every_row_is_checked(people, make_employee):
    make_employee(staff_number="E-9")  # exists, but is not enrolled
    services.create_adjustment(people[1], start_date="2026-01-12", adjustment_type="sick")
    services.lock_period(date(2025, 12, 1), date(2025, 12, 31))
    batch = preview(
        "007,2026-01-05,,sick,,,,,yes,Flu,MED-1,https://files.example.com/1",  # line 3
        "E-404,2026-01-05,,sick",
        "E-9,2026-01-05,,sick",
        ",2026-01-05,,sick",
        "E-2,05/01/2026,,sick",
        "E-2,2026-02-30,,sick",
        "E-2,2026-01-09,2026-01-07,sick",
        "E-2,2026-01-05,,party",
        "E-2,2026-01-05,,sick,,1.5",
        "E-2,2026-01-05,,sick,asleep",
        "E-2,2026-01-05,,sick,,,9am",
        "E-2,2026-01-05,,sick,,,,,perhaps",
        "E-2,2025-12-30,2026-01-02,sick",
        "E-2,2026-01-12,,training",
        "E-2,2026-01-11,2026-01-13,training",
        "007,2026-01-05,,SICK",
        "007,2026-01-04,2026-01-06,training",
        "E-3,2026-01-05,,Other,present,0.5,08:30,17:00,no",
        "E-3,2026-01-06,,device_fault",
        "E-404,bad,,party",
    )
    assert [r["row"] for r in batch.accepted] == [3, 20]
    assert codes(batch) == {
        4: [("employee_code", "unknown_employee")], 5: [("employee_code", "unknown_employee")],
        6: [("employee_code", "required")], 7: [("date", "bad_date")], 8: [("date", "bad_date")],
        9: [("end_date", "bad_date")], 10: [("adjustment_type", "invalid_type")],
        11: [("credit", "invalid_credit")], 12: [("status", "invalid_status")],
        13: [("clock_in", "bad_time")], 14: [("paid", "invalid_boolean")],
        15: [("date", "period_locked")], 16: [("date", "duplicate")], 17: [("date", "overlap")],
        18: [("date", "duplicate")], 19: [("date", "overlap")],
        21: [("adjustment_type", "no_effect")],
        22: [("employee_code", "unknown_employee"), ("date", "bad_date"),
             ("adjustment_type", "invalid_type")],
    }
    assert "row 3" in batch.rejected[14]["errors"][0]["message"]
    assert not AttendanceAdjustment.objects.filter(source="import").exists()


@pytest.mark.parametrize(("content", "code"), [
    (sheet("007,2026-01-05,,sick", marker="#fpa-template,adjustments,0"), "outdated_template"),
    (sheet("007,2026-01-05,,sick", marker="#fpa-template,manual_punches,1"), "wrong_template"),
    (f"{HEADER}\r\n007,2026-01-05,,sick".encode(), "missing_template_version"),
    (sheet("007,2026-01-05", header="employee_code,date"), "bad_columns"),
    (sheet("007,2026-01-05,sick,9", header="employee_code,date,adjustment_type,salary"),
     "bad_columns"),
    (sheet("007,1,sick,1", header="employee_code,date,adjustment_type,date"), "bad_columns"),
    (MARKER.encode(), "bad_columns"),
    (b"\x00\x01\x02", "unsupported_file"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest", "unsupported_file"),
    (b"PK\x03\x04broken", "unsupported_file"),
])
def test_unusable_files(people, content, code):
    if content.startswith(b"PK"):
        pytest.importorskip("openpyxl")
    with pytest.raises(InvalidInput) as error:
        services.preview_import("adjustments", content)
    assert error.value.code == code
    assert not AttendanceImport.objects.exists()


def test_limits(people, fpa):
    fpa(IMPORT_MAX_ROWS=2)
    assert len(preview("007,2026-01-05,,sick", "E-2,2026-01-05,,sick", ",,,").accepted) == 2
    with pytest.raises(InvalidInput) as error:
        preview(*["007,2026-01-05,,sick"] * 3)
    assert error.value.code == "too_many_rows"
    with pytest.raises(InvalidInput):
        preview(*[","] * 2000)
    fpa(IMPORT_MAX_BYTES=20)
    with pytest.raises(InvalidInput) as error:
        preview("007,2026-01-05,,sick")
    assert error.value.code == "file_too_large"


def test_zip_bomb(people, monkeypatch):
    pytest.importorskip("openpyxl")
    monkeypatch.setattr("fingerprint_attendance.utils.tabular.MAX_UNPACKED", 1000)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a", "0" * 5000)
    with pytest.raises(InvalidInput) as error:
        services.preview_import("adjustments", buffer.getvalue())
    assert error.value.code == "file_too_large"


@pytest.mark.parametrize("sep", [";", "\t"])
def test_files_as_excel_saves_them(people, sep):
    """Semicolons in many locales, a BOM, Windows-1252 text and padding after the marker."""
    row = "007,2026-01-05,,sick,,,,,,Grippe à la maison"
    content = sheet(row, marker=MARKER + ",,,,", sep=sep)
    assert len(services.preview_import("adjustments", b"\xef\xbb\xbf" + content).accepted) == 1
    legacy = services.preview_import(
        "adjustments", content.decode().encode("cp1252"))
    assert legacy.accepted[0]["reason"] == "Grippe à la maison"


def test_xlsx_cells_keep_their_meaning(people):
    """Real dates, times, numbers and booleans, as Excel stores them."""
    openpyxl = pytest.importorskip("openpyxl")
    content, _ = services.import_template("adjustments", "xlsx")
    book = openpyxl.load_workbook(io.BytesIO(content))
    page = book.worksheets[0]
    assert page["A2"].number_format == "@"  # 007 stays 007
    page.delete_rows(2, 500)
    page.append(["007", datetime(2026, 1, 5), date(2026, 1, 6), "other", "present", 0.5,
                 time(8, 30), time(17, 0), True, "x", 12.0, None])
    buffer = io.BytesIO()
    book.save(buffer)
    batch = services.preview_import("adjustments", buffer.getvalue())
    assert batch.rejected == [] and batch.file_format == "xlsx"
    row = batch.accepted[0]
    assert (row["start_date"], row["end_date"], row["clock_in"], row["credit"],
            row["is_paid"], row["reference"]) == \
        ("2026-01-05", "2026-01-06", "08:30:00", "0.50", True, "12")


def test_xlsx_needs_the_extra(people):
    with mock.patch.dict(sys.modules, {"openpyxl": None}):
        with pytest.raises(DependencyMissing):
            services.import_template("adjustments", "xlsx")
        assert services.import_template("adjustments", "csv")


# --------------------------------------------------------------------------- error report


def test_error_report_can_be_corrected_and_uploaded(people):
    batch = preview("007,2026-01-05,,party,,,,,,=1+1", "E-2,2026-01-05,,sick")
    content, _ = services.import_errors(batch)
    text = content.decode("utf-8-sig")
    assert "adjustment_type: unknown type 'party'" in text and "'=1+1" in text
    assert "E-2" not in text
    fixed = services.preview_import("adjustments", text.replace(",party,", ",sick,").encode())
    assert fixed.accepted[0]["reason"] == "=1+1" and fixed.rejected == []
    pytest.importorskip("openpyxl")
    workbook, _ = services.import_errors(batch, "xlsx")
    assert len(services.preview_import("adjustments", workbook).rejected) == 1


# --------------------------------------------------------------------------- commit


def test_commit_creates_pending_adjustments_only(people, admin_user, fpa):
    batch = preview("007,2026-01-05,2026-01-06,sick,,,,,yes,Flu,MED-1",
                    "E-2,2026-01-05,,other,present,0.5,08:30,17:00", "bad,2026-01-05,,sick")
    created = services.commit_import(batch, by=admin_user)  # may approve, still does not
    assert len(created) == 2 and batch.status == "committed"
    first, second = AttendanceAdjustment.objects.order_by("id")
    assert {first.status, second.status} == {"pending"}
    assert (first.source, first.import_batch, first.requested_by) == \
        ("import", batch, admin_user)
    assert (first.reference, first.is_paid, first.end_date) == ("MED-1", True, date(2026, 1, 6))
    assert (second.credit, second.clock_in) == (Decimal("0.50"), time(8, 30))
    assert not AttendanceDay.objects.exists()
    with pytest.raises(NotAllowed) as error:
        services.commit_import(batch)
    assert error.value.code == "invalid_transition"
    assert AttendanceAdjustment.objects.count() == 2


def test_manual_punch_file(people):
    header = ",".join(COLUMNS["manual_punches"])
    batch = services.preview_import("manual_punches", sheet(
        "007,2026-01-05,09:00,17:00,Device down", "E-2,2026-01-05,,,nothing",
        marker="#fpa-template,manual_punches,1", header=header))
    assert codes(batch) == {4: [("clock_in", "required")]}
    adjustment = services.commit_import(batch)[0]
    assert adjustment.adjustment_type == "manual_correction" and not Punch.objects.exists()
    services.approve(adjustment, force=True)
    result = AttendanceDay.objects.get()
    assert (result.status, result.worked_minutes, result.punch_count) == ("present", 480, 0)
    assert not Punch.objects.exists()


def test_commit_is_all_or_nothing(people):
    batch = preview("007,2026-01-05,,sick", "E-2,2026-01-05,,sick", "E-3,2026-01-05,,sick")
    services.create_adjustment(people[1], start_date="2026-01-05", adjustment_type="training")
    services.delete_enrollee(people[2])
    with pytest.raises(NotAllowed) as error:
        services.commit_import(batch)
    assert error.value.code == "import_outdated"
    assert [(r["row"], r["code"]) for r in error.value.details["rows"]] == \
        [(4, "overlap"), (5, "unknown_employee")]
    assert AttendanceAdjustment.objects.count() == 1
    batch.refresh_from_db()
    assert batch.status == "preview"


def test_commit_after_the_period_was_locked(people):
    batch = preview("007,2026-01-05,,sick")
    services.lock_period(date(2026, 1, 1), date(2026, 1, 31))
    with pytest.raises(NotAllowed) as error:
        services.commit_import(batch)
    assert error.value.details["rows"][0]["code"] == "period_locked"


def test_discard(people):
    batch = services.discard_import(preview("007,2026-01-05,,sick"))
    assert batch.status == "discarded" and batch.accepted == []
    for func in (services.commit_import, services.discard_import):
        with pytest.raises(NotAllowed):
            func(batch)
    with pytest.raises(NotAllowed) as error:
        services.commit_import(preview("bad,2026-01-05,,sick"))
    assert error.value.code == "nothing_to_import"


# --------------------------------------------------------------------------- API


def upload(client, content, kind="adjustments"):
    return client.post(API, {"kind": kind, "file": SimpleUploadedFile("may.csv", content)},
                       format="multipart")


def test_api(api, people, staff_user, fpa):
    staff = APIClient()
    staff.force_authenticate(staff_user)
    assert staff.get(f"{API}template/").status_code == 403
    assert upload(staff, sheet("007,2026-01-05,,sick")).status_code == 403
    template = api.get(f"{API}template/", {"kind": "manual_punches"})
    assert template.status_code == 200 and b"#fpa-template,manual_punches,1" in template.content
    assert "manual_punches-template.csv" in template["Content-Disposition"]
    assert api.get(f"{API}template/", {"output": "doc"}).status_code == 400
    response = upload(api, sheet("007,2026-01-05,,sick", "bad,2026-01-05,,sick"))
    assert response.status_code == 201, response.content
    batch = response.json()
    assert (batch["accepted_count"], batch["rejected_count"], batch["filename"]) == \
        (1, 1, "may.csv")
    assert batch["rejected"][0]["errors"][0]["code"] == "unknown_employee"
    listed = api.get(API).json()["results"][0]
    assert listed["accepted_count"] == 1 and "accepted" not in listed
    url = f"{API}{batch['id']}/"
    assert b"no enrolled employee" in api.get(f"{url}errors/").content
    assert api.post(f"{url}commit/").json() == {"created": 1, "status": "pending"}
    assert api.post(f"{url}commit/", {}, format="json").status_code == 409
    other = upload(api, sheet("E-2,2026-01-05,,sick")).json()
    assert api.post(f"{API}{other['id']}/discard/").json()["status"] == "discarded"
    outdated = upload(api, sheet("007,1", marker="#fpa-template,adjustments,0"))
    assert outdated.json()["error"]["code"] == "outdated_template"
    fpa(IMPORT_MAX_BYTES=10)
    assert upload(api, sheet("007,2026-01-05,,sick")).status_code == 400
