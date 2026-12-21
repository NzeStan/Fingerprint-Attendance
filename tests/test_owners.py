"""Owner scoping: nothing of one owner reaches another, and nothing changes when it is off."""

from __future__ import annotations

import io
from datetime import date, datetime, timedelta
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from rest_framework.test import APIClient

from fingerprint_attendance import owners, services
from fingerprint_attendance.constants import DeviceStatus
from fingerprint_attendance.exceptions import InvalidInput, NotAllowed
from fingerprint_attendance.models import (
    AttendanceDay,
    AuditLog,
    Device,
    DeviceCommand,
    DeviceEnrolleeSync,
    DeviceGroup,
    Enrollee,
    Holiday,
    Punch,
    ShiftAssignment,
    WebhookDelivery,
    WebhookEndpoint,
    WorkSchedule,
)
from fingerprint_attendance.utils.timeutils import now
from tests.conftest import local
from tests.testapp import owners as test_owners

pytestmark = pytest.mark.django_db
API = "/api/fingerprint/v1/"
RESOLVER = "tests.testapp.owners.PrefixResolver"


@pytest.fixture(autouse=True)
def _reset():
    test_owners.DEVICES.clear()


@pytest.fixture
def scoped(fpa):
    fpa(OWNER_RESOLVER=RESOLVER)


@pytest.fixture
def world(scoped, make_enrollee, make_device):
    """The same PIN and group name in both companies."""
    result = {}
    for key in ("acme", "zeta"):
        group = DeviceGroup.objects.create(name="HQ", owner_key=key)
        device = make_device(f"{key}-D1")
        person = make_enrollee(staff_number=f"{key}-1", name=f"{key} person", groups=[group])
        services.store_template(person, 6, "10", f"template of {key}".encode(), source="import")
        result[key] = (person, device, group)
    return result


@pytest.fixture
def client_for(django_user_model):
    def factory(username):
        user = django_user_model.objects.filter(username=username).first() or \
            django_user_model.objects.create_superuser(username, f"{username}@example.com", "pw")
        client = APIClient()
        client.force_authenticate(user)
        return client

    return factory


def rows(response):
    assert response.status_code == 200, response.content
    body = response.json()
    return body["results"] if isinstance(body, dict) and "results" in body else body


# --------------------------------------------------------------------------- off


def test_off_changes_nothing(make_enrollee, make_device, api, fpa):
    e, d = make_enrollee(), make_device()
    assert e.owner_key is None and d.owner_key is None and not owners.enabled()
    body = api.get(f"{API}devices/{d.uuid}/").json()
    assert "owner_key" not in body
    with mock.patch("fingerprint_attendance.events._queue_webhooks") as hooks:
        fpa(WEBHOOKS_ENABLED=True)
        services.create_manual_punch(e, datetime(2026, 1, 5, 8))
    assert all("owner_key" not in call.args[1] for call in hooks.call_args_list
               if call.args[0] == "punch_received")
    with pytest.raises(InvalidInput):
        services.create_enrollee(
            type(e.employee).objects.create(staff_number="x", full_name="x"),
            device_pin=e.device_pin)
    assert owners.same_owner(e, d) and owners.request_owner(None) is owners.ALL_OWNERS
    with pytest.raises(NotAllowed):
        services.assign_owner_keys()
    with pytest.raises(CommandError):
        call_command("fpa_sync_owners")


# --------------------------------------------------------------------------- identity


def test_pins_are_per_owner(world):
    acme, zeta = world["acme"][0], world["zeta"][0]
    assert acme.device_pin == zeta.device_pin == "1"
    assert (acme.owner_key, zeta.owner_key) == ("acme", "zeta")
    services.delete_enrollee(acme)
    again = services.create_enrollee(acme.employee)
    assert again.device_pin == "2"  # retired for acme only
    with pytest.raises(InvalidInput):
        services.update_enrollee(again, device_pin="1")


def test_unknown_owner_is_refused(scoped, make_employee):
    with pytest.raises(InvalidInput) as error:
        services.create_enrollee(make_employee(staff_number="nobody-1"))
    assert error.value.code == "owner_unresolved"


def test_groups_of_another_owner_are_refused(world, make_employee):
    with pytest.raises(InvalidInput):
        services.update_enrollee(world["acme"][0], groups=[world["zeta"][2]])
    with pytest.raises(InvalidInput):
        services.create_enrollee(make_employee(staff_number="acme-9"),
                                 groups=[world["zeta"][2]])


