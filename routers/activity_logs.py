import logging
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from core.database import get_supabase
from core.dependencies import require_admin
from services.audit_service import AUDIT_OPERATIONS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/activity-logs", tags=["Activity logs"])


@router.get("")
def list_activity_logs(
    current_user: Annotated[dict, Depends(require_admin)],
    username: str = Query("", max_length=100),
    actor_id: str = Query("", max_length=128),
    action: str = Query("", max_length=100),
    role: str = Query("", max_length=50),
    outcome: Literal["success", "denied", "failure"] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    page: int = Query(1, ge=1, le=10000),
    page_size: int = Query(25, ge=1, le=100),
):
    def utc(value):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if start and end and utc(start) > utc(end):
        raise HTTPException(422, "Start must be before end.")
    operation_filters = {"add", "update", "delete", "login", "logout"}
    names = [name for name, operation in AUDIT_OPERATIONS.items()
             if action.strip().lower() not in operation_filters or operation == action.strip().lower()]
    query = get_supabase().table("activity_logs").select("*", count="exact").in_("action", names)
    for column, value in (("actor_id", actor_id), ("actor_role", role), ("outcome", outcome)):
        if value:
            query = query.eq(column, value)
    for column, value in (("actor_username", username), ("action", action)):
        if value.strip() and not (column == "action" and value.strip().lower() in operation_filters):
            escaped = value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query = query.ilike(column, f"*{escaped}*")
    if start:
        query = query.gte("occurred_at", utc(start).isoformat())
    if end:
        query = query.lte("occurred_at", utc(end).isoformat())
    offset = (page - 1) * page_size
    try:
        result = query.order("occurred_at", desc=True).order("id", desc=True).range(offset, offset + page_size - 1).execute()
    except Exception as exc:
        code = str(getattr(exc, "code", "unknown"))
        logger.error("ACTIVITY_LOG_QUERY_FAILED type=%s code=%s", type(exc).__name__, code)
        if code in {"42P01", "PGRST205"}:
            detail = "The activity log table is missing. Apply the activity log migration to this backend's Supabase project."
        elif code == "42501":
            detail = "Activity log access was denied. Check the backend service-role key and table permissions."
        else:
            detail = "Could not load activity logs from the database. Please retry; if it continues, check the backend log for ACTIVITY_LOG_QUERY_FAILED."
        raise HTTPException(503, detail) from None
    return {"success": True, "items": [{**row, "operation": AUDIT_OPERATIONS.get(row.get("action"))} for row in (result.data or [])], "total": result.count or 0, "page": page, "page_size": page_size}
