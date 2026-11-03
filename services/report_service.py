"""Versioned operational summaries from recorded data, with escaped HTML and real CSV exports."""
import csv
import hashlib
import html
import io
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

MANILA = timezone(timedelta(hours=8))
STATUS = {"undrinkable": "contaminated", "not_tested": "unknown", "pending": "unknown"}
WORKFLOW = {"done": "completed", "resolved": "completed", "dismissed": "cancelled", "rejected": "cancelled",
            "processing": "in_progress", "passed_to_chu": "escalated"}


def local_day(value):
    if not value:
        return None
    text = str(value)
    try:
        if "T" in text or " " in text:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.astimezone(MANILA).date().isoformat()
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def report_options(body, user, now=None):
    today = (now or datetime.now(timezone.utc)).astimezone(MANILA).date()
    mode = "latest" if (getattr(body, "report_mode", None) or "").strip().lower() == "latest" else "timeframe"
    end = today if mode == "latest" else (body.period_end or today)
    start = end if mode == "latest" else (body.period_start or (end - timedelta(days=29)))
    if mode != "latest" and (start > end or end > today or (end - start).days > 365):
        raise ValueError("Choose a reporting period of up to 366 days, ending today or earlier.")
    scope = (body.barangay or "").strip()
    if user.get("role") == "barangay_official":
        scope = (user.get("barangay") or "").strip()
        if not scope:
            raise ValueError("Your account needs an assigned barangay before generating reports.")
    elif scope.lower() in ("all", "all barangays", "city-wide", ""):
        scope = None
    return {"title": body.title.strip() or f"Water Examination Report - {scope or 'Maasin City'}",
            "barangay": scope, "report_mode": mode, "period_start": start.isoformat(), "period_end": end.isoformat(),
            "include_forecasts": body.include_forecasts, "notes": body.notes.strip()}


def read_all(query):
    rows = []
    while True:
        page = query.range(len(rows), len(rows) + 499).execute().data or []
        rows.extend(page)
        if len(page) < 500:
            return rows


def fetch_snapshot(options, user):
    from core.database import get_supabase
    sb = get_supabase()
    # Never turn a failed query into an apparent zero-incident report.
    def scoped(table):
        query = sb.table(table).select("*").order("id")
        if options["barangay"]:
            query = query.ilike("barangay", options["barangay"])
        return read_all(query)
    sources = scoped("water_locations")
    logs = []
    ids = [row["id"] for row in sources]
    for offset in range(0, len(ids), 100):
        logs.extend(read_all(sb.table("water_status_logs").select("*")
            .in_("location_id", ids[offset:offset + 100]).lte("effective_date", options["period_end"]).order("id")))
    concerns = scoped("resident_reports")
    inspections = scoped("inspection_requests")
    now = datetime.now(timezone.utc)
    forecasts = []
    if options["include_forecasts"]:
        today = now.astimezone(MANILA).date()
        rows = read_all(sb.table("water_forecasts").select("*")
            .gte("forecast_date", today.isoformat()).lte("forecast_date", (today + timedelta(days=7)).isoformat()).order("station_id").order("forecast_date"))
        allowed = {str(row["id"]) for row in sources if not row.get("archived_at")}
        forecasts = [row for row in rows if str(row["station_id"]) in allowed]
    return compile_snapshot(sources, logs, concerns, inspections, forecasts, options, user, now)