# --------------------------------------------------------------------------- devices


def test_punches_match_people_of_the_device_owner(world, simulator):
    sim = simulator("zeta-SIM")
    sim.punch("1", local(2026, 1, 5, 8))
    punch = Punch.objects.get()
    assert punch.enrollee == world["zeta"][0] and punch.owner_key == "zeta"
    assert AttendanceDay.objects.get().owner_key == "zeta"


def test_templates_and_deletes_stay_with_the_owner(world):
    acme, zeta = world["acme"][0], world["zeta"][0]
    for command in DeviceCommand.objects.filter(enrollee__isnull=False):
        assert command.device.owner_key == command.enrollee.owner_key
    assert DeviceCommand.objects.filter(command_type="add_template").count() == 2
    DeviceCommand.objects.all().delete()
    services.withdraw_consent(acme)
    assert {c.device.owner_key for c in DeviceCommand.objects.all()} == {"acme"}
    # even when asked explicitly
    assert services.sync_enrollee(zeta, devices=[world["acme"][1]], force=True)["queued"] == 0
    with pytest.raises(InvalidInput):
        services.start_enrollment_session(zeta, device=world["acme"][1], fingers=[6])
    with pytest.raises(InvalidInput):
        services.create_manual_punch(zeta, datetime(2026, 1, 5, 8), device=world["acme"][1])


def test_template_is_never_rendered_for_another_owner(world):
    from fingerprint_attendance.services.commands import fetch_commands

    template = world["zeta"][0].templates.get()
    services.queue_command(world["acme"][1], "add_template",
                           {"template_id": template.pk, "pin": "1"}, correlation_id="leak")
    fetch_commands(world["acme"][1], limit=50)
    leak = DeviceCommand.objects.get(correlation_id="leak")
    assert leak.status == "cancelled" and "different owners" in leak.error


def test_unknown_device_stays_pending(scoped, simulator, fpa):
    fpa(OWNER_RESOLVER=RESOLVER, ADMS_REQUIRE_DEVICE_APPROVAL=False)
    sim = simulator("STRANGER", approve=False)
    device = Device.objects.get(serial_number="STRANGER")
    assert device.status == DeviceStatus.PENDING_APPROVAL and device.owner_key is None
    sim.punch("1", local(2026, 1, 5, 8))
    assert not Punch.objects.exists()  # refused, so the device keeps it
    with pytest.raises(NotAllowed) as error:
        services.approve_device(device)
    assert error.value.code == "owner_unresolved"
    # the host learns who owns it: the next contact claims and activates it
    test_owners.DEVICES["STRANGER"] = "acme"
    sim.handshake()
    device.refresh_from_db()
    assert device.owner_key == "acme" and device.status == DeviceStatus.ACTIVE


def test_active_device_without_owner_goes_back_to_pending(make_device, simulator, fpa):
    make_device("OLD")
    fpa(OWNER_RESOLVER=RESOLVER)
    simulator("OLD", approve=False)
    assert Device.objects.get().status == DeviceStatus.PENDING_APPROVAL


def test_claiming_a_device_adopts_its_punches(world, simulator, fpa):
    fpa(OWNER_RESOLVER=RESOLVER, ADMS_ACCEPT_FROM_PENDING_DEVICES=True)
    sim = simulator("NEW", approve=False)
    sim.punch("1", local(2026, 1, 5, 8))
    punch = Punch.objects.get()
    assert punch.owner_key is None and punch.enrollee is None
    test_owners.DEVICES["NEW"] = "zeta"
    services.approve_device(Device.objects.get(serial_number="NEW"))
    punch.refresh_from_db()
    assert punch.owner_key == "zeta" and punch.enrollee == world["zeta"][0]


def test_device_moves_to_another_owner(world, simulator):
    acme, _, group = world["acme"]
    zeta = world["zeta"][0]
    test_owners.DEVICES["MOVED"] = "acme"
    sim = simulator("MOVED")
    device = Device.objects.get(serial_number="MOVED")
    device.groups.add(group)
    DeviceEnrolleeSync.objects.filter(device=device, enrollee=acme).update(
        user_synced=True, status="synced")
    test_owners.DEVICES["MOVED"] = "zeta"
    sim.handshake()
    device.refresh_from_db()
    assert device.owner_key == "zeta" and device.status == DeviceStatus.PENDING_APPROVAL
    assert not device.groups.exists()
    services.approve_device(device)
    waiting = list(DeviceCommand.objects.filter(device=device, status="pending").order_by("id"))
    assert waiting[0].command_type == "delete_user" and waiting[0].enrollee == acme
    assert [c.enrollee for c in waiting if c.command_type.startswith("add_")] == [zeta, zeta]
    assert len([c for c in waiting if c.command_type == "delete_user"]) == 1
    # an old record still on the device belongs to nobody, a new one to the new owner
    sim.punch("1", (now() - timedelta(days=30)).replace(tzinfo=None, microsecond=0))
    old = Punch.objects.get()
    assert old.owner_key is None and old.enrollee is None
    sim.punch("1", (now() + timedelta(hours=2)).replace(tzinfo=None, microsecond=0))
    assert Punch.objects.exclude(pk=old.pk).get().enrollee == zeta


