import logging
from typing import Annotated
from pydantic import BaseModel

from fastapi import APIRouter, Depends, HTTPException, Query

from core.database import get_supabase
from core.dependencies import get_current_user, get_optional_user, require_staff
from models.notification import NotificationCreate
from services.push_service import (
    get_vapid_public_key,
    get_active_subscriptions,
    save_push_subscription,
    remove_push_subscription,
    broadcast_push_notification,
)
from services.notification_service import (
    mark_notification_read,
    mark_all_notifications_read,
    enrich_notifications_with_read_status,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/notifications", tags=["Notifications"])


class PushSubscriptionRequest(BaseModel):
    subscription: dict
    user_id: str | None = None
    barangay: str | None = None


class PushUnsubscribeRequest(BaseModel):
    endpoint: str


@router.get("/vapid-public-key")
async def get_vapid_key():
    """Retrieve VAPID public key for frontend push subscription."""
    return {"success": True, "publicKey": get_vapid_public_key()}


@router.post("/subscribe")
async def subscribe_device(body: PushSubscriptionRequest, current_user: Annotated[dict, Depends(get_current_user)]):
    """Save a resident's push subscription token."""
    saved = save_push_subscription(
        subscription=body.subscription,
        user_id=current_user["id"],
        barangay=current_user.get("barangay"),
    )
    if not saved:
        raise HTTPException(status_code=400, detail="Invalid subscription or unable to save device registration")
    return {"success": True, "message": "Device successfully registered for push alerts"}


@router.post("/unsubscribe")
async def unsubscribe_device(body: PushUnsubscribeRequest, current_user: Annotated[dict, Depends(get_current_user)]):
    """Remove a resident's push subscription token."""
    if not any(s.get("endpoint") == body.endpoint and s.get("user_id") == current_user["id"] for s in get_active_subscriptions()):
        raise HTTPException(status_code=404, detail="Device subscription not found")
    remove_push_subscription(body.endpoint)
    return {"success": True, "message": "Device unsubscribed from push alerts"}


@router.post("/test-push")
async def send_test_push(
    current_user: Annotated[dict, Depends(get_current_user)],
):
    """Send a test only to devices registered to the authenticated user."""
    res = await broadcast_push_notification(
        title="🔔 WaterWatch Alert Test",
        message="Your device is successfully connected to Maasin City real-time water safety alerts!",
        user_id=current_user["id"],
        url="/portal/notifications",
        tag="test-push-notification",
    )
    return {"success": res["sent"] > 0, "message": f"Push service accepted {res['sent']} test notification(s); {res['failed']} failed.", "details": res}


def notification_visible_to(row, user):
    target = row.get("target_user_id")
    if target:
        return bool(user and str(target) == str(user.get("id")))
    if row.get("type") == "report_status":
        return False
    # If the current user created this broadcast notification, they can always view it in their feed
    if user and row.get("created_by") and str(row.get("created_by")) == str(user.get("id")):
        return True
    roles = row.get("target_roles") or []
    if not roles or (user is not None and user.get("role") in roles):
        return True
    # Staff and barangay officials can view public advisories issued to residents
    if user and user.get("role") in ("admin", "barangay_official", "sanitization_inspector", "city_health_officer"):
        if "resident" in roles and row.get("type") in ("warning", "critical", "info", "safe"):
            return True
    return False


def _visible_notifications(current_user, barangay=None):
    """Use the same paginated scope for the list, badge, and mark-all action."""
    sb = get_supabase()
    rows = []
    offset = 0
    while True:
        query = sb.table("notifications").select("*").order("created_at", desc=True).order("id")
        if current_user and current_user.get("role") in ("barangay_official", "resident") and current_user.get("barangay"):
            query = query.or_(f"barangay.eq.{current_user['barangay']},barangay.is.null")
        elif barangay:
            query = query.or_(f"barangay.eq.{barangay},barangay.is.null")
        page = query.range(offset, offset + 499).execute().data or []
        rows.extend(page)
        if len(page) < 500:
            # Legacy report-status broadcasts were not addressed to their owner.
            # Hide them rather than exposing another resident's outcome.
            return [row for row in rows if notification_visible_to(row, current_user)]
        offset += 500


def _visible_notifications_page(current_user, barangay=None, page: int = 1, limit: int = 10):
    """Fetch only enough rows to serve a single page plus 1 lookahead item for has_next."""
    sb = get_supabase()
    start = (page - 1) * limit
    needed = start + limit + 1
    chunk_size = max(limit * 3, 30)
    visible = []
    offset = 0

    while len(visible) < needed:
        query = sb.table("notifications").select("*").order("created_at", desc=True).order("id")
        if current_user and current_user.get("role") in ("barangay_official", "resident") and current_user.get("barangay"):
            query = query.or_(f"barangay.eq.{current_user['barangay']},barangay.is.null")
        elif barangay:
            query = query.or_(f"barangay.eq.{barangay},barangay.is.null")
        chunk = query.range(offset, offset + chunk_size - 1).execute().data or []
        for row in chunk:
            if notification_visible_to(row, current_user):
                visible.append(row)
                if len(visible) >= needed:
                    break
        if len(chunk) < chunk_size:
            break
        offset += chunk_size

    page_rows = visible[start : start + limit]
    has_next = len(visible) > start + limit
    return page_rows, has_next


def _enrich_page_read_status(rows, user_id):
    if not rows:
        return []
    if not user_id:
        return [dict(r, is_read=False) for r in rows]
    ids = [str(r["id"]) for r in rows if r.get("id") is not None]
    read_ids = set()
    if ids:
        try:
            sb = get_supabase()
            res = (
                sb.table("notification_reads")
                .select("notification_id")
                .eq("user_id", user_id)
                .in_("notification_id", ids)
                .execute()
                .data
                or []
            )
            read_ids = {str(item["notification_id"]) for item in res}
        except Exception:
            logger.exception("Could not load page notification read status")
    return [dict(r, is_read=str(r.get("id")) in read_ids) for r in rows]


@router.get("", include_in_schema=False)
@router.get("/")
async def list_notifications(
    barangay: str | None = None,
    page: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    current_user: Annotated[dict | None, Depends(get_optional_user)] = None,
):
    """Get notifications for the current user based on their role and barangay, enriched with persistent read status."""
    user_id = current_user.get("id") if current_user else None

    if page is not None or limit is not None:
        effective_page = page or 1
        effective_limit = limit or 10
        page_rows, has_next = _visible_notifications_page(
            current_user, barangay, page=effective_page, limit=effective_limit
        )
        enriched_page = _enrich_page_read_status(page_rows, user_id)
        return {
            "success": True,
            "data": enriched_page,
            "page": effective_page,
            "limit": effective_limit,
            "has_next": has_next,
            "has_prev": effective_page > 1,
        }

    raw_data = _visible_notifications(current_user, barangay)
    enriched = enrich_notifications_with_read_status(raw_data, user_id)
    total_count = len(enriched)
    unread_count = sum(1 for n in enriched if not n.get("is_read"))

    return {
        "success": True,
        "data": enriched,
        "unread_count": unread_count,
        "total_count": total_count,
    }


@router.get("/unread-count", include_in_schema=False)
@router.get("/unread-count/")
async def get_unread_count(
    barangay: str | None = None,
    current_user: Annotated[dict | None, Depends(get_optional_user)] = None,
):
    """Retrieve exact unread notification count for synchronization across mobile and web headers."""
    if not current_user:
        return {"success": True, "unread_count": 0}

    enriched = enrich_notifications_with_read_status(_visible_notifications(current_user, barangay), current_user["id"])
    unread_count = sum(1 for n in enriched if not n.get("is_read"))
    return {"success": True, "unread_count": unread_count}


@router.post("", include_in_schema=False)
@router.post("/")
async def create_notification(
    body: NotificationCreate,
    current_user: Annotated[dict, Depends(require_staff)] # Admin, Inspector, Brgy Official
):
    """Create a new notification and automatically dispatch Web Push to residents."""
    # Enforce manuscript rules: Barangay Officials can only notify their own barangay's residents or send critical escalations to officials
    if current_user["role"] == "barangay_official":
        if body.barangay and body.barangay != current_user.get("barangay"):
             raise HTTPException(status_code=403, detail="You can only send notifications to your own barangay.")
        if body.target_roles and "resident" not in body.target_roles and len(body.target_roles) > 0 and body.type != "critical":
             raise HTTPException(status_code=403, detail="Barangay officials primarily notify residents unless submitting a critical escalation.")


    sb = get_supabase()
    
    new_notif = {
        "title": body.title.strip(),
        "message": body.message,
        "type": body.type,
        "barangay": body.barangay,
        "target_roles": body.target_roles,
        "created_by": current_user["id"]
    }

    result = sb.table("notifications").insert(new_notif).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create notification")

    created_record = result.data[0]

    # Strictly restrict Web Push notifications to "critical" (Emergency Outbreak) alerts only.
    # All other levels (warning, info, safe) are saved to the in-app notice feed only.
    pushed = False
    push_stats = {"total": 0, "sent": 0, "failed": 0}
    if new_notif.get("type") == "critical":
        try:
            push_stats = await broadcast_push_notification(
                title=f"🚨 EMERGENCY: {new_notif['title']}",
                message=new_notif.get("message") or "Emergency water contamination outbreak advisory issued.",
                barangay=new_notif.get("barangay"),
                url="/portal/notifications",
                tag=f"emergency-outbreak-{created_record.get('id', 'new')}",
            )
            pushed = push_stats["sent"] > 0
            logger.info(f"Dispatched Web Push notifications for Emergency Outbreak: {new_notif['title']}")
        except Exception as push_err:
            logger.warning(f"Error dispatching Web Push notifications: {push_err}")
    else:
        logger.info(f"Advisory level '{new_notif.get('type')}' saved to in-app notice feed (Web Push skipped - reserved strictly for Emergency Outbreak).")

    return {
        "success": True,
        "message": (f"Advisory posted. Push service accepted {push_stats['sent']} notification(s); {push_stats['failed']} failed." if new_notif.get("type") == "critical" else "Advisory notice posted to in-app feed (no device push for this level)."),
        "data": created_record,
        "pushed_to_devices": pushed,
        "push_stats": push_stats,
    }


@router.put("/read-all", include_in_schema=False)
@router.put("/read-all/")
async def mark_all_read(
    current_user: Annotated[dict, Depends(get_current_user)]
):
    """Mark all notifications as read for current user in database (syncs across phone and PC)."""
    mark_all_notifications_read(current_user["id"], _visible_notifications(current_user))
    return {"success": True, "message": "All notifications marked as read across all devices", "unread_count": 0}


@router.put("/{notification_id}/read", include_in_schema=False)
@router.put("/{notification_id}/read/")
async def mark_read(
    notification_id: str,
    current_user: Annotated[dict, Depends(get_current_user)]
):
    """Mark a notification as read for current user in database (syncs across phone and PC)."""
    if not any(str(n["id"]) == notification_id for n in _visible_notifications(current_user)):
        raise HTTPException(status_code=404, detail="Notification not found")
    mark_notification_read(current_user["id"], notification_id)
    return {"success": True, "message": "Notification marked as read across all devices"}


@router.delete("/{notification_id}", include_in_schema=False)
@router.delete("/{notification_id}/")
async def delete_notification(
    notification_id: str,
    current_user: Annotated[dict, Depends(require_staff)]
):
    """Delete a notification broadcast."""
    sb = get_supabase()
    result = sb.table("notifications").delete().eq("id", notification_id).execute()
    return {"success": True, "message": "Notification deleted"}
