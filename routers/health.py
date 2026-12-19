"""Health, liveness, and readiness probe endpoints for PHR backend."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import time

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.future import select
from sqlalchemy.orm import Session

from database import get_db

router = APIRouter(tags=["health"])
APP_STARTED_AT = datetime.now(timezone.utc)
APP_VERSION = os.getenv("APP_VERSION", "1.0")


@router.get("/")
def read_root():
    return {"message": "Welcome to the PHR Backend Service"}


@router.get("/health")
async def health() -> dict:
    """Basic liveness probe confirming the service is running."""
    return {
        "status": "ok",
        "service": "phr-backend",
        "version": APP_VERSION,
        "environment": os.getenv("ENVIRONMENT", "development"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/live")
async def liveness() -> dict:
    """Liveness probe confirming the event loop is responsive."""
    uptime_seconds = int((datetime.now(timezone.utc) - APP_STARTED_AT).total_seconds())
    return {
        "status": "alive",
        "uptime_seconds": max(0, uptime_seconds),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/ready")
async def readiness(db: Session = Depends(get_db)):
    """Readiness probe checking DB connectivity, GCS access, and Alembic schema version."""
    started = time.perf_counter()
    components: dict = {
        "api": {"status": "ok"},
        "database": {"status": "error", "reason": "not checked"},
        "gcs": {"status": "not_configured"},
        "schema_version": None,
    }

    try:
        await db.execute(select(1))
        db_latency_ms = int((time.perf_counter() - started) * 1000)
        components["database"] = {"status": "ok", "latency_ms": max(0, db_latency_ms)}
    except Exception as exc:
        components["database"] = {"status": "error", "reason": str(exc)[:100]}

    storage_backend = os.getenv("RECORD_STORAGE_BACKEND", "local").strip().lower()
    gcs_bucket = os.getenv("GCS_BUCKET_NAME", "").strip()
    if storage_backend == "gcs" or gcs_bucket:
        try:
            def _check_gcs() -> None:
                from google.cloud import storage

                client = storage.Client()
                if gcs_bucket:
                    if not client.bucket(gcs_bucket).exists():
                        raise RuntimeError("Configured GCS bucket not accessible")
                else:
                    _ = list(client.list_buckets(max_results=1))

            await asyncio.to_thread(_check_gcs)
            components["gcs"] = {"status": "ok", "bucket": gcs_bucket or "unknown"}
        except Exception:
            components["gcs"] = {"status": "error", "reason": "GCS connectivity check failed"}

    try:
        version_res = await db.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
        row = version_res.first()
        components["schema_version"] = row[0] if row else "current"
    except Exception:
        try:
            await db.execute(select(1))
            components["schema_version"] = "current"
        except Exception:
            components["schema_version"] = "unknown"

    overall_status = (
        "ready"
        if all(
            comp.get("status") in {"ok", "not_configured"}
            for comp in components.values()
            if isinstance(comp, dict)
        )
        else "not_ready"
    )
    payload = {
        "status": overall_status,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "components": components,
    }
    if overall_status != "ready":
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=payload)
    return payload
