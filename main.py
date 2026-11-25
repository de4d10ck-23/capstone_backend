from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from core.config import settings
from routers import (
    auth, users, water_locations, households, analytics, activity_logs,
    reports, notifications, inspections, resident_reports, forecast, map, hazards, weather
)

app = FastAPI(title="WaterWatch API", version="2.0.0")

from services.audit_service import AuditMiddleware, flush_outbox
from starlette.concurrency import run_in_threadpool

app.add_middleware(AuditMiddleware)

from services.heatmap_service import start_heatmap_scheduler, stop_heatmap_scheduler

@app.on_event("startup")
async def on_startup():
    await run_in_threadpool(flush_outbox)
    start_heatmap_scheduler()

@app.on_event("shutdown")
async def on_shutdown():
    stop_heatmap_scheduler()

# CORS Setup
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Root endpoint
@app.get("/")
def root():
    return {"message": "WaterWatch API is running"}


# Include Routers
app.include_router(auth.router)
app.include_router(activity_logs.router)
app.include_router(users.router)
app.include_router(water_locations.router)
app.include_router(households.router)
app.include_router(analytics.router)
app.include_router(reports.router)
app.include_router(notifications.router)
app.include_router(inspections.router)
app.include_router(resident_reports.router)
app.include_router(forecast.router)
app.include_router(map.router)
app.include_router(hazards.router)
app.include_router(weather.router)

if __name__ == "__main__":
    import os
    import uvicorn
    port = int(os.getenv("PORT", str(settings.PORT or 8080)))
    is_cloud_run = bool(os.getenv("K_SERVICE"))
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=False if is_cloud_run else True,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