def test_pull_sync_keeps_to_the_owner(world, make_device, fpa):
    from fingerprint_attendance.pull.service import sync_device

    with pytest.raises(NotAllowed):
        sync_device(make_device("LOST"), adapter=mock.MagicMock())


# --------------------------------------------------------------------------- API


def test_api_lists_and_objects_are_scoped(world, client_for, fpa):
    fpa(OWNER_RESOLVER=RESOLVER, WEBHOOKS_ENABLED=True, SCHEDULE_MODELS_ENABLED=True,
        DEFAULT_SCHEDULE={"start": "09:00", "end": "17:00"})
    for key in ("acme", "zeta"):
        person, device, _group = world[key]
        services.create_manual_punch(person, datetime(2026, 1, 5, 8), device=device)
        schedule = WorkSchedule.objects.create(name="Day", start_time="09:00", end_time="17:00",
                                               owner_key=key)
        ShiftAssignment.objects.create(schedule=schedule, enrollee=person,
                                       start_date=date(2026, 1, 1))
        Holiday.objects.create(date=date(2026, 3, 3), name="Founders", owner_key=key)
        WebhookEndpoint.objects.create(name="hook", url="https://x.test", owner_key=key)
        services.create_agent("desk", algorithm_version="10", owner_key=key)
        services.create_adjustment(person, start_date="2026-02-02", adjustment_type="sick")
        services.create_policy("Std", effective_from=date(2030, 1, 1), owner_key=key)
        services.lock_period(date(2025, 1, 1), date(2025, 1, 31), owner_key=key)
        services.preview_import("adjustments", services.import_template("adjustments")[0]
                                + f"{key}-1,2026-04-01,,sick\r\n".encode(), owner_key=key)
        services.start_enrollment_session(person, device=device, fingers=[6])
    acme, zeta, admin = client_for("acme-hr"), client_for("zeta-hr"), client_for("admin")
    endpoints = ["device-groups", "devices", "enrollees", "consents", "templates",
                 "enrollment-sessions", "enrollment-agents", "commands", "punches",
                 "attendance-days", "attendance-adjustments", "attendance-policies",
                 "attendance-periods", "attendance-imports", "holidays", "work-schedules",
                 "shift-assignments", "webhooks", "webhook-deliveries", "audit-log"]
    for name in endpoints:
        mine = rows(acme.get(f"{API}{name}/"))
        theirs = rows(zeta.get(f"{API}{name}/"))
        everything = rows(admin.get(f"{API}{name}/"))
        assert mine, name
        ids = {str(r["id"]) for r in mine}
        assert not ids & {str(r["id"]) for r in theirs}, name
        assert len(everything) >= min(len(mine) + len(theirs), 20), name
        for row in theirs[:1]:
            assert acme.get(f"{API}{name}/{row['id']}/").status_code == 404, name
    assert acme.get(f"{API}devices/").json()["results"][0]["owner_key"] == "acme"
    health = acme.get(f"{API}health/").json()
    assert health["devices"]["total"] == 1 and health["enrollees"]["active"] == 1
    assert len(health["device_health"]) == 1
    other = world["zeta"][0].uuid
    query = {"from": "2026-01-01", "to": "2026-01-31"}
    assert acme.get(f"{API}calendar/", {"enrollee": other, **query}).status_code == 404
    summary = acme.get(f"{API}attendance-summary/", query).json()["results"]
    assert [r["employee_code"] for r in summary] == ["acme-1"]
    assert acme.get(f"{API}attendance-summary/",
                    {"enrollee": other, **query}).json()["results"] == []
    # someone without an owner sees nothing at all
    stranger = client_for("stranger")
    assert all(rows(stranger.get(f"{API}{name}/")) == [] for name in endpoints)


