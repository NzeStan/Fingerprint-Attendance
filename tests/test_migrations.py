"""0.1.0 -> 0.2.0 and back, with data."""

from __future__ import annotations

import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor

APP = "fingerprint_attendance"
OLD, NEW = [(APP, "0001_initial")], [(APP, "0002_owners_policies_adjustments")]

pytestmark = pytest.mark.django_db(transaction=True)


def migrate(target):
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return executor.loader.project_state(target).apps


@pytest.fixture(autouse=True)
def _restore(db):
    yield
    migrate(NEW)


def test_upgrade_keeps_data_and_can_be_reversed(make_employee):
    first, second = make_employee(), make_employee()
    old = migrate(OLD)
    enrollee = old.get_model(APP, "Enrollee").objects.create(employee_id=first.pk,
                                                             device_pin="1")
    old.get_model(APP, "AttendanceDay").objects.create(
        enrollee=enrollee, work_date="2026-01-05", status="present")
    new = migrate(NEW)
    Enrollee = new.get_model(APP, "Enrollee")
    kept = Enrollee.objects.get()
    assert kept.device_pin == "1" and kept.owner_key is None
    assert new.get_model(APP, "AttendanceDay").objects.get().credit is None
    # PINs that only 0.2.0 allows stop the way back, with a message that says why
    Enrollee.objects.filter(pk=kept.pk).update(owner_key="a")
    twin = Enrollee.objects.create(employee_id=second.pk, device_pin="1", owner_key="b")
    with pytest.raises(IrreversibleError, match="device_pin must be unique"):
        migrate(OLD)
    Enrollee.objects.filter(pk=twin.pk).delete()
    back = migrate(OLD)
    assert back.get_model(APP, "Enrollee").objects.get().device_pin == "1"
    assert back.get_model(APP, "AttendanceDay").objects.get().status == "present"


def test_unowned_names_stay_unique(make_enrollee):
    from django.db import IntegrityError

    from fingerprint_attendance.models import DeviceGroup

    DeviceGroup.objects.create(name="HQ")
    DeviceGroup.objects.create(name="HQ", owner_key="a")
    with pytest.raises(IntegrityError):
        DeviceGroup.objects.create(name="HQ")
