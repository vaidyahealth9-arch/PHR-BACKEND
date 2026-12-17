from datetime import datetime, timedelta, timezone
import pytest
import models
from main import auth_lifecycle


async def create_user(db_session, phone: str):
    user = models.PhrUser(
        first_name="Test",
        last_name="User",
        contact_phone=phone,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.mark.asyncio
async def test_send_verify_and_me_flow(client, db_session):
    phone = "9800122899"
    await create_user(db_session, phone)

    send_response = await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})
    assert send_response.status_code == 200

    verify_response = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": f"mock-firebase-token:{phone}"},
    )
    assert verify_response.status_code == 200

    token_payload = verify_response.json()
    assert token_payload["token_type"] == "bearer"
    assert token_payload["access_token"]
    assert token_payload["refresh_token"]

    me_response = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {token_payload['access_token']}"},
    )
    assert me_response.status_code == 200


@pytest.mark.asyncio
async def test_send_verify_otp_direct_flow(client, db_session):
    phone = "9000000003"
    await create_user(db_session, phone)

    send_response = await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})
    assert send_response.status_code == 200

    # Get the OTP generated in development/testing mode (which will be "123456" as per the new main.py)
    verify_response = await client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": phone, "otp": "123456"},
    )
    assert verify_response.status_code == 200
    token_payload = verify_response.json()
    assert token_payload["token_type"] == "bearer"
    assert token_payload["access_token"]
    assert token_payload["refresh_token"]


@pytest.mark.asyncio
async def test_invalid_otp_locks_after_max_attempts(client, db_session):
    phone = "9000000001"
    await create_user(db_session, phone)

    await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})

    for attempt in range(1, 6):
        response = await client.post(
            "/api/v1/auth/verify-otp",
            json={"phone_number": phone, "otp": "000000"},
        )
        if attempt < 5:
            assert response.status_code == 400
        else:
            assert response.status_code == 429
            assert response.json()["error"]["code"] == "OTP_VERIFICATION_LOCKED"


@pytest.mark.asyncio
async def test_expired_otp_rejected(client, db_session):
    phone = "9000000002"
    await create_user(db_session, phone)

    await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})

    auth_lifecycle.otp_records[phone].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    response = await client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": phone, "otp": "123456"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "OTP_EXPIRED"



@pytest.mark.asyncio
async def test_refresh_token_rotation(client, db_session):
    phone = "9800122899"
    await create_user(db_session, phone)

    await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})
    verify_response = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": f"mock-firebase-token:{phone}"},
    )
    payload = verify_response.json()

    refresh_response = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": payload["refresh_token"]},
    )
    assert refresh_response.status_code == 200
    new_payload = refresh_response.json()
    assert new_payload["refresh_token"] != payload["refresh_token"]

    reused_response = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": payload["refresh_token"]},
    )
    assert reused_response.status_code == 401
    assert reused_response.json()["error"]["code"] == "TOKEN_REVOKED"


@pytest.mark.asyncio
async def test_logout_revokes_access_and_refresh_tokens(client, db_session):
    phone = "9800122899"
    await create_user(db_session, phone)

    await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})
    verify_response = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": f"mock-firebase-token:{phone}"},
    )
    payload = verify_response.json()

    logout_response = await client.post(
        "/api/v1/auth/logout",
        json={"refresh_token": payload["refresh_token"]},
        headers={"Authorization": f"Bearer {payload['access_token']}"},
    )
    assert logout_response.status_code == 200

    me_response = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {payload['access_token']}"},
    )
    assert me_response.status_code == 401

    refresh_response = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": payload["refresh_token"]},
    )
    assert refresh_response.status_code == 401


