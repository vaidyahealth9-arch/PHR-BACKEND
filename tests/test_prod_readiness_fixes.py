"""Regression tests for production-readiness fixes."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from integrations.internal_service_client import InternalServiceClient
from middleware.security import RateLimiter
import models


def test_circuit_breaker_does_not_open_on_4xx():
    client = InternalServiceClient(
        service_name="test-lims",
        local_base_url="http://localhost:8080",
        cloud_base_url="http://localhost:8080",
        circuit_failure_threshold=2,
        circuit_cooldown_seconds=30,
    )
    assert client._is_circuit_failure_status(400) is False
    assert client._is_circuit_failure_status(404) is False
    assert client._is_circuit_failure_status(422) is False
    assert client._is_circuit_failure_status(429) is True
    assert client._is_circuit_failure_status(500) is True
    assert client._is_circuit_failure_status(503) is True


def test_rate_limiter_enforces_limit():
    limiter = RateLimiter(redis_url="")
    for _ in range(3):
        allowed, _ = limiter.check("test:127.0.0.1", limit=3, window_seconds=60)
        assert allowed is True
    allowed, retry_after = limiter.check("test:127.0.0.1", limit=3, window_seconds=60)
    assert allowed is False
    assert retry_after >= 1


@pytest.mark.asyncio
async def test_mock_firebase_token_rejected_when_disabled(client: AsyncClient, monkeypatch):
    monkeypatch.setenv("ALLOW_MOCK_FIREBASE_AUTH", "false")
    resp = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": "mock-firebase-token:9800122899"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_update_uploaded_record_endpoint(
    client: AsyncClient,
    authenticated_user: dict,
    db_session: AsyncSession,
):
    headers = {"Authorization": f"Bearer {authenticated_user['access_token']}"}
    rec = models.UploadedRecord(
        profile_id=authenticated_user["profile_id"],
        owner_user_id=authenticated_user["user_id"],
        record_type="lab_report",
        title="Initial CBC",
        description="Old note",
        file_name="cbc.pdf",
        file_path="uploads/cbc.pdf",
        mime_type="application/pdf",
        file_size_bytes=1234,
        upload_status="uploaded",
    )
    db_session.add(rec)
    await db_session.commit()
    await db_session.refresh(rec)

    resp = await client.put(
        f"/api/v1/records/{rec.id}",
        json={"title": "Updated CBC", "description": "Fasting sample", "issued_date": "2026-12-10"},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["title"] == "Updated CBC"
    assert body["description"] == "Fasting sample"
    assert body["issued_date"] == "2026-12-10"


@pytest.mark.asyncio
async def test_abha_endpoints_removed(client: AsyncClient):
    resp = await client.get("/api/v1/abha/profile/1")
    assert resp.status_code == 404
