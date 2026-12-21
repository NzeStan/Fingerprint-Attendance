from __future__ import annotations

from django.contrib import admin

from .models import Company, CompanyDevice, Employee, Leave, WebhookEvent

admin.site.register(Company, list_display=("code", "name"), filter_horizontal=("staff",))
admin.site.register(CompanyDevice, list_display=("serial_number", "company"))
admin.site.register(Leave, list_display=("employee", "kind", "start", "end", "paid"))
admin.site.register(Employee, list_display=("staff_id", "company", "badge_number", "first_name",
                                            "last_name", "department"))
admin.site.register(WebhookEvent, list_display=("received_at", "event", "delivery_id"))
