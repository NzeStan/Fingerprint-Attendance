"""Who may decide attendance adjustments (``APPROVAL_BACKEND``).

To use your own workflow, subclass :class:`BaseApprovalBackend`: start the workflow in
``submitted()``, and call ``services.approve()`` / ``services.reject()`` when it ends::

    class WorkflowBackend(PermissionApprovalBackend):
        def submitted(self, adjustment):
            start_my_workflow(reference=str(adjustment.uuid))

        def can_approve(self, adjustment, by):
            return my_workflow_allows(adjustment, by)
"""

from __future__ import annotations

from typing import Any

from .conf import settings

PERMISSION = "fingerprint_attendance.{}_attendanceadjustment"


class BaseApprovalBackend:
    def submitted(self, adjustment: Any) -> None:
        """Called after a new pending adjustment is saved (also for imported ones)."""

    def can_approve(self, adjustment: Any, by: Any) -> bool:
        raise NotImplementedError

    def can_reject(self, adjustment: Any, by: Any) -> bool:
        return self.can_approve(adjustment, by)

    def can_cancel(self, adjustment: Any, by: Any) -> bool:
        return self.can_approve(adjustment, by)


class PermissionApprovalBackend(BaseApprovalBackend):
    """Django model permissions ``approve_``, ``reject_`` and ``cancel_attendanceadjustment``.
    People may also cancel their own request while it is pending."""

    def _has(self, action: str, by: Any) -> bool:
        has_perm = getattr(by, "has_perm", None)
        return bool(callable(has_perm) and has_perm(PERMISSION.format(action)))

    def can_approve(self, adjustment: Any, by: Any) -> bool:
        return self._has("approve", by)

    def can_reject(self, adjustment: Any, by: Any) -> bool:
        return self._has("reject", by)

    def can_cancel(self, adjustment: Any, by: Any) -> bool:
        own = (adjustment.status == "pending" and adjustment.requested_by_id is not None
               and getattr(by, "is_authenticated", False)
               and adjustment.requested_by_id == getattr(by, "pk", None))
        return bool(own) or self._has("cancel", by)


def get_approval_backend() -> Any:
    obj = settings.import_("APPROVAL_BACKEND")
    return obj() if isinstance(obj, type) else obj
