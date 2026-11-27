"""Server-generated API audit events. Never store bodies, query strings or tokens."""
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from uuid import uuid4

from starlette.concurrency import run_in_threadpool
from core.database import get_supabase
from core.security import decode_access_token

logger = logging.getLogger(__name__)
OUTBOX_PATH = Path(os.getenv("AUDIT_OUTBOX_PATH", str(Path(__file__).resolve().parents[1] / "data" / "audit_outbox.sqlite3")))


# Explicit business mutations and auth events: excludes reads, previews,
# automatic notification receipts/subscriptions, and forecast refresh jobs.
AUDIT_OPERATIONS = {
    'login': 'login',
    'logout': 'logout',
    **dict.fromkeys((
        'create_user', 'create_water_location', 'create_hazard', 'create_inspection',
        'create_notification', 'submit_resident_report', 'generate_report',
        'upload_image', 'upload_resident_report_image', 'verify_email',
    ), 'add'),
    **dict.fromkeys((
        'update_user', 'toggle_user_active', 'update_resident_profile', 'reset_password',
        'update_water_location', 'restore_water_location', 'update_hazard',
        'update_inspection', 'assign_inspection', 'start_inspection', 'complete_inspection',
        'update_resident_report', 'mark_report_done', 'mark_report_dismissed',
        'validate_report', 'reject_report', 'escalate_report', 'send_report',
        'start_report_review', 'complete_report_review', 'update_populations',
        'update_forecast_config', 'update_schedule_endpoint',
    ), 'update'),
    **dict.fromkeys((
        'delete_user', 'delete_water_location', 'delete_hazard',
        'delete_notification', 'delete_resident_report',
    ), 'delete'),
}


@contextmanager
def outbox_connection():
    db = sqlite3.connect(str(OUTBOX_PATH), timeout=10)
    try:
        with db:
            yield db
    finally:
        db.close()


def persist_event(event):
    """Durable local retry queue; UUID deduplication tolerates concurrent workers."""
    try:
        OUTBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        with outbox_connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS audit_outbox (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO audit_outbox VALUES (?, ?)", (event["id"], json.dumps(event)))
        flush_outbox()
    except Exception:
        # Do not undo a completed business operation or leak exception details/secrets.
        logger.error("AUDIT_PERSISTENCE_FAILURE %s", json.dumps(event))


def flush_outbox():
    if not OUTBOX_PATH.exists():
        return
    try:
        with outbox_connection() as db:
            rows = db.execute("SELECT id, payload FROM audit_outbox ORDER BY rowid LIMIT 100").fetchall()
        if not rows:
            return
        get_supabase().table("activity_logs").upsert(
            [json.loads(payload) for _, payload in rows], on_conflict="id", ignore_duplicates=True,
        ).execute()
        with outbox_connection() as db:
            db.executemany("DELETE FROM audit_outbox WHERE id = ?", [(key,) for key, _ in rows])
    except Exception:
        logger.error("AUDIT_DELIVERY_FAILURE: events retained in local audit outbox; check database migration/connectivity.")


def public_request_actor(scope):
    """Attribute authenticated use of public endpoints without trusting client identity fields."""
    authorization = dict(scope.get("headers", [])).get(b"authorization", b"").decode("latin-1")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        return None
    try:
        rows = get_supabase().table("users").select("id,username,role,is_active,email_verified,auth_version").eq("id", payload["sub"]).limit(1).execute().data
        user = rows[0] if rows else None
        if user and user.get("is_active") and user.get("email_verified", True) and payload.get("auth_version", 0) == user.get("auth_version", 0):
            return user
    except Exception:
        logger.warning("AUDIT_IDENTITY_LOOKUP_FAILURE")
    return None


class AuditMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/") or scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
            return await self.app(scope, receive, send)
        request_id = str(uuid4())
        started = monotonic()
        timestamp = datetime.now(timezone.utc).isoformat()
        public_actor = None
        status_code = 500
        state = scope.setdefault("state", {})

        async def capture(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                message = {**message, "headers": [*message.get("headers", []), (b"x-request-id", request_id.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, capture)
        except Exception:
            status_code = 500
            raise
        finally:
            route_name = getattr(scope.get("route"), "name", None)
            if route_name in AUDIT_OPERATIONS:
                if not state.get("audit_actor") and not state.get("audit_attempted_username"):
                    public_actor = await run_in_threadpool(public_request_actor, scope)
                actor = state.get("audit_actor") or public_actor or {}
                route = scope.get("route")
                # Only server-declared route templates and ID parameters; unknown paths may contain secrets.
                route_path = getattr(route, "path", "/api/[unmatched]")
                targets = {key: str(value)[:128] for key, value in scope.get("path_params", {}).items()
                           if key == "id" or key.endswith("_id")}
                event = {
                    "id": request_id, "occurred_at": timestamp,
                    "actor_id": str(actor["id"]) if actor.get("id") else None,
                    "actor_username": actor.get("username"), "actor_role": actor.get("role"),
                    "attempted_username": state.get("audit_attempted_username"),
                    "action": getattr(route, "name", "unmatched_request"),
                    "method": scope["method"], "route": route_path, "target": targets,
                    "status_code": status_code,
                    "outcome": "success" if status_code < 400 else "denied" if status_code in (401, 403) else "failure",
                    "duration_ms": round((monotonic() - started) * 1000),
                }
                await run_in_threadpool(persist_event, event)