@pytest.mark.asyncio
async def test_login_password_flow(client, db_session):
    phone = "9800122898"
    password = "SecurePassword123!"
    
    # 1. Signup with password
    signup_resp = await client.post(
        "/api/v1/auth/signup",
        json={
            "first_name": "Password",
            "last_name": "Tester",
            "contact_phone": phone,
            "contact_email": "tester@example.com",
            "password": password
        }
    )
    assert signup_resp.status_code in [200, 201]


    # 2. Login with phone + password
    login_resp = await client.post(
        "/api/v1/auth/login-password",
        json={"identifier": phone, "password": password}
    )
    assert login_resp.status_code == 200
    payload = login_resp.json()
    assert payload["access_token"]
    assert payload["token_type"] == "bearer"

    # 3. Login with email + password
    login_email_resp = await client.post(
        "/api/v1/auth/login-password",
        json={"identifier": "tester@example.com", "password": password}
    )
    assert login_email_resp.status_code == 200

    # 4. Invalid password returns 401
    invalid_resp = await client.post(
        "/api/v1/auth/login-password",
        json={"identifier": phone, "password": "WrongPassword"}
    )
    assert invalid_resp.status_code == 401


@pytest.mark.asyncio
async def test_generate_access_code_flow(client, db_session):
    phone = "9812345678"
    await create_user(db_session, phone)

    send_response = await client.post("/api/v1/auth/send-otp", json={"phone_number": phone})
    assert send_response.status_code == 200

    verify_response = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": f"mock-firebase-token:{phone}"},
    )
    assert verify_response.status_code == 200

    token_payload = verify_response.json()
    access_token = token_payload["access_token"]

    # Generate access code
    resp = await client.post(
        "/api/v1/auth/users/access-code/generate",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "code" in data
    assert "expires_at" in data


@pytest.mark.asyncio
async def test_direct_otp_endpoints_disabled_in_production(client, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")

    send_resp = await client.post("/api/v1/auth/send-otp", json={"phone_number": "9800122899"})
    assert send_resp.status_code == 403
    assert send_resp.json()["error"]["code"] == "OTP_ENDPOINT_DISABLED"

    verify_resp = await client.post(
        "/api/v1/auth/verify-otp",
        json={"phone_number": "9800122899", "otp": "123456"},
    )
    assert verify_resp.status_code == 403
    assert verify_resp.json()["error"]["code"] == "OTP_ENDPOINT_DISABLED"

    mock_fb_resp = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": "mock-firebase-token:9800122899"},
    )
    assert mock_fb_resp.status_code == 400
    assert mock_fb_resp.json()["error"]["code"] == "INVALID_FIREBASE_TOKEN"


@pytest.mark.asyncio
async def test_set_and_reset_password_with_otp_verification(client, db_session):
    phone = "9800122899"
    await create_user(db_session, phone)

    verify_response = await client.post(
        "/api/v1/auth/verify-firebase-token",
        json={"id_token": f"mock-firebase-token:{phone}"},
    )
    assert verify_response.status_code == 200
    access_token = verify_response.json()["access_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    me_before = await client.get("/api/v1/auth/me", headers=headers)
    assert me_before.status_code == 200
    assert me_before.json()["has_password"] is False

    # Add password after OTP verification
    set_resp = await client.post(
        "/api/v1/auth/set-password",
        headers=headers,
        json={
            "password": "secret123",
            "firebase_id_token": f"mock-firebase-token:{phone}",
        },
    )
    assert set_resp.status_code == 200

    me_after = await client.get("/api/v1/auth/me", headers=headers)
    assert me_after.status_code == 200
    assert me_after.json()["has_password"] is True

    # Verify login works with the newly added password
    login_resp = await client.post(
        "/api/v1/auth/login-password",
        json={"identifier": phone, "password": "secret123"},
    )
    assert login_resp.status_code == 200

    # Reject mismatched phone OTP token
    mismatch_resp = await client.post(
        "/api/v1/auth/set-password",
        headers=headers,
        json={
            "password": "newpass123",
            "firebase_id_token": "mock-firebase-token:9999999999",
        },
    )
    assert mismatch_resp.status_code == 403

    # Reset password with matching OTP token
    reset_resp = await client.post(
        "/api/v1/auth/set-password",
        headers=headers,
        json={
            "password": "newpass123",
            "firebase_id_token": f"mock-firebase-token:{phone}",
        },
    )
    assert reset_resp.status_code == 200

    relogin_resp = await client.post(
        "/api/v1/auth/login-password",
        json={"identifier": phone, "password": "newpass123"},
    )
    assert relogin_resp.status_code == 200