def compile_snapshot(sources, logs, concerns, inspections, forecasts, options, user, now):
    start, end = options["period_start"], options["period_end"]
    scope = options["barangay"]
    def in_scope(row):
        return not scope or (row.get("barangay") or "").strip().lower() == scope.strip().lower()
    def in_period(value):
        day = local_day(value)
        return bool(day and start <= day <= end)
    sources = [row for row in sources if in_scope(row)
        and (not local_day(row.get("created_at")) or local_day(row["created_at"]) <= end)
        and (not local_day(row.get("archived_at")) or local_day(row["archived_at"]) > end)]
    source_ids = {str(row["id"]) for row in sources}
    daily = {}
    for log in sorted(logs, key=lambda row: (str(row.get("effective_date") or ""), str(row.get("recorded_at") or ""), str(row.get("id") or ""))):
        day = local_day(log.get("effective_date"))
        if str(log.get("location_id")) in source_ids and day and day <= end:
            daily[(str(log["location_id"]), day)] = log
    latest = {}
    for (source_id, day), log in daily.items():
        latest[source_id] = log
    inventory, missing_history = [], 0
    for source in sources:
        log = latest.get(str(source["id"]))
        if log is None:
            missing_history += 1
        status = STATUS.get((log or {}).get("status"), (log or {}).get("status", "unknown"))
        if status not in ("safe", "warning", "contaminated"):
            status = "unknown"
        item = {"id": str(source["id"]), "name": source.get("full_name") or source.get("name") or "Unnamed source",
                "barangay": source.get("barangay") or "Not recorded", "source_type": source.get("source_type") or source.get("type") or "Not recorded",
                "status": status, "effective_date": (log or {}).get("effective_date"),
                "sample_date": (log or {}).get("sample_date"), "sample_time": (log or {}).get("sample_time"),
                "e_coli": (log or {}).get("e_coli"), "notes": (log or {}).get("notes") or "",
                "latitude": source.get("latitude"), "longitude": source.get("longitude"),
                "registered_at": source.get("created_at"), "added_in_period": in_period(source.get("created_at"))}
        inventory.append(item)
    inventory.sort(key=lambda item: (item["barangay"], item["name"], item["id"]))
    names = {item["id"]: item["name"] for item in inventory}
    changes = [{"source_id": sid, "source": names[sid], "effective_date": day,
                "status": STATUS.get(log.get("status"), log.get("status") or "unknown"),
                "sample_date": log.get("sample_date"), "sample_time": log.get("sample_time"),
                "e_coli": log.get("e_coli"), "notes": log.get("notes") or ""}
               for (sid, day), log in daily.items() if start <= day <= end]
    # One source/sample timestamp is one recorded check, even if its notes were edited later.
    samples = {(sid, log.get("sample_date"), log.get("sample_time")) for (sid, _), log in daily.items()
               if in_period(log.get("sample_date")) and log.get("bacteriological_exam") in ("passed", "failed")}
    # Barangay Water Examination Result rows (CHU form):
    # - 'latest': one row per registered source showing its latest recorded status/sample.
    # - 'timeframe': one row per source sample collected within the selected timeframe.
    by_id = {item["id"]: item for item in inventory}
    if options.get("report_mode") == "latest":
        examinations = [{
            "source_id": item["id"], "name": item["name"], "barangay": item["barangay"],
            "location": f"Brgy. {item['barangay']}, Maasin City" if item["barangay"] != "Not recorded" else "Not recorded",
            "latitude": item["latitude"], "longitude": item["longitude"], "source_type": item["source_type"],
            "sample_date": item["sample_date"], "sample_time": item["sample_time"],
            "e_coli": item["e_coli"], "status": item["status"]} for item in inventory]
    else:
        examined = {}
        for (sid, day), log in sorted(daily.items(), key=lambda pair: pair[0][1]):
            if not in_period(log.get("sample_date")):
                continue
            source = by_id[sid]
            status = STATUS.get(log.get("status"), log.get("status") or "unknown")
            if status not in ("safe", "warning", "contaminated"):
                status = "unknown"
            examined[(sid, str(log.get("sample_date")), str(log.get("sample_time")))] = {
                "source_id": sid, "name": source["name"], "barangay": source["barangay"],
                "location": f"Brgy. {source['barangay']}, Maasin City" if source["barangay"] != "Not recorded" else "Not recorded",
                "latitude": source["latitude"], "longitude": source["longitude"], "source_type": source["source_type"],
                "sample_date": log.get("sample_date"), "sample_time": log.get("sample_time"),
                "e_coli": log.get("e_coli"), "status": status}
        examinations = sorted(examined.values(), key=lambda row: (row["barangay"], str(row["sample_date"]), str(row["sample_time"] or ""), row["name"]))
    def clean_description(text):
        import re
        return re.sub(r"\[(?:Attached )?Photo Proof:[^\]]*\]", "", text or "", flags=re.IGNORECASE).strip()
    concern_rows = [{"id": str(row["id"]), "title": row.get("title") or "Concern",
                     "category": row.get("type") or "concern", "barangay": row.get("barangay"),
                     "submitted_at": row.get("created_at"), "status": WORKFLOW.get(row.get("status"), row.get("status") or "pending"),
                     "description": clean_description(row.get("description")), "resolution": row.get("reason") or ""}
                    for row in concerns if in_scope(row) and in_period(row.get("created_at"))]
    ticket_rows = [{"id": str(row["id"]), "source_id": str(row.get("location_id") or ""),
                    "source": names.get(str(row.get("location_id")), "No linked registry source"),
                    "barangay": row.get("barangay"), "created_at": row.get("created_at"),
                    "status": WORKFLOW.get(row.get("status"), row.get("status") or "pending"),
                    "notes": clean_description(row.get("notes"))}
                   for row in inspections if in_scope(row) and local_day(row.get("created_at")) and local_day(row["created_at"]) <= end]
    follow_up = []
    for item in inventory:
        if item["status"] in ("contaminated", "warning", "unknown"):
            follow_up.append({"reference": item["id"], "item": item["name"], "reason": f"Recorded status: {item['status']}",
                              "action": "Review source records and arrange appropriate verification or follow-up."})
        if not item["sample_date"]:
            follow_up.append({"reference": item["id"], "item": item["name"], "reason": "No recorded sample date",
                              "action": "Complete or verify the source's test records."})
        if item["latitude"] is None or item["longitude"] is None:
            follow_up.append({"reference": item["id"], "item": item["name"], "reason": "Missing map coordinates", "action": "Verify and record the source location."})
    for item in concern_rows:
        if item["status"] in ("pending", "validated"):
            follow_up.append({"reference": item["id"], "item": item["title"], "reason": "Concern awaiting review / forwarding",
                              "action": "Review the concern and document its disposition or CHU referral."})
    for item in ticket_rows:
        if item["status"] not in ("completed", "cancelled"):
            follow_up.append({"reference": item["id"], "item": item["source"], "reason": f"Open inspection: {item['status']}",
                              "action": "Review responsibility, arrange the next processing step, and record completion or dismissal."})
    by_barangay = defaultdict(Counter)
    for item in inventory:
        by_barangay[item["barangay"]][item["status"]] += 1
        by_barangay[item["barangay"]]["total"] += 1
    outlook = []
    if options["include_forecasts"]:
        today = now.astimezone(MANILA).date()
        for offset in range(8):
            day = (today + timedelta(days=offset)).isoformat()
            rows = [row for row in forecasts if str(row.get("forecast_date")) == day and str(row.get("station_id")) in source_ids]
            counts = Counter(row.get("prediction", {}).get("predicted_status", "unknown") for row in rows)
            outlook.append({"date": day, "low": counts["safe"], "moderate": counts["warning"],
                            "high": counts["undrinkable"] + counts["contaminated"],
                            "unavailable": len(source_ids) - sum(counts[key] for key in ("safe", "warning", "undrinkable", "contaminated")),
                            "oldest_generated_at": min((row["generated_at"] for row in rows), default=None)})
    return {"schema_version": 1, **options, "generated_at": now.isoformat(),
        "prepared_by": user.get("full_name") or user.get("username") or "Staff member", "prepared_by_role": user.get("role"),
        "summary": {"sources": len(inventory), "source_status": dict(Counter(item["status"] for item in inventory)),
            "new_sources": sum(item["added_in_period"] for item in inventory), "recorded_checks": len(samples),
            "sources_with_checks": len({sid for sid, _, _ in samples}), "change_days": len(changes),
            "concerns_submitted": len(concern_rows), "concern_status": dict(Counter(item["status"] for item in concern_rows)),
            "concern_categories": dict(Counter(item["category"] for item in concern_rows)),
            "inspections_created": sum(in_period(item["created_at"]) for item in ticket_rows),
            "inspection_status": dict(Counter(item["status"] for item in ticket_rows)),
            "open_inspections": sum(item["status"] not in ("completed", "cancelled") for item in ticket_rows),
            "missing_history": missing_history},
        "barangays": [{"barangay": key, **dict(value)} for key, value in sorted(by_barangay.items())],
        "timeframe_days": (date.fromisoformat(end) - date.fromisoformat(start)).days + 1,
        "examinations": examinations,
        "sources": inventory, "changes": changes, "concerns": concern_rows, "inspections": ticket_rows,
        "follow_up": follow_up, "forecasts": outlook,
        "methodology": [
            "Dates and reporting boundaries use Asia/Manila. Source status uses the latest saved effective-day snapshot on or before the period end; same-day revisions use the latest saved revision.",
            "Inventory includes existing registry sources registered by the period end. Sources deleted before generation cannot be reconstructed. Names, barangays, and coordinates are current registry metadata.",
            "Sources without a historical snapshot are counted as unknown. Recorded checks deduplicate source/sample date/time and require a recorded passed/failed examination; these are system records, not independently verified laboratory certificates.",
            "Concerns were submitted during the selected period. Inspection workload includes tickets created by the period end, including earlier backlog. Workflow statuses are their current values at generation, not reconstructed historical completion dates.",
            "Missing or incomplete records are identified explicitly. No chlorine, turbidity, or chemical measurements are invented, and this report does not determine regulatory compliance or certify potability.",
            "Optional model outlook describes saved predictions at generation time, independent of the reporting period. It is separate from recorded source status and laboratory findings.",
        ]}


