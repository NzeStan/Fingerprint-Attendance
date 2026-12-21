# Example project

Shows `django-fingerprint-attendance` with:

- a custom employee model (`hr.Employee`, badge number used as device PIN)
- Celery (task backend and beat schedule), `config/celery.py`
- Channels realtime (`config/asgi.py`, WebSocket at `/ws/fingerprint-attendance/events/`)
- a custom attendance processor adding an `overtime` status (`hr/processing.py`)
- two companies kept apart with `OWNER_RESOLVER` (`hr/owners.py`)
- approved leave through `ABSENCE_PROVIDER`, and an `APPROVAL_BACKEND` that does not let people
  approve their own requests (`hr/attendance.py`)
- a policy, an approved correction and a locked week (`seed_demo`)
- a hook and a signed webhook receiver (`hr/hooks.py`, `hr/views.py`)
- Nigerian public holidays from the `holidays` library, overridable in the admin

```bash
pip install -e "..[all]" daphne
cd example_project
python manage.py migrate
python manage.py createsuperuser
python manage.py seed_demo        # optional: two companies with a week of attendance
CELERY_EAGER=1 python manage.py runserver 0.0.0.0:8000     # tasks run inline
# or: celery -A config worker -B -l info   (with CELERY_EAGER=0 and Redis running)
```

Point a device's ADMS server at `http://<this-host>:8000`, list its serial
number under *Company devices* in `/admin/` (unlisted devices stay pending), approve it, add
employees with a company, enroll them (`/api/docs/` has the full API), and watch punches arrive.

Try it without hardware using the simulator:

```python
python manage.py shell
>>> from django.test import Client
>>> from fingerprint_attendance.testing import ADMSDeviceSimulator
>>> sim = ADMSDeviceSimulator(Client(SERVER_NAME="localhost"), serial="DEMO1")
>>> sim.handshake()
```

To receive the package's webhooks locally, create a webhook endpoint pointing to
`http://localhost:8000/hooks/attendance/` and set its owner key to a company code (an endpoint
without one receives nothing).