def test_api_writes_cannot_cross_owners(world, client_for, make_employee):
    acme, zeta = client_for("acme-hr"), world["zeta"]
    other_person, other_device, other_group = (str(o.uuid) for o in zeta)
    refused = [
        ("punches/manual/", {"enrollee": other_person, "punched_at": "2026-01-05T08:00"}),
        ("enrollment-sessions/", {"enrollee": other_person, "device": other_device,
                                  "fingers": [6]}),
        ("attendance-adjustments/", {"enrollee": other_person, "start_date": "2026-01-05",
                                     "adjustment_type": "sick"}),
        ("attendance-adjustments/", {"employee": "zeta-1", "start_date": "2026-01-05",
                                     "adjustment_type": "sick"}),
        ("consents/", {"enrollee": other_person, "version": "v1"}),
        ("consents/withdraw/", {"enrollee": other_person}),
        ("holidays/", {"date": "2026-01-05", "name": "X", "scope": "device_group",
                       "device_group": other_group}),
        ("attendance-days/recompute/", {"start": "2026-01-05", "end": "2026-01-05",
                                        "enrollees": [other_person]}),
        ("enrollees/", {"employee": make_employee(staff_number="zeta-2").staff_number}),
        ("enrollees/", {"employee": make_employee(staff_number="acme-2").staff_number,
                        "groups": [other_group]}),
        ("devices/", {"serial_number": "zeta-D9"}),
    ]
    for path, body in refused:
        response = acme.post(f"{API}{path}", body, format="json")
        assert response.status_code == 400, (path, response.content)
    group = str(world["acme"][2].uuid)
    changed = acme.post(f"{API}device-groups/{group}/add-enrollees/", {"ids": [other_person]},
                        format="json")
    assert changed.json() == {"changed": 0}
    assert Device.objects.count() == 2 and Enrollee.objects.count() == 2


def test_api_sets_the_owner(world, client_for, fpa):
    fpa(OWNER_RESOLVER=RESOLVER, AGENT_CAN_START_SESSIONS=True)
    acme, admin = client_for("acme-hr"), client_for("admin")
    body = {"name": "Annex", "owner_key": "zeta"}  # a scoped caller cannot choose
    assert acme.post(f"{API}device-groups/", body, format="json").json()["owner_key"] == "acme"
    repeated = acme.post(f"{API}device-groups/", {"name": "HQ"}, format="json")
    assert "already exists" in str(repeated.json())
    assert admin.post(f"{API}device-groups/", {"name": "Yard"},
                      format="json").status_code == 400
    made = admin.post(f"{API}device-groups/", {"name": "Yard", "owner_key": "zeta"},
                      format="json")
    assert made.json()["owner_key"] == "zeta"
    created = acme.post(f"{API}devices/", {"serial_number": "SPARE", "groups": [
        str(world["acme"][2].uuid)]}, format="json")
    assert created.status_code == 201 and Device.objects.get(
        serial_number="SPARE").owner_key == "acme"
    agent = acme.post(f"{API}enrollment-agents/", {"name": "a", "algorithm_version": "10"},
                      format="json").json()
    assert agent["owner_key"] == "acme"
    # the agent only finds its own people, by PIN too
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Agent {agent['key']}")
    started = client.post(f"{API}agent/sessions/", {"enrollee": "1"}, format="json")
    assert started.json()["enrollee"]["id"] == str(world["acme"][0].uuid)
    assert client.post(f"{API}agent/sessions/", {"enrollee": str(world["zeta"][0].uuid)},
                       format="json").status_code == 400


def test_punch_import_is_scoped(world, client_for):
    acme = client_for("acme-hr")
    body = {"rows": [{"pin": "1", "punched_at": "2026-01-05T08:00"},
                     {"pin": "1", "punched_at": "2026-01-05T09:00", "device_serial": "zeta-D1"},
                     {"pin": "55", "punched_at": "2026-01-05T08:00"}]}
    result = acme.post(f"{API}punches/import/", body, format="json").json()
    assert result["created"] == 1 and len(result["rejected"]) == 2
    assert Punch.objects.get().enrollee == world["acme"][0]
    everyone = client_for("admin").post(f"{API}punches/import/", {"rows": body["rows"][:1]},
                                        format="json").json()
    assert "device_serial is required" in str(everyone["rejected"])


# --------------------------------------------------------------------------- events