def snapshot_hash(snapshot):
    # JSONB / PostgREST may round-trip 10.0 as 10; both represent the same snapshot value.
    def canonical(value):
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value
    return hashlib.sha256(json.dumps(canonical(snapshot), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


SOURCE_TYPES = {"deep_well": "Deep Well", "spring": "Spring", "piped_water": "Piped Water (Faucet)",
                "piped_tap": "Piped Water (Faucet)", "shallow_well": "Shallow Well",
                "refilling_station": "Water Refilling Station", "unknown": "Not recorded"}
STATUS_LABELS = {"safe": "Safe", "warning": "Warning", "contaminated": "Contaminated", "unknown": "Unknown"}
EXAM_HEADERS = ["No.", "Name of HH/Spring/Source", "Location of Water Sample", "Coordinates", "Water Source Type",
                "Date Sample Collected", "Time Sample Collected", "Result (E. coli)", "Status of Water Source"]


def infer_source_type(name):
    text = (name or "").lower()
    if any(k in text for k in ("faucet", "tap", "piped")):
        return "Piped Water (Faucet)"
    if any(k in text for k in ("jetmatic", "deepwell", "deep well", "pump", "borehole")):
        return "Deep Well"
    if "shallow" in text:
        return "Shallow Well"
    if "refill" in text:
        return "Water Refilling Station"
    if any(k in text for k in ("spring", "tubod")):
        return "Spring"
    return "Not recorded"


def source_type_label(value, name=""):
    text = str(value or "").strip()
    label = SOURCE_TYPES.get(text.lower(), text.replace("_", " ").title() if text else "Not recorded")
    return infer_source_type(name) if label == "Not recorded" else label


def e_coli_label(value):
    return "Not tested" if value is None else ("(+) Positive" if value else "(-) Negative")


def coordinates(lat, lng):
    if lat is None or lng is None:
        return "Not recorded"
    return f"{float(lat):.6f}, {float(lng):.6f}"


def time_label(value):
    if not value:
        return "Not recorded"
    try:
        return datetime.strptime(str(value)[:5], "%H:%M").strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return str(value)


def examination_rows(snapshot):
    return [[index, r["name"], r["location"], coordinates(r["latitude"], r["longitude"]), source_type_label(r["source_type"], r["name"]),
             r["sample_date"], time_label(r["sample_time"]), e_coli_label(r["e_coli"]), STATUS_LABELS.get(r["status"], "Unknown")]
            for index, r in enumerate(snapshot.get("examinations") or [], start=1)]


def timeframe_label(snapshot):
    if snapshot.get("report_mode") == "latest":
        return f"Latest recorded status per water source (as of {snapshot['period_end']})"
    days = snapshot.get("timeframe_days") or (date.fromisoformat(snapshot["period_end"]) - date.fromisoformat(snapshot["period_start"])).days + 1
    return f"Last {days} day{'s' if days != 1 else ''} ({snapshot['period_start']} to {snapshot['period_end']})"


def tables(snapshot):
    s = snapshot["summary"]
    metrics = [("Registered sources at period end", s["sources"]), ("Recorded safe", s["source_status"].get("safe", 0)),
        ("Recorded warning", s["source_status"].get("warning", 0)), ("Recorded contaminated", s["source_status"].get("contaminated", 0)),
        ("Unknown / no history", s["source_status"].get("unknown", 0)), ("Sources added in period", s["new_sources"]),
        ("Recorded checks in period", s["recorded_checks"]), ("Sources with recorded checks", s["sources_with_checks"]),
        ("Change days in period", s["change_days"]), ("Concerns submitted in period", s["concerns_submitted"]),
        ("Inspection tickets created in period", s["inspections_created"]), ("Open inspection backlog at generation", s["open_inspections"])]
    sections = [
        ("Executive summary", ["Measure", "Count"], metrics),
        ("Barangay source status at period end", ["Barangay", "Total", "Safe", "Warning", "Contaminated", "Unknown"],
         [[r["barangay"], r["total"], r.get("safe", 0), r.get("warning", 0), r.get("contaminated", 0), r.get("unknown", 0)] for r in snapshot["barangays"]]),
        ("Concern categories submitted in period", ["Category", "Count"], sorted(s.get("concern_categories", {}).items())),
        ("Workflow status at generation", ["Status", "Concerns submitted in period", "Inspection workload"],
         [[status, s["concern_status"].get(status, 0), s["inspection_status"].get(status, 0)]
          for status in sorted(set(s["concern_status"]) | set(s["inspection_status"]))]),
        ("Follow-up register", ["Reference", "Source", "Reason", "Suggested follow-up"], [[r[k] for k in ("reference", "item", "reason", "action")] for r in snapshot["follow_up"]]),
        ("Source inventory and recorded status", ["Source ID", "Source", "Barangay", "Water Source Type", "Status", "Effective day", "Sample date", "Sample time", "E. coli", "Notes", "Latitude", "Longitude"],
         [[r["id"], r["name"], r["barangay"], source_type_label(r["source_type"]), STATUS_LABELS.get(r["status"], r["status"])] + [r[k] for k in ("effective_date", "sample_date", "sample_time", "e_coli", "notes", "latitude", "longitude")] for r in snapshot["sources"]]),
        ("New sources registered in period", ["Source ID", "Source", "Barangay", "Registered at"], [[r[k] for k in ("id", "name", "barangay", "registered_at")] for r in snapshot["sources"] if r["added_in_period"]]),
        ("Recorded status updates in period", ["Source ID", "Source", "Effective day", "Status", "Sample date", "Sample time", "E. coli", "Notes"], [[r[k] for k in ("source_id", "source", "effective_date", "status", "sample_date", "sample_time", "e_coli", "notes")] for r in snapshot["changes"]]),
        ("Concerns submitted in period - status at generation", ["Reference", "Title", "Category", "Barangay", "Submitted at", "Status", "Description", "Resolution"], [[r[k] for k in ("id", "title", "category", "barangay", "submitted_at", "status", "description", "resolution")] for r in snapshot["concerns"]]),
        ("Inspection workload - status at generation", ["Ticket", "Source", "Barangay", "Created at", "Status", "Notes"], [[r[k] for k in ("id", "source", "barangay", "created_at", "status", "notes")] for r in snapshot["inspections"]]),
    ]
    if snapshot["include_forecasts"]:
        sections.append(("Model outlook at generation - estimates, separate from recorded tests", ["Forecast date", "Low risk", "Moderate risk", "High risk", "Unavailable", "Oldest forecast generated at"],
                         [[r[k] for k in ("date", "low", "moderate", "high", "unavailable", "oldest_generated_at")] for r in snapshot["forecasts"]]))
    return sections


def display(value):
    if value is None or value == "":
        return "Not recorded"
    if isinstance(value, bool):
        return "Present" if value else "Not present"
    return str(value)


def review_rows(report):
    labels = {"ready": "Ready to send", "submitted": "Received by CHU - awaiting review", "in_review": "Under review", "done": "Done - doctor review completed"}
    return [("Review status", labels.get(report.get("review_status"), "Ready to send")),
        ("Sent to CHU", report.get("submitted_at")), ("Sent by", report.get("submitted_by_name")),
        ("Review started", report.get("review_started_at")), ("Reviewing doctor", report.get("reviewer_name")),
        ("Review completed", report.get("reviewed_at")), ("Completed by", report.get("reviewed_by_name")),
        ("Doctor review notes", report.get("review_notes"))]


def render_html(snapshot, report_id="Preview", digest=None, review=None):
    esc = lambda value: html.escape(display(value), quote=True)
    parts = ["<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Barangay Water Examination Result</title><style>body{font:12px/1.55 'Times New Roman',serif;color:#000;max-width:1200px;margin:32px auto;padding:0 20px}p{white-space:pre-wrap}table{width:100%;border-collapse:collapse;font-size:11px;table-layout:auto}th,td{border:1px solid #000;padding:4px 6px;text-align:left;vertical-align:top;overflow-wrap:anywhere}th{background:#fff;text-align:center;vertical-align:middle}thead{display:table-header-group}footer{margin-top:30px;border-top:1px solid #ccd7e4;padding-top:10px;font-family:Arial,sans-serif;font-size:10px;color:#53647b;overflow-wrap:anywhere}"
        ".letterhead{text-align:center;line-height:1.3}.letterhead .sm{font-size:10px}.letterhead .md{font-size:13px}.letterhead .lg{font-size:15px;font-weight:bold}.form h1{text-align:center;font-size:18px;margin:22px 0 0;letter-spacing:.5px}.form .sub{text-align:center;margin:0 0 16px;font-weight:bold;font-size:11px}"
        ".meta{display:flex;justify-content:space-between;gap:24px;font-weight:bold;font-size:12px;margin-bottom:10px}.meta p{margin:0;white-space:normal}.c{text-align:center}"
        ".pos{color:#c00;font-weight:bold}.neg{font-weight:bold}.st-safe{color:#0a6b2d;font-weight:bold}.st-warning{color:#a15c00;font-weight:bold}.st-contaminated{color:#c00;font-weight:bold}.form h3{font-size:12px;margin:18px 0 4px}.form .method{font-size:11px;text-align:justify;white-space:normal}.form ol{font-size:11px;margin:0}"
        ".signs{display:flex;justify-content:space-between;margin-top:36px;font-size:12px}.signs div{min-width:260px}.signs .line{margin-top:34px;border-top:1px solid #000;padding-top:2px;font-weight:bold;text-transform:uppercase}"
        "@media print{@page{size:A4 landscape;margin:12mm}body{margin:0;padding:0;font-size:10px}tr{break-inside:avoid}table{font-size:10px}}</style></head><body>"]
    scope = snapshot["barangay"]
    exam = examination_rows(snapshot)
    dates = sorted(str(r["sample_date"]) for r in snapshot.get("examinations") or [] if r.get("sample_date"))
    empty_msg = "No registered water sources found." if snapshot.get("report_mode") == "latest" else "No water samples were collected within the selected timeframe."
    collected = (dates[0] if dates[0] == dates[-1] else f"{dates[0]} to {dates[-1]}") if dates else "No sample date recorded"
    parts.append("<section class='form'><div class='letterhead'><div class='sm'>Republic of the Philippines</div><div class='md'>Province of Southern Leyte</div>"
        "<div class='lg'>Office of the City Health Office</div><div class='md'>City Health Unit - I</div><div class='lg'>Urban Health Center, Barangay Combado, Maasin City, Southern Leyte</div></div>"
        "<h1>BARANGAY WATER EXAMINATION RESULT</h1><p class='sub'>(Using AquaCHROM ECC)</p>"
        f"<div class='meta'><div><p>Name of Barangay: {esc(scope or 'All barangays (City-wide)')}</p><p>Address: {esc((scope + ', ' if scope else '') + 'Maasin City, Southern Leyte')}</p>"
        f"<p>Report Coverage: {esc(timeframe_label(snapshot))}</p><p>Date Samples Collected: {esc(collected)}</p></div>"
        f"<div><p>Water Sampling Team:</p><p>1. {esc(snapshot['prepared_by'])}, Sanitation Inspector</p><p>Report reference: {esc(report_id)}</p></div></div>")
    parts.append("<table><thead><tr>" + "".join(f"<th>{esc(value)}</th>" for value in EXAM_HEADERS) + "</tr></thead><tbody>")
    if not exam:
        parts.append(f"<tr><td colspan='{len(EXAM_HEADERS)}' class='c'>{esc(empty_msg)}</td></tr>")
    for row, record in zip(exam, snapshot.get("examinations") or []):
        e_class = "" if record["e_coli"] is None else ("pos" if record["e_coli"] else "neg")
        cells = [f"<td class='c'>{esc(row[0])}</td>"] + [f"<td>{esc(v)}</td>" for v in row[1:5]] + [f"<td class='c'>{esc(v)}</td>" for v in row[5:7]]
        cells += [f"<td class='c {e_class}'>{esc(row[7])}</td>", f"<td class='c st-{esc(record['status'])}'>{esc(row[8])}</td>"]
        parts.append("<tr>" + "".join(cells) + "</tr>")
    status_counts = Counter(r["status"] for r in snapshot.get("examinations") or [])
    parts.append("</tbody></table>"
        f"<p style='font-size:11px;margin-top:6px'>Total rows: {len(exam)} · Safe: {status_counts['safe']} · Warning: {status_counts['warning']} · Contaminated: {status_counts['contaminated']} · Unknown: {status_counts['unknown']}</p>"
        "<h3>WATER EXAMINATION METHOD USED:</h3><p class='method'>Chromagar Water Testing method uses chromogenic culture media to detect, differentiate, and enumerate specific bacteria, such as E. coli and Coliforms, in a single easy-to-read step by producing distinctively colored colonies. This approach reduces the need for traditional, multi-step confirmatory tests.</p>"
        "<h3>REMARKS:</h3><ol><li>Status of Water Source reflects the recorded safety status (Safe / Warning / Contaminated).</li>"
        "<li>This Water Examination Result is for Screening and Monitoring purposes only.</li><li>MTFT (Bacti Exam) should be done by DOH accredited laboratory for confirmation.</li></ol>")
    if snapshot["notes"]:
        parts.append(f"<h3>INSPECTOR COMMENTARY:</h3><p class='method'>{esc(snapshot['notes'])}</p>")
    if review and review.get("review_notes"):
        parts.append(f"<h3>CHU DOCTOR REVIEW NOTES:</h3><p class='method'>{esc(review.get('review_notes'))}</p>")
    parts.append(f"<div class='signs'><div>Prepared by:<div class='line'>{esc(snapshot['prepared_by'])}</div>Sanitation Inspector</div>"
        f"<div>Noted by:<div class='line'>{esc((review or {}).get('reviewed_by_name') or ' ')}</div>City Health Officer</div></div></section>")
    parts.append(f"<footer>Generated: {esc(snapshot['generated_at'])} · Schema version {snapshot['schema_version']} · Data snapshot SHA-256: {esc(digest or snapshot_hash(snapshot))}</footer></body></html>")
    return "".join(parts)


def render_csv(snapshot, report_id, digest, review=None):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    def row(values):
        cells = []
        for value in values:
            text = display(value)
            # Prevent user-entered text from becoming a spreadsheet formula.
            if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
                text = "'" + text
            cells.append(text)
        writer.writerow(cells)
    for values in [("Barangay Water Examination Result", snapshot["title"]), ("Reference", report_id),
                   ("Name of Barangay", snapshot["barangay"] or "All barangays (City-wide)"),
                   ("Report Coverage", timeframe_label(snapshot)), ("Generated at", snapshot["generated_at"]),
                   ("Prepared by", snapshot["prepared_by"]), ("SHA-256", digest), ("Inspector commentary", snapshot["notes"])]:
        row(values)
    writer.writerow([])
    row(EXAM_HEADERS)
    exam = examination_rows(snapshot)
    for values in exam:
        row(values)
    if not exam:
        row(["No matching water examination records"])
    if review:
        writer.writerow([])
        for values in review_rows(review):
            row(values)
    return "\ufeff" + output.getvalue()
