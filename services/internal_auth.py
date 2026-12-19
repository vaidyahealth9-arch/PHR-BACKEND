"""Internal service-to-service auth and phone normalization helpers."""

from __future__ import annotations

import asyncio
import hmac
import os

from fastapi import HTTPException, Request, status
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token


def mask_phone(value: str | None) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) <= 4:
        return "****"
    return f"***{digits[-4:]}"


def normalize_mobile(value: str | None) -> str | None:
    if not value:
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return None
    return digits[-10:] if len(digits) >= 10 else digits


def is_production() -> bool:
    return os.getenv("ENVIRONMENT", "development").strip().lower() in {"prod", "production"}


def is_internal_cloud_auth_enabled() -> bool:
    auth_mode = os.getenv("INTERNAL_AUTH_MODE", "auto").strip().lower()
    if auth_mode == "oidc":
        return True
    if auth_mode == "local":
        return False
    return is_production()


def get_allowed_internal_service_accounts() -> set[str]:
    raw = os.getenv("INTERNAL_ALLOWED_SERVICE_ACCOUNTS", "")
    return {email.strip().lower() for email in raw.split(",") if email.strip()}


async def authorize_internal_request(request: Request, target_mobile: str | None = None) -> None:
    """Verify internal caller identity (OIDC in prod, constant-time secret in local) and patient scope."""
    expected_mobile = normalize_mobile(target_mobile)
    caller_mobile = normalize_mobile(request.headers.get("X-User-Mobile"))
    if expected_mobile and caller_mobile != expected_mobile:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "INTERNAL_PATIENT_SCOPE_VIOLATION",
                "message": "Caller is not authorized for the requested patient scope",
            },
        )

    if is_internal_cloud_auth_enabled():
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "INTERNAL_AUTH_MISSING", "message": "Missing bearer token"},
            )

        token = auth_header.split(" ", 1)[1].strip()
        audience = (
            os.getenv("PHR_SERVICE_URL_CLOUD")
            or os.getenv("PHR_SERVICE_URL")
            or str(request.base_url).rstrip("/")
        )
        try:
            payload = await asyncio.to_thread(
                google_id_token.verify_oauth2_token,
                token,
                google_requests.Request(),
                audience=audience,
            )
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "INTERNAL_AUTH_INVALID", "message": "Invalid service token"},
            )

        caller_email = str(payload.get("email") or "").strip().lower()
        allowed_accounts = get_allowed_internal_service_accounts()
        if not allowed_accounts:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": "INTERNAL_AUTH_NOT_CONFIGURED",
                    "message": "INTERNAL_ALLOWED_SERVICE_ACCOUNTS must be configured in OIDC mode",
                },
            )
        if caller_email not in allowed_accounts:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "INTERNAL_CALLER_NOT_ALLOWED",
                    "message": "Calling service account is not authorized",
                },
            )
        return

    expected_secret = os.getenv("INTERNAL_SECRET_KEY", "").strip()
    if not expected_secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "INTERNAL_AUTH_NOT_CONFIGURED",
                "message": "INTERNAL_SECRET_KEY is not configured",
            },
        )

    provided_secret = request.headers.get("X-Internal-Secret", "").strip()
    if not hmac.compare_digest(provided_secret, expected_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INTERNAL_AUTH_INVALID", "message": "Invalid internal secret"},
        )