def test_signals_and_webhooks_carry_and_respect_the_owner(world, simulator, fpa):
    from fingerprint_attendance.signals import attendance_computed, punch_received

    fpa(OWNER_RESOLVER=RESOLVER, WEBHOOKS_ENABLED=True)
    for key in ("acme", "zeta", None):
        WebhookEndpoint.objects.create(name=str(key), url="https://x.test", owner_key=key)
    seen = []

    def receiver(payload, event, **kwargs):
        seen.append((event, payload["owner_key"]))

    punch_received.connect(receiver)
    attendance_computed.connect(receiver)
    try:
        with mock.patch("fingerprint_attendance.webhooks.delivery.deliver"):
            simulator("acme-SIM").punch("1", local(2026, 1, 5, 8))
            period = services.lock_period(date(2025, 1, 1), date(2025, 1, 2), owner_key="zeta")
    finally:
        punch_received.disconnect(receiver)
        attendance_computed.disconnect(receiver)
    assert ("punch_received", "acme") in seen and ("attendance_computed", "acme") in seen
    assert {owner for _, owner in seen} == {"acme"}
    deliveries = WebhookDelivery.objects.select_related("endpoint")
    assert deliveries.count() > 3
    assert all(d.endpoint.owner_key == d.payload["owner_key"] for d in deliveries)
    locked = deliveries.get(event="period_locked")
    assert locked.endpoint.owner_key == "zeta" and locked.payload["id"] == str(period.uuid)


def test_batch_events_never_mix_owners(world):
    from fingerprint_attendance.ingestion.candidates import PunchCandidate
    from fingerprint_attendance.signals import punches_received

    batches = []

    def receiver(payload, punches, **kwargs):
        batches.append((payload["owner_key"], {p.owner_key for p in punches}))

    punches_received.connect(receiver)
    try:
        services.ingest_punches([
            PunchCandidate(pin="1", local_time=local(2026, 1, 5, 8), device=world[k][1])
            for k in ("acme", "zeta")])
    finally:
        punches_received.disconnect(receiver)
    assert sorted(batches) == [("acme", {"acme"}), ("zeta", {"zeta"})]


def test_realtime_is_scoped(world, settings, fpa):
    pytest.importorskip("daphne")
    settings.CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    fpa(OWNER_RESOLVER=RESOLVER, REALTIME_BACKEND="channels")
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer
    from channels.testing import WebsocketCommunicator

    from fingerprint_attendance.realtime.backends import get_realtime_backend, owner_group
    from fingerprint_attendance.realtime.consumers import EventsConsumer

    names = get_realtime_backend().group_names("punch_received", {"owner_key": "acme"})
    assert owner_group("acme", "fpa.all") in names and "fpa.all" in names

    async def scenario(username):
        user = type("U", (), {"is_authenticated": True, "is_staff": True,
                              "username": username})()
        socket = WebsocketCommunicator(EventsConsumer.as_asgi(), "/ws/")
        socket.scope["user"] = user
        connected, _ = await socket.connect()
        if not connected:
            return None
        layer = get_channel_layer()
        for owner in ("zeta", "acme"):
            for group in [owner_group(owner, "fpa.all")]:
                await layer.group_send(group, {"type": "fpa.event", "event": "e",
                                               "payload": {"owner_key": owner}})
        got = await socket.receive_json_from()
        quiet = await socket.receive_nothing()
        # asking for the shared group, or for another owner's, does not help
        await socket.send_json_to({"subscribe": ["fpa.all", owner_group("zeta", "fpa.all")]})
        await socket.receive_json_from()
        await layer.group_send("fpa.all", {"type": "fpa.event", "event": "e", "payload": {}})
        await layer.group_send(owner_group("zeta", "fpa.all"),
                               {"type": "fpa.event", "event": "e", "payload": {}})
        quiet = quiet and await socket.receive_nothing()
        await socket.disconnect()
        return got["payload"]["owner_key"], quiet

    assert async_to_sync(scenario)("acme-hr") == ("acme", True)
    assert async_to_sync(scenario)("stranger") is None


def test_calendar_is_per_owner(world):
    Holiday.objects.create(date=date(2026, 1, 5), name="Acme day", owner_key="acme")
    for key in ("acme", "zeta"):
        services.create_manual_punch(world[key][0], datetime(2026, 1, 5, 8))
    types = dict(AttendanceDay.objects.values_list("owner_key", "day_type"))
    assert types == {"acme": "public_holiday", "zeta": "workday"}
    Holiday.objects.all().delete()  # recomputes acme only
    assert AttendanceDay.objects.get(owner_key="acme").day_type == "workday"


