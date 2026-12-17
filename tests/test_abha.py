import pytest

import auth
import models


async def _create_user(db_session, phone: str):
    user = models.PhrUser(first_name="Abha", last_name="User", contact_phone=phone)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


def _build_access_token(user: models.PhrUser):
    return auth.create_access_token(
        {
            "sub": user.contact_phone,
            "user_id": str(user.id),
            "name": f"{user.first_name or ''} {user.last_name or ''}".strip() or "User",
        }
    )


@pytest.mark.asyncio
async def test_abha_link_and_consent_lifecycle(client, db_session):
    user = await _create_user(db_session, "8333009911")
    token = _build_access_token(user)
    headers = {"Authorization": f"Bearer {token}"}

    prof_res = await client.get("/api/v1/profiles", headers=headers)
    assert prof_res.status_code == 200
    profile_id = prof_res.json()[0]["id"]

    # Initially unlinked
    initial = await client.get(f"/api/v1/abha/profile/{profile_id}", headers=headers)
    assert initial.status_code == 200
    assert initial.json()["linked"] is False

    # Reject invalid ABHA address
    bad_link = await client.post(
        "/api/v1/abha/link",
        headers=headers,
        json={"profile_id": profile_id, "abha_address": "invalid-address"},
    )
    assert bad_link.status_code == 400

    # Link valid ABHA address + 14-digit number (stored masked)
    link_res = await client.post(
        "/api/v1/abha/link",
        headers=headers,
        json={
            "profile_id": profile_id,
            "abha_address": "patient.test@abdm",
            "abha_number": "12-3456-7890-1234",
        },
    )
    assert link_res.status_code == 200
    assert link_res.json()["linked"] is True
    assert link_res.json()["abha_address"] == "patient.test@abdm"
    assert link_res.json()["abha_number_masked"] == "XX-XXXX-XXXX-1234"

    # Create ABDM consent artefact
    consent_res = await client.post(
        "/api/v1/abha/consents",
        headers=headers,
        json={
            "profile_id": profile_id,
            "hiu_name": "Apollo Clinic",
            "purpose": "Care Management",
            "hi_types": ["DiagnosticReport"],
            "date_from": "2025-01-01",
            "date_to": "2026-01-01",
            "duration_hours": 24,
        },
    )
    assert consent_res.status_code == 200
    consent_id = consent_res.json()["id"]
    assert consent_res.json()["status"] == "granted"

    # Revoke consent
    revoke_res = await client.post(f"/api/v1/abha/consents/{consent_id}/revoke", headers=headers)
    assert revoke_res.status_code == 200
    assert revoke_res.json()["status"] == "revoked"

    # Unlink ABHA
    unlink_res = await client.delete(f"/api/v1/abha/link/{profile_id}", headers=headers)
    assert unlink_res.status_code == 200
    assert unlink_res.json()["linked"] is False