def test_weekend_per_owner_and_group(world, fpa):
    from fingerprint_attendance.calendar.providers import get_calendar_provider

    fpa(OWNER_RESOLVER=RESOLVER, WEEKEND_DAYS_BY_GROUP={"acme/HQ": [0], "HQ": [1]})
    monday = date(2026, 1, 5)
    calendar = get_calendar_provider()
    assert calendar.get_day_info(world["acme"][0], monday).day_type == "weekend"
    assert calendar.get_day_info(world["zeta"][0], monday).day_type == "workday"


# --------------------------------------------------------------------------- turning it on


def test_assign_owner_keys(make_enrollee, make_device, fpa, capsys):
    from fingerprint_attendance.checks import check_owner_keys

    group = DeviceGroup.objects.create(name="HQ")
    shared = DeviceGroup.objects.create(name="Shared")
    acme = make_enrollee(staff_number="acme-1", groups=[group, shared])
    make_enrollee(staff_number="zeta-1", groups=[shared])
    services.create_manual_punch(acme, datetime(2026, 1, 5, 8), device=make_device("acme-D"))
    Holiday.objects.create(date=date(2026, 5, 1), name="May", scope="enrollee", enrollee=acme)
    fpa(OWNER_RESOLVER=RESOLVER)
    warning = check_owner_keys(databases=["default"])
    assert warning[0].id == "fpa.W005" and check_owner_keys() == []
    out = io.StringIO()
    call_command("fpa_sync_owners", stdout=out)
    assert "DeviceGroup: 1 without an owner" in out.getvalue()
    for model in (Punch, AttendanceDay, Holiday, Device):
        assert model.objects.get().owner_key == "acme"
    assert DeviceGroup.objects.get(name="HQ").owner_key == "acme"
    DeviceGroup.objects.filter(name="Shared").update(owner_key="zeta")
    out = io.StringIO()
    call_command("fpa_sync_owners", stdout=out)
    assert "every row has an owner" in out.getvalue()
    assert check_owner_keys(databases=["default"]) == []


def test_admin_is_scoped(world, client, client_for, django_user_model):
    client_for("acme-hr"), client_for("admin")
    client.force_login(django_user_model.objects.get(username="acme-hr"))
    base = "/admin/fingerprint_attendance/"
    page = client.get(f"{base}device/").content.decode()
    assert "acme-D1" in page and "zeta-D1" not in page
    other = world["zeta"][1]
    assert client.get(f"{base}device/{other.pk}/change/").status_code == 302
    form = client.get(f"{base}devicegroup/add/").content.decode()
    assert "owner_key" not in form
    client.post(f"{base}devicegroup/add/", {"name": "New", "description": "", "timezone": "",
                                            "metadata": "{}"})
    assert DeviceGroup.objects.get(name="New").owner_key == "acme"
    change = client.get(f"{base}device/{world['acme'][1].pk}/change/").content.decode()
    assert change.count("<option") < 12 and "HQ" in change
    client.force_login(django_user_model.objects.get(username="admin"))
    assert "owner_key" in client.get(f"{base}devicegroup/add/").content.decode()
    assert "zeta-D1" in client.get(f"{base}device/").content.decode()


def test_resolver_contract(scoped, make_employee):
    from django.core.exceptions import ImproperlyConfigured

    with mock.patch.object(test_owners.PrefixResolver, "for_device", return_value="x" * 65), \
            pytest.raises(ImproperlyConfigured):
        owners.device_owner("a")
    with mock.patch.object(test_owners.PrefixResolver, "for_device",
                           return_value=owners.ALL_OWNERS), pytest.raises(ImproperlyConfigured):
        owners.device_owner("a")
    with pytest.raises(InvalidInput):
        owners.required_owner(None)
    with pytest.raises(ImproperlyConfigured):
        owners.scope(type(make_employee()).objects.all(), "acme")
    assert repr(owners.ALL_OWNERS) == "ALL_OWNERS"
    base = owners.BaseOwnerResolver()
    assert base.for_device("a") is None
    for method in (base.for_enrollee, base.for_request):
        with pytest.raises(NotImplementedError):
            method(None)


def test_audit_log_has_the_owner(world):
    services.deactivate_enrollee(world["acme"][0])
    assert AuditLog.objects.filter(action="enrollee.create", owner_key="acme").count() == 1
    assert not AuditLog.objects.filter(object_type="fingerprint_attendance.enrollee",
                                       owner_key__isnull=True).exists()
