import asyncio
from datetime import date, datetime, timedelta, timezone
import hmac
import logging
import os
import re
import secrets
import string
import time
import uuid
from typing import Literal, Optional, List

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import OAuth2PasswordBearer, HTTPAuthorizationCredentials, HTTPBearer
from fastapi.templating import Jinja2Templates

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from jose import JWTError
from sqlalchemy import and_, func
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.future import select
from starlette.exceptions import HTTPException as StarletteHTTPException

import auth
import crud
import models
import schemas
from integrations import lims_client
from ocr_service import build_ocr_artifacts, infer_issued_date, infer_record_type, infer_tags
from auth_lifecycle import AuthLifecycleManager, OTPPolicy
from database import SessionLocal, engine, get_db
from record_storage import build_record_storage
from firebase_service import verify_firebase_id_token
from middleware.security import rate_limit_middleware, security_headers_middleware
from routers.checkin import router as checkin_router
from routers.health import router as health_router, APP_STARTED_AT
from services.internal_auth import (
    authorize_internal_request as _authorize_internal_request,
    get_allowed_internal_service_accounts as _get_allowed_internal_service_accounts,
    is_internal_cloud_auth_enabled as _is_internal_cloud_auth_enabled,
    is_production as _is_production,
    mask_phone as _mask_phone,
    normalize_mobile as _normalize_mobile,
)

_pdf_semaphore = asyncio.Semaphore(max(1, int(os.getenv("PDF_MAX_CONCURRENCY", "2"))))
_background_tasks: set[asyncio.Task] = set()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _get_cors_origins() -> list[str]:
    raw_origins = os.getenv("CORS_ALLOW_ORIGINS", "").strip()
    if raw_origins:
        return [origin.strip() for origin in raw_origins.split(",") if origin.strip()]
    return ["http://localhost:5173", "http://localhost:3000", "http://127.0.0.1:5173"]


record_storage = build_record_storage()

app = FastAPI(title="PHR Backend API", version="1.0")
app.include_router(health_router)
app.include_router(checkin_router)
app.middleware("http")(security_headers_middleware)
app.middleware("http")(rate_limit_middleware)


@app.on_event("startup")
async def startup_event():
    env = os.getenv("ENVIRONMENT", "development").lower()
    auto_create = os.getenv(
        "AUTO_CREATE_TABLES",
        "true" if env in {"development", "dev", "testing", "test"} else "false",
    ).lower() == "true"
    if auto_create:
        # Automatically create database tables in dev/test when Alembic is not used.
        # Production schema changes must be applied via `alembic upgrade head` pre-deploy.
        async with engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)


@app.on_event("shutdown")
async def shutdown_event():
    await lims_client.close_lims_client()


# CORS Configuration - Allow frontend to make requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)



auth_lifecycle = AuthLifecycleManager(
    policy=OTPPolicy(
        otp_ttl_seconds=int(os.getenv("OTP_TTL_SECONDS", "300")),
        resend_cooldown_seconds=int(os.getenv("OTP_RESEND_COOLDOWN_SECONDS", "30")),
        max_sends_per_hour=int(os.getenv("OTP_MAX_SENDS_PER_HOUR", "5")),
        max_verify_attempts=int(os.getenv("OTP_MAX_VERIFY_ATTEMPTS", "5")),
        verification_lock_minutes=int(os.getenv("OTP_VERIFICATION_LOCK_MINUTES", "15")),
    )
)


def _error_payload(
    request: Request,
    code: str,
    message: str,
    details: dict | list | str | None = None,
):
    payload = {
        "error": {
            "code": code,
            "message": message,
            "request_id": getattr(request.state, "request_id", "unknown"),
        }
    }
    if details is not None:
        payload["error"]["details"] = details
    return payload


@app.middleware("http")
async def request_id_logging_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id

    logger.info(
        "request_start request_id=%s method=%s path=%s",
        request_id,
        request.method,
        request.url.path,
    )

    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id

    logger.info(
        "request_end request_id=%s method=%s path=%s status=%s",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
    )
    return response


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        detail = detail["error"]

    if isinstance(detail, dict):
        code = str(detail.get("code", f"HTTP_{exc.status_code}"))
        message = str(detail.get("message", "Request failed"))
        details = detail.get("details")
    else:
        code = f"HTTP_{exc.status_code}"
        message = str(detail)
        details = None

    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(request, code=code, message=message, details=details),
        headers=exc.headers,
    )


@app.exception_handler(StarletteHTTPException)
async def starlette_http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        code = str(detail.get("code", f"HTTP_{exc.status_code}"))
        message = str(detail.get("message", "Request failed"))
        details = detail.get("details")
    else:
        code = f"HTTP_{exc.status_code}"
        message = str(detail)
        details = None

    return JSONResponse(
        status_code=exc.status_code,
        content=_error_payload(request, code=code, message=message, details=details),
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=_error_payload(
            request,
            code="VALIDATION_ERROR",
            message="Invalid request payload",
            details=exc.errors(),
        ),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled server error: %s", exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=_error_payload(
            request,
            code="INTERNAL_SERVER_ERROR",
            message="An unexpected error occurred",
        ),
    )



@app.post("/api/v1/auth/signup", response_model=schemas.UserProfile)
async def signup(user: schemas.UserCreate, db: Session = Depends(get_db)):
    normalized_phone = _normalize_mobile(user.contact_phone) or user.contact_phone.strip()
    db_user = await crud.get_user_by_phone(db, phone_number=normalized_phone)
    if db_user:
        raise HTTPException(
            status_code=400,
            detail={"code": "USER_ALREADY_EXISTS", "message": "User with this phone number already exists"},
        )
    normalized_user = user.model_copy(update={"contact_phone": normalized_phone})
    return await crud.create_user(db=db, user=normalized_user)


@app.post("/api/v1/auth/login-password", response_model=schemas.Token)
async def login_password(request: schemas.PasswordLoginRequest, db: Session = Depends(get_db)):
    db_user = await crud.get_user_by_email_or_phone(db, identifier=request.identifier)
    if not db_user:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_CREDENTIALS", "message": "Invalid phone/email or password"},
        )
    
    if not db_user.password_hash or not crud.verify_password(request.password, db_user.password_hash):
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_CREDENTIALS", "message": "Invalid phone/email or password"},
        )

    full_name = db_user.first_name or ""
    if db_user.last_name:
        full_name = f"{full_name} {db_user.last_name}".strip()
    if not full_name:
        full_name = "User"

    access_token = auth.create_access_token(
        data={
            "sub": db_user.contact_phone,
            "user_id": str(db_user.id),
            "name": full_name,
        }
    )
    refresh_token = auth.create_refresh_token(
        data={
            "sub": db_user.contact_phone,
            "user_id": str(db_user.id),
            "name": full_name,
        }
    )
    return {"access_token": access_token, "refresh_token": refresh_token, "token_type": "bearer"}


@app.post("/api/v1/auth/send-otp", response_model=schemas.SendOTPRequest)
async def send_otp(request: schemas.SendOTPRequest, db: Session = Depends(get_db)):
    if _is_production():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "OTP_ENDPOINT_DISABLED",
                "message": "Direct OTP endpoints are disabled in production. Use Firebase Phone Auth.",
            },
        )
    db_user = await crud.get_user_by_phone(db, phone_number=request.phone_number)
    if not db_user:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found"},
        )

    allowed, error = auth_lifecycle.can_send_otp(request.phone_number)
    if not allowed:
        raise HTTPException(status_code=429, detail=error)
    
    # Generate 6-digit OTP (cryptographic 6-digit for real numbers, 123456 for test numbers/pytest)
    if (request.phone_number in ["9800122899", "1231231231", "9000000003"]) or (os.getenv("ENVIRONMENT") == "testing"):
        otp = "123456"
    else:
        otp = f"{secrets.randbelow(900000) + 100000}"

    auth_lifecycle.issue_otp(request.phone_number, otp)
    
    # Store OTP in database
    db_user.otp = otp
    await db.commit()

    logger.info(f"OTP request authorized for user: {_mask_phone(request.phone_number)}")
    return {"phone_number": request.phone_number}




def _extract_verified_phone_from_firebase_token(id_token: str) -> str:
    """Verify a Firebase ID token (or explicitly enabled dev/test mock token) and return normalized phone."""
    env = os.getenv("ENVIRONMENT", "development").strip().lower()
    allow_mock = os.getenv("ALLOW_MOCK_FIREBASE_AUTH", "false").strip().lower() == "true"
    if allow_mock and env in {"development", "dev", "testing", "test"} and id_token.startswith("mock-firebase-token:"):
        parts = id_token.split(":")
        phone = parts[1] if len(parts) > 1 else "9800122899"
        decoded_token = {"phone_number": f"+91{phone}"}
    else:
        decoded_token = verify_firebase_id_token(id_token)
        if not decoded_token:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_FIREBASE_TOKEN", "message": "Invalid or expired verification token"},
            )

    fb_phone = decoded_token.get("phone_number")
    if not fb_phone:
        raise HTTPException(
            status_code=400,
            detail={"code": "PHONE_NOT_FOUND_IN_TOKEN", "message": "Phone number not found in token"},
        )

    normalized_phone = _normalize_mobile(fb_phone)
    if not normalized_phone:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_PHONE_NUMBER", "message": "Invalid phone number format"},
        )
    return normalized_phone


@app.post("/api/v1/auth/verify-firebase-token", response_model=schemas.Token)
async def verify_firebase_token(request: schemas.VerifyFirebaseTokenRequest, db: Session = Depends(get_db)):
    normalized_phone = _extract_verified_phone_from_firebase_token(request.id_token)

    db_user = await crud.get_user_by_phone(db, phone_number=normalized_phone)
    if not db_user:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found for this verified phone number"},
        )

    # Build user's full name
    full_name = db_user.first_name or ""
    if db_user.last_name:
        full_name = f"{full_name} {db_user.last_name}".strip()
    if not full_name:
        full_name = "User"

    access_token = auth.create_access_token(
        data={
            "sub": db_user.contact_phone,
            "user_id": str(db_user.id),
            "name": full_name,
        }
    )
    refresh_token = auth.create_refresh_token(
        data={
            "sub": db_user.contact_phone,
            "user_id": str(db_user.id),
            "name": full_name,
        }
    )
    return {"access_token": access_token, "refresh_token": refresh_token, "token_type": "bearer"}


@app.post("/api/v1/auth/verify-otp", response_model=schemas.Token)
async def verify_otp(request: schemas.VerifyOTPRequest, db: Session = Depends(get_db)):
    if _is_production():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "OTP_ENDPOINT_DISABLED",
                "message": "Direct OTP endpoints are disabled in production. Use Firebase Phone Auth.",
            },
        )
    normalized_phone = _normalize_mobile(request.phone_number)
    if not normalized_phone:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_PHONE_NUMBER", "message": "Invalid phone number format"},
        )

    db_user = await crud.get_user_by_phone(db, phone_number=normalized_phone)
    if not db_user:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found"},
        )

    otp_verified, otp_error = auth_lifecycle.verify_otp(normalized_phone, request.otp)
    if not otp_verified:
        status_code = 429 if otp_error and otp_error.get("code") == "OTP_VERIFICATION_LOCKED" else 400
        raise HTTPException(status_code=status_code, detail=otp_error)

    # Clear the OTP after successful verification
    db_user.otp = None
    await db.commit()

    # Build user's full name
    full_name = db_user.first_name or ""
    if db_user.last_name:
        full_name = f"{full_name} {db_user.last_name}".strip()
    if not full_name:
        full_name = "User"

    access_token = auth.create_access_token(
        data={
            "sub": db_user.contact_phone,
            "user_id": str(db_user.id),
            "name": full_name,
        }
    )
    refresh_token = auth.create_refresh_token(
        data={
            "sub": db_user.contact_phone,
            "user_id": str(db_user.id),
            "name": full_name,
        }
    )
    return {"access_token": access_token, "refresh_token": refresh_token, "token_type": "bearer"}


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")
optional_bearer = HTTPBearer(auto_error=False)


async def _is_jti_revoked(db: Session, jti: str | None) -> bool:
    if not jti:
        return False
    if auth_lifecycle.is_token_revoked(jti):
        return True
    try:
        res = await db.execute(select(models.RevokedToken.id).where(models.RevokedToken.jti == jti))
        if res.scalar_one_or_none() is not None:
            auth_lifecycle.revoke_token_jti(jti)
            return True
    except Exception as exc:
        logger.warning("JTI revocation DB lookup failed for jti=%s: %s", jti, exc)
    return False


async def _revoke_jti(db: Session, jti: str | None, exp: int | float | None = None) -> None:
    if not jti:
        return
    auth_lifecycle.revoke_token_jti(jti)
    try:
        existing = await db.execute(select(models.RevokedToken.id).where(models.RevokedToken.jti == jti))
        if existing.scalar_one_or_none() is None:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            expires_at = datetime.fromtimestamp(exp, tz=timezone.utc).replace(tzinfo=None) if exp else None
            db.add(models.RevokedToken(jti=jti, revoked_at=now, expires_at=expires_at))
            await db.commit()
    except Exception:
        await db.rollback()


@app.post("/api/v1/auth/refresh")
async def refresh_token(request: schemas.RefreshTokenRequest, db: Session = Depends(get_db)):
    try:
        payload = auth.decode_token(request.refresh_token)
    except JWTError:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_REFRESH_TOKEN", "message": "Invalid refresh token"},
        )

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_TOKEN_TYPE", "message": "Expected refresh token"},
        )

    jti = payload.get("jti")
    if await _is_jti_revoked(db, jti):
        raise HTTPException(
            status_code=401,
            detail={"code": "TOKEN_REVOKED", "message": "Refresh token has been revoked"},
        )

    phone_number: str | None = payload.get("sub")
    if not phone_number:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_REFRESH_TOKEN", "message": "Invalid token subject"},
        )

    db_user = await crud.get_user_by_phone(db, phone_number=phone_number)
    if not db_user:
        raise HTTPException(
            status_code=401,
            detail={"code": "USER_NOT_FOUND", "message": "User not found for refresh token"},
        )

    full_name = db_user.first_name or ""
    if db_user.last_name:
        full_name = f"{full_name} {db_user.last_name}".strip()
    if not full_name:
        full_name = "User"

    # Rotate refresh token
    await _revoke_jti(db, jti, payload.get("exp"))

    new_access_token = auth.create_access_token(
        data={"sub": db_user.contact_phone, "user_id": str(db_user.id), "name": full_name}
    )
    new_refresh_token = auth.create_refresh_token(
        data={"sub": db_user.contact_phone, "user_id": str(db_user.id), "name": full_name}
    )

    return {
        "access_token": new_access_token,
        "refresh_token": new_refresh_token,
        "token_type": "bearer",
    }


@app.post("/api/v1/auth/logout")
async def logout(
    request: schemas.LogoutRequest,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer),
    db: Session = Depends(get_db),
):
    # Revoke access token (if provided)
    if credentials and credentials.credentials:
        try:
            access_payload = auth.decode_token(credentials.credentials)
            await _revoke_jti(db, access_payload.get("jti"), access_payload.get("exp"))
        except JWTError:
            pass

    # Revoke refresh token (if provided)
    if request.refresh_token:
        try:
            refresh_payload = auth.decode_token(request.refresh_token)
            await _revoke_jti(db, refresh_payload.get("jti"), refresh_payload.get("exp"))
        except JWTError:
            pass

    return {"message": "Logged out"}


async def get_current_user(
    token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)
):
    credentials_exception = HTTPException(
        status_code=401,
        detail={"code": "UNAUTHORIZED", "message": "Could not validate credentials"},
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = auth.decode_token(token)
        if payload.get("type") != "access":
            raise credentials_exception

        if await _is_jti_revoked(db, payload.get("jti")):
            raise HTTPException(
                status_code=401,
                detail={"code": "TOKEN_REVOKED", "message": "Access token has been revoked"},
                headers={"WWW-Authenticate": "Bearer"},
            )

        phone_number: str = payload.get("sub")
        if phone_number is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    user = await crud.get_user_by_phone(db, phone_number=phone_number)
    if user is None:
        raise credentials_exception
    return user


@app.post("/api/v1/auth/set-password")
async def set_password(
    request: schemas.SetPasswordRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if request.firebase_id_token:
        verified_phone = _extract_verified_phone_from_firebase_token(request.firebase_id_token)
        user_phone = _normalize_mobile(current_user.contact_phone or "")
        if not user_phone or verified_phone != user_phone:
            raise HTTPException(
                status_code=403,
                detail={"code": "PHONE_MISMATCH", "message": "Verified phone number does not match this account"},
            )
    elif current_user.password_hash:
        if not request.current_password or not crud.verify_password(request.current_password, current_user.password_hash):
            raise HTTPException(
                status_code=403,
                detail={"code": "REAUTH_REQUIRED", "message": "Current password or OTP verification is required to change password"},
            )

    if not request.password or len(request.password) < 6:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_PASSWORD", "message": "Password must be at least 6 characters long"},
        )

    current_user.password_hash = crud.hash_password(request.password)
    current_user.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    return {"message": "Password updated successfully"}



def _to_user_profile_response(user: models.PhrUser) -> schemas.UserProfile:
    full_name = user.first_name or ""
    if user.middle_name:
        full_name = f"{full_name} {user.middle_name}".strip()
    if user.last_name:
        full_name = f"{full_name} {user.last_name}".strip()
    if not full_name:
        full_name = "User"

    age = None
    if user.date_of_birth:
        today = datetime.now().date()
        age = today.year - user.date_of_birth.year
        if (today.month, today.day) < (user.date_of_birth.month, user.date_of_birth.day):
            age -= 1

    return schemas.UserProfile(
        id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        middle_name=user.middle_name,
        gender=user.gender,
        date_of_birth=user.date_of_birth,
        contact_phone=user.contact_phone,
        contact_email=user.contact_email,
        address_line1=user.address_line1,
        address_line2=user.address_line2,
        city=user.city,
        state=user.state,
        postal_code=user.postal_code,
        country=user.country,
        full_name=full_name,
        age=age,
        has_password=bool(user.password_hash),
    )


@app.get("/api/v1/auth/me", response_model=schemas.UserProfile)
async def get_current_user_profile(
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get the current logged-in user's profile"""
    primary_profile = await crud.ensure_primary_profile(db, current_user)
    response_data = _to_user_profile_response(current_user)
    response_data.blood_group = primary_profile.blood_group
    return response_data


@app.put("/api/v1/auth/me", response_model=schemas.UserProfile)
async def update_current_user_profile(
    payload: schemas.UserProfileUpdateRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    updated_user = await crud.update_user_profile(db, current_user, payload)
    primary_profile = await crud.ensure_primary_profile(db, updated_user)
    response_data = _to_user_profile_response(updated_user)
    response_data.blood_group = primary_profile.blood_group
    return response_data


@app.post("/api/v1/auth/users/access-code/generate", response_model=schemas.AccessCodeResponse)
async def generate_user_access_code(
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a temporary 5-minute single-use access code for profile pre-filling in LIMS."""
    db_code = await crud.generate_access_code(db, user_id=current_user.id)
    return schemas.AccessCodeResponse(
        code=db_code.code,
        expires_at=db_code.expires_at.replace(tzinfo=timezone.utc)
    )





def _to_profile_summaries(profiles: List[models.Profile]) -> List[schemas.ProfileSummary]:
    return [
        schemas.ProfileSummary(
            id=str(p.id),
            full_name=p.full_name,
            relationship=(p.relationship_type or "other").lower(),
            is_primary=bool(p.is_primary),
            owner_user_id=p.owner_user_id,
            date_of_birth=p.date_of_birth,
            gender=p.gender,
            blood_group=p.blood_group,
        )
        for p in profiles
    ]


@app.get("/api/v1/auth/users/by-access-code/{code}", response_model=schemas.UserProfileWithProfiles)
async def get_user_by_access_code(
    request: Request,
    code: str,
    mobile: str = Query(..., description="Mobile number associated with the access code"),
    db: Session = Depends(get_db),
):
    """Internal endpoint for LIMS to fetch user profile details using a validated access code."""
    # Authorize internal service account request and enforce patient scope
    await _authorize_internal_request(request, target_mobile=mobile)

    db_user = await crud.validate_and_use_access_code(db, code=code, mobile=mobile)
    if not db_user:
        raise HTTPException(
            status_code=404,
            detail={"code": "INVALID_OR_EXPIRED_CODE", "message": "Access code is invalid, expired, or already used for this mobile number."},
        )

    base_profile = _to_user_profile_response(db_user)
    owned_profiles = await crud.list_owned_profiles(db, db_user)
    return schemas.UserProfileWithProfiles(
        **base_profile.model_dump(),
        profiles=_to_profile_summaries(owned_profiles),
    )

@app.get("/api/v1/auth/users/by-phone/{phone_number}", response_model=schemas.UserProfileWithProfiles)
async def get_user_by_phone_number(
    request: Request,
    phone_number: str,
    db: Session = Depends(get_db),
):
    """Integration endpoint for LIMS to fetch PHR user details by mobile number."""
    await _authorize_internal_request(request, target_mobile=phone_number)

    db_user = await crud.get_user_by_phone(db, phone_number=phone_number)
    if not db_user:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found with this phone number"},
        )

    base_profile = _to_user_profile_response(db_user)
    owned_profiles = await crud.list_owned_profiles(db, db_user)
    return schemas.UserProfileWithProfiles(
        **base_profile.model_dump(),
        profiles=_to_profile_summaries(owned_profiles),
    )


async def _get_profile_by_id_or_primary(
    db: Session,
    current_user: models.PhrUser,
    profile_id: Optional[str] = None
) -> Optional[models.Profile]:
    if profile_id:
        try:
            p_id = int(profile_id)
            return await crud.get_profile_if_accessible(db, p_id, current_user)
        except ValueError:
            return None
    # Default to primary profile
    profiles = await crud.list_accessible_profiles(db, current_user)
    return next((p for p in profiles if p.is_primary), None)


@app.get("/api/v1/linked/lims/reports")
async def get_linked_lims_reports(
    profile_id: Optional[str] = Query(default=None),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Fetch LIMS reports for the current PHR user based on mobile number matching"""
    logger.info(f"API CALL: get_linked_lims_reports for {_mask_phone(current_user.contact_phone)}, profile_id={profile_id}")
    profile = await _get_profile_by_id_or_primary(db, current_user, profile_id)
    if not profile:
        return []
    
    lims_reports = await lims_client.get_lims_reports(current_user.contact_phone)
    profile_name_lower = profile.full_name.lower().strip()
    return [
        r for r in lims_reports
        if r.get("patientName", "").lower().strip() == profile_name_lower
    ]


def _sanitize_filename_part(value: Optional[str], fallback: str = "na") -> str:
    if not value:
        return fallback
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or fallback


def _build_phr_record_filename(
    record_type: Optional[str],
    title: Optional[str],
    patient_name: Optional[str],
    issued_date: Optional[str],
    record_id: int,
    ext: str = ".pdf",
) -> str:
    parts = [
        _sanitize_filename_part(record_type, "Record"),
        _sanitize_filename_part(title, "Document"),
    ]
    if patient_name:
        parts.append(_sanitize_filename_part(patient_name, "Patient"))
    parts.append(_sanitize_filename_part(issued_date if issued_date and issued_date != "N/A" else None, "undated"))
    parts.append(f"REC{record_id}")
    normalized_ext = ext if ext.startswith(".") else f".{ext}"
    return "_".join(parts) + normalized_ext


@app.get("/api/v1/linked/lims/reports/{report_id}/pdf")
async def download_linked_lims_report_pdf(
    report_id: int,
    report_type: str = Query(default="regular", alias="report_type"),
    with_header: bool = Query(default=True, alias="with_header"),
    current_user: models.PhrUser = Depends(get_current_user),
):
    """Proxy the signed LIMS report PDF to the authenticated PHR user."""
    logger.info(f"API CALL: download_linked_lims_report_pdf for report_id={report_id}, user={_mask_phone(current_user.contact_phone)}")
    pdf_result = await lims_client.get_lims_report_pdf(
        report_id,
        current_user.contact_phone,
        report_type=report_type,
        with_header=with_header,
    )
    if not pdf_result:
        raise HTTPException(
            status_code=404,
            detail={"code": "REPORT_PDF_NOT_FOUND", "message": "Signed report PDF not available"},
        )

    if len(pdf_result) == 3:
        pdf_bytes, content_type, upstream_filename = pdf_result
    else:
        pdf_bytes, content_type = pdf_result
        upstream_filename = None

    resolved_filename = upstream_filename or f"LabReport_{report_id}_{_sanitize_filename_part(report_type, 'regular')}.pdf"
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type=content_type or "application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{resolved_filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/api/v1/linked/lims/bills")
async def get_linked_lims_bills(
    profile_id: Optional[str] = Query(default=None),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Fetch LIMS bills for the current PHR user based on mobile number matching"""
    logger.info(f"API CALL: get_linked_lims_bills for {_mask_phone(current_user.contact_phone)}, profile_id={profile_id}")
    profile = await _get_profile_by_id_or_primary(db, current_user, profile_id)
    patient_name = profile.full_name if profile else None
    return await lims_client.get_lims_bills(current_user.contact_phone, patient_name=patient_name)


@app.get("/api/v1/linked/lims/analyte-history")
async def get_linked_lims_analyte_history(
    profile_id: Optional[str] = Query(default=None),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Fetch LIMS analyte history for the current PHR user based on mobile number matching"""
    logger.info(f"API CALL: get_linked_lims_analyte_history for {_mask_phone(current_user.contact_phone)}, profile_id={profile_id}")
    profile = await _get_profile_by_id_or_primary(db, current_user, profile_id)
    patient_name = profile.full_name if profile else None
    res = await lims_client.get_lims_analyte_history(current_user.contact_phone, patient_name=patient_name)
    return res if res else {"tests": []}


def _to_profile_summary(profile: models.Profile) -> schemas.ProfileSummary:
    return schemas.ProfileSummary(
        id=str(profile.id),
        full_name=profile.full_name,
        relationship=profile.relationship_type,
        is_primary=bool(profile.is_primary),
        owner_user_id=profile.owner_user_id,
        date_of_birth=profile.date_of_birth,
        gender=profile.gender,
        blood_group=profile.blood_group,
    )


def _to_caregiver_permission_response(permission: models.ProfileCaregiver) -> schemas.CaregiverPermissionResponse:
    return schemas.CaregiverPermissionResponse(
        id=permission.id,
        profile_id=permission.profile_id,
        caregiver_user_id=permission.caregiver_user_id,
        caregiver_user_phone=permission.caregiver_user.contact_phone if permission.caregiver_user else None,
        can_view=bool(permission.can_view),
        can_edit=bool(permission.can_edit),
    )


def _split_csv_tags(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _to_ocr_response(record: models.UploadedRecord) -> schemas.OCRExtractionResponse:
    ocr = record.ocr_result
    analyte_rows = [
        schemas.ExtractedAnalyteSchema(
            analyte_name=a.analyte_name,
            value=a.value,
            numeric_value=float(a.numeric_value) if a.numeric_value is not None else None,
            unit=a.unit,
            reference_range=a.reference_range,
            status=a.status,
            test_name=a.test_name,
        )
        for a in (getattr(record, "analytes", None) or [])
    ]
    return schemas.OCRExtractionResponse(
        record_id=record.id,
        status=ocr.status if ocr else "pending",
        extracted_record_type=ocr.extracted_record_type if ocr else None,
        extracted_title=ocr.extracted_title if ocr else None,
        extracted_issued_date=ocr.extracted_issued_date if ocr else None,
        extracted_source_facility=ocr.extracted_source_facility if ocr else None,
        extracted_source_doctor=ocr.extracted_source_doctor if ocr else None,
        extracted_tags=_split_csv_tags(ocr.extracted_tags if ocr else None),
        analytes=analyte_rows,
        confidence=float(ocr.confidence) if ocr and ocr.confidence is not None else None,
        is_confirmed=bool(ocr.is_confirmed) if ocr else False,
        confirmed_tags=_split_csv_tags(ocr.confirmed_tags if ocr else None),
    )


UPLOAD_RECORD_ID_OFFSET = 1_000_000_000


def _encode_uploaded_record_order_id(uploaded_record_id: int) -> int:
    return UPLOAD_RECORD_ID_OFFSET + uploaded_record_id


def _decode_uploaded_record_order_id(order_id: int) -> int | None:
    if order_id >= UPLOAD_RECORD_ID_OFFSET and order_id < 2_000_000_000:
        return order_id - UPLOAD_RECORD_ID_OFFSET
    return None

LIMS_RECORD_ID_OFFSET = 2_000_000_000

def _encode_lims_record_order_id(lims_record_id: int) -> int:
    return LIMS_RECORD_ID_OFFSET + lims_record_id

def _decode_lims_record_order_id(order_id: int) -> int | None:
    if order_id >= LIMS_RECORD_ID_OFFSET:
        return order_id - LIMS_RECORD_ID_OFFSET
    return None

def _normalize_uploaded_record_id(record_id: int) -> int:

    decoded = _decode_uploaded_record_order_id(record_id)
    return decoded if decoded is not None else record_id


def _record_date_sort_value(record: schemas.Record) -> datetime:
    raw = record.date
    if not raw:
        return datetime.min
    try:
        normalized = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return dt.replace(tzinfo=None)
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(raw), datetime.min.time())
        except ValueError:
            return datetime.min


def _to_uploaded_record_response(record: models.UploadedRecord) -> schemas.Record:
    confirmed_tags = _split_csv_tags(record.ocr_result.confirmed_tags) if record.ocr_result else []
    extracted_tags = _split_csv_tags(record.ocr_result.extracted_tags) if record.ocr_result else []
    tags = confirmed_tags or extracted_tags
    test_names = tags or ([record.title] if record.title else [record.file_name])
    source = record.source_facility or record.source_doctor or "Manual Upload"

    if record.issued_date:
        date_value = datetime.combine(record.issued_date, datetime.min.time()).isoformat()
    elif record.created_at:
        date_value = record.created_at.isoformat()
    else:
        date_value = datetime.now().isoformat()

    return schemas.Record(
        order_id=_encode_uploaded_record_order_id(record.id),
        display_id=f"UPL-{record.id}",
        date=date_value,
        lab_name=source,
        status=record.upload_status,
        test_names=test_names,
        metadata=schemas.RecordMetadata(
            record_type=record.record_type or "lab_report",
            source=source,
            source_type="lab",
            tags=tags,
        ),
    )


@app.get("/api/v1/profiles", response_model=list[schemas.ProfileSummary])
async def list_profiles(current_user: models.PhrUser = Depends(get_current_user), db: Session = Depends(get_db)):
    # Sync with LIMS to discover any new dependent profiles
    try:
        lims_reports = await lims_client.get_lims_reports(current_user.contact_phone)
        if lims_reports:
            # Get existing profiles to avoid duplicates
            existing_profiles_result = await db.execute(
                select(models.Profile).where(models.Profile.owner_user_id == current_user.id)
            )
            existing_profiles = existing_profiles_result.scalars().all()
            existing_names = {p.full_name.lower().strip() for p in existing_profiles}
            
            # Find new names from LIMS
            new_profiles_to_create = []
            seen_names_in_lims = set()
            
            for report in lims_reports:
                name = report.get("patientName", "").strip()
                name_lower = name.lower()
                if name and name_lower not in existing_names and name_lower not in seen_names_in_lims:
                    seen_names_in_lims.add(name_lower)
                    # Create new profile
                    relationship = (report.get("relationship") or "other").strip().lower()
                    if relationship not in schemas.ALLOWED_RELATIONSHIPS:
                        relationship = "other"
                    # If LIMS says relationship is "self" but we already have a primary, change it to "other"
                    if relationship == "self":
                        relationship = "other"
                        
                    new_profiles_to_create.append(
                        models.Profile(
                            owner_user_id=current_user.id,
                            full_name=name,
                            relationship_type=relationship,
                            is_primary=False,
                            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
                            updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
                        )
                    )
            
            if new_profiles_to_create:
                db.add_all(new_profiles_to_create)
                await db.commit()
                logger.info(f"Auto-created {len(new_profiles_to_create)} profiles from LIMS for {_mask_phone(current_user.contact_phone)}")
    except Exception as e:
        logger.error(f"Error syncing LIMS profiles: {str(e)}")

    profiles = await crud.list_accessible_profiles(db, current_user)
    return [_to_profile_summary(p) for p in profiles]


@app.get("/api/v1/profiles/{profile_id}", response_model=schemas.ProfileSummary)
async def get_profile(
    profile_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    return _to_profile_summary(profile)


@app.post("/api/v1/profiles", response_model=schemas.ProfileSummary, status_code=status.HTTP_201_CREATED)
async def create_profile(
    payload: schemas.ProfileCreateRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.create_profile(db, current_user, payload)
    return _to_profile_summary(profile)


@app.put("/api/v1/profiles/{profile_id}", response_model=schemas.ProfileSummary)
async def update_profile(
    profile_id: int,
    payload: schemas.ProfileUpdateRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    can_edit = await crud.can_edit_profile(db, profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "You are not allowed to edit this profile"},
        )

    updated = await crud.update_profile(db, profile, payload)
    return _to_profile_summary(updated)


@app.delete("/api/v1/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_profile(
    profile_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    if profile.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PROFILE_DELETE_FORBIDDEN", "message": "Only the owner can delete this profile"},
        )

    if profile.is_primary:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "PRIMARY_PROFILE_DELETE_FORBIDDEN", "message": "Primary profile cannot be deleted"},
        )

    await crud.delete_profile(db, profile)
    return None


@app.get("/api/v1/profiles/{profile_id}/caregivers", response_model=list[schemas.CaregiverPermissionResponse])
async def list_profile_caregivers(
    profile_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    if profile.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "CAREGIVER_VIEW_FORBIDDEN", "message": "Only owner can view caregiver assignments"},
        )

    permissions = await crud.list_caregiver_permissions(db, profile)
    return [_to_caregiver_permission_response(p) for p in permissions]


@app.post(
    "/api/v1/profiles/{profile_id}/caregivers",
    response_model=schemas.CaregiverPermissionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def grant_profile_caregiver(
    profile_id: int,
    payload: schemas.CaregiverGrantRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    if profile.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "CAREGIVER_ASSIGN_FORBIDDEN", "message": "Only owner can assign caregivers"},
        )

    caregiver_user = await crud.get_user_by_phone(db, payload.caregiver_user_phone)
    if not caregiver_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "CAREGIVER_USER_NOT_FOUND", "message": "Caregiver user not found"},
        )

    permission = await crud.grant_caregiver_permission(
        db,
        profile=profile,
        caregiver_user=caregiver_user,
        can_view=payload.can_view,
        can_edit=payload.can_edit,
    )
    return _to_caregiver_permission_response(permission)


@app.delete("/api/v1/profiles/{profile_id}/caregivers/{caregiver_user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_profile_caregiver(
    profile_id: int,
    caregiver_user_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    if profile.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "CAREGIVER_REVOKE_FORBIDDEN", "message": "Only owner can revoke caregivers"},
        )

    revoked = await crud.revoke_caregiver_permission(db, profile, caregiver_user_id)
    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "CAREGIVER_ASSIGNMENT_NOT_FOUND", "message": "Caregiver assignment not found"},
        )

    return None


@app.get("/api/v1/records", response_model=schemas.RecordListResponse)
async def read_records(
    search: str | None = None,
    record_status: str | None = Query(default=None, alias="status"),
    record_type: str | None = None,
    source: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    sort_by: str = Query(default="date"),
    sort_order: str = Query(default="desc", pattern="^(asc|desc)$"),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Find patient by phone number
    patient = await crud.get_patient_by_phone(db, phone_number=current_user.contact_phone)
    if not patient:
        # Return empty list payload if no patient record found
        logger.info(f"No patient record found for phone: {_mask_phone(current_user.contact_phone)}")
        return schemas.RecordListResponse(items=[], total=0, page=page, page_size=page_size, total_pages=0)
    
    records_data, total = await crud.get_records(
        db,
        patient_id=patient.id,
        search=search,
        status=record_status,
        record_type=record_type,
        source=source,
        from_date=from_date,
        to_date=to_date,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    items = [
        schemas.Record(
            order_id=r.id,
            display_id=r.local_order_value,
            date=r.order_date.isoformat(),
            lab_name=r.organization_name,
            status=r.status,
            test_names=r.test_names,
            metadata=schemas.RecordMetadata(
                record_type=r.record_type,
                source=r.organization_name,
                source_type="lab",
                tags=r.test_names,
            ),
        )
        for r in records_data
    ]
    total_pages = (total + page_size - 1) // page_size if total else 0
    return schemas.RecordListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@app.get("/api/v1/records/profile/{profile_id}", response_model=schemas.RecordListResponse)
async def read_records_by_profile(
    profile_id: int,
    record_type: str | None = None,
    search: str | None = None,
    record_status: str | None = Query(default=None, alias="status"),
    source: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    sort_by: str = Query(default="date"),
    sort_order: str = Query(default="desc", pattern="^(asc|desc)$"),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    # Include uploaded records that are explicitly tied to the selected profile
    uploaded_query = (
        select(models.UploadedRecord)
        .options(selectinload(models.UploadedRecord.ocr_result))
        .where(models.UploadedRecord.profile_id == profile.id)
    )
    if record_type:
        uploaded_query = uploaded_query.where(models.UploadedRecord.record_type == record_type)
    if search:
        search_pattern = f"%{search}%"
        uploaded_query = uploaded_query.where(
            (models.UploadedRecord.title.ilike(search_pattern))
            | (models.UploadedRecord.file_name.ilike(search_pattern))
            | (models.UploadedRecord.source_facility.ilike(search_pattern))
            | (models.UploadedRecord.source_doctor.ilike(search_pattern))
        )
    if source:
        uploaded_query = uploaded_query.where(models.UploadedRecord.source_facility.ilike(f"%{source}%"))
    if from_date:
        uploaded_query = uploaded_query.where(models.UploadedRecord.created_at >= from_date)
    if to_date:
        uploaded_query = uploaded_query.where(models.UploadedRecord.created_at <= to_date)

    uploaded_result = await db.execute(uploaded_query)
    uploaded_records = uploaded_result.scalars().all()
    if record_status:
        normalized_status = record_status.lower()
        uploaded_records = [r for r in uploaded_records if (r.upload_status or "").lower() == normalized_status]

    uploaded_items = [_to_uploaded_record_response(r) for r in uploaded_records]

    # Merge lab service records (LIMS)
    legacy_items: list[schemas.Record] = []
    lims_items: list[schemas.Record] = []
    owner_result = await db.execute(select(models.PhrUser).where(models.PhrUser.id == profile.owner_user_id))
    owner_user = owner_result.scalars().first()
    if owner_user:
        if profile.is_primary:
            patient = await crud.get_patient_by_phone(db, phone_number=owner_user.contact_phone)
            if patient:
                legacy_records, _ = await crud.get_records(
                    db,
                    patient_id=patient.id,
                    search=search,
                    status=record_status,
                    record_type=record_type,
                    source=source,
                    from_date=from_date,
                    to_date=to_date,
                    page=1,
                    page_size=1000,
                    sort_by="date",
                    sort_order="desc",
                )
                legacy_items = [
                    schemas.Record(
                        order_id=r.id,
                        display_id=r.local_order_value,
                        date=r.order_date.isoformat(),
                        lab_name=r.organization_name,
                        status=r.status,
                        test_names=r.test_names,
                        metadata=schemas.RecordMetadata(
                            record_type=r.record_type,
                            source=r.organization_name,
                            source_type="lab",
                            tags=r.test_names,
                        ),
                    )
                    for r in legacy_records
                ]

        # Fetch and merge linked laboratory records from LIMS for this specific profile
        try:
            # We fetch all reports for the mobile number, but filter for this profile's name
            lims_reports = await lims_client.get_lims_reports(owner_user.contact_phone)
            profile_name_lower = profile.full_name.lower().strip()
            
            lims_items = [
                schemas.Record(
                    order_id=_encode_lims_record_order_id(r["serviceRequestId"]),
                    display_id=r["localOrderValue"],
                    date=r["createdAt"],
                    lab_name=(r.get("labName") or "").strip() or "Lab",
                    status=r["status"],
                    test_names=r["tests"],
                    metadata=schemas.RecordMetadata(
                        record_type="lab_report",
                        source="lims",
                        source_type="lab",
                        tags=r["tests"],
                    ),
                )
                for r in lims_reports
                if r.get("patientName", "").lower().strip() == profile_name_lower
            ]
            if lims_items:
                if search:
                    s_low = search.strip().lower()
                    lims_items = [
                        item for item in lims_items
                        if s_low in (item.display_id or "").lower()
                        or s_low in (item.lab_name or "").lower()
                        or any(s_low in (t or "").lower() for t in (item.test_names or []))
                    ]
                if record_type:
                    rt_low = record_type.strip().lower()
                    lims_items = [item for item in lims_items if (item.metadata.record_type or "").lower() == rt_low]
                if source:
                    src_low = source.strip().lower()
                    lims_items = [item for item in lims_items if src_low in (item.metadata.source or "").lower() or src_low in (item.lab_name or "").lower()]
                if record_status:
                    st_low = record_status.strip().lower()
                    lims_items = [item for item in lims_items if (item.status or "").lower() == st_low]
                if from_date:
                    lims_items = [item for item in lims_items if (item.date or "")[:10] >= from_date.isoformat()]
                if to_date:
                    lims_items = [item for item in lims_items if (item.date or "")[:10] <= to_date.isoformat()]
                logger.info(f"Merged {len(lims_items)} reports from LIMS for profile_id={profile_id}")
        except Exception as e:
            logger.error(f"Error merging LIMS reports for profile {profile_id}: {str(e)}")

    merged_items = legacy_items + uploaded_items + lims_items


    sort_field = (sort_by or "date").lower()
    descending = (sort_order or "desc").lower() == "desc"

    def _sort_key(item: schemas.Record):
        if sort_field == "display_id":
            return ((item.display_id or "").lower(), item.order_id)
        if sort_field == "status":
            return ((item.status or "").lower(), item.order_id)
        if sort_field == "source":
            return ((item.lab_name or "").lower(), item.order_id)
        if sort_field == "type":
            return ((item.metadata.record_type or "").lower(), item.order_id)
        return (_record_date_sort_value(item), item.order_id)

    merged_items = sorted(merged_items, key=_sort_key, reverse=descending)

    total = len(merged_items)
    safe_page = max(1, page)
    safe_page_size = min(max(1, page_size), 100)
    start = (safe_page - 1) * safe_page_size
    end = start + safe_page_size
    paginated = merged_items[start:end]
    total_pages = (total + safe_page_size - 1) // safe_page_size if total else 0

    return schemas.RecordListResponse(
        items=paginated,
        total=total,
        page=safe_page,
        page_size=safe_page_size,
        total_pages=total_pages,
    )


async def _validate_upload_file(file: UploadFile) -> None:
    allowed_types = {"application/pdf", "image/jpeg", "image/png", "image/jpg", "image/webp"}
    allowed_extensions = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
    max_upload_bytes = int(os.getenv("MAX_UPLOAD_SIZE_BYTES", str(15 * 1024 * 1024)))

    if file.content_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_FILE_TYPE", "message": "Only PDF and image files are supported"},
        )

    _, file_ext = os.path.splitext(file.filename or "")
    if file_ext.lower() not in allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_FILE_EXTENSION", "message": "Unsupported file extension"},
        )

    header = await file.read(16)
    file.file.seek(0, os.SEEK_END)
    file_size = file.file.tell()
    file.file.seek(0)

    if file_size == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "EMPTY_FILE", "message": "Uploaded file is empty"},
        )
    if file_size > max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={"code": "FILE_TOO_LARGE", "message": "File exceeds maximum allowed size of 15 MB"},
        )

    is_valid_magic = (
        header.startswith(b"%PDF-")
        or header.startswith(b"\xff\xd8\xff")
        or header.startswith(b"\x89PNG\r\n\x1a\n")
        or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
    )
    if not is_valid_magic:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_FILE_CONTENT", "message": "File content does not match a valid PDF or image"},
        )


@app.post("/api/v1/records/upload")
async def upload_record(
    profile_id: int = Form(...),
    record_type: str = Form("lab_report"),
    title: str | None = Form(None),
    description: str | None = Form(None),
    issued_date: str | None = Form(None),
    source_facility: str | None = Form(None),
    source_doctor: str | None = Form(None),
    file: UploadFile = File(...),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    await _validate_upload_file(file)

    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"},
        )

    can_edit = await crud.can_edit_profile(db, profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "You are not allowed to upload to this profile"},
        )

    stored_file = await asyncio.to_thread(
        record_storage.save_upload,
        file,
        owner_user_id=profile.owner_user_id,
        profile_id=profile.id,
    )

    resolved_title = (title or "").strip() or (stored_file.original_filename or "Uploaded Record")
    parsed_date = infer_issued_date(issued_date)
    saved_record = await crud.create_uploaded_record(
        db,
        profile=profile,
        owner_user=current_user,
        record_type=record_type,
        title=resolved_title,
        description=description.strip() if description else None,
        issued_date=parsed_date,
        source_facility=source_facility.strip() if source_facility else None,
        source_doctor=source_doctor.strip() if source_doctor else None,
        file_name=stored_file.original_filename,
        file_path=stored_file.relative_path,
        mime_type=stored_file.content_type,
        file_size_bytes=stored_file.size_bytes,
    )

    return schemas.UploadRecordResponse(
        record_id=saved_record.id,
        profile_id=saved_record.profile_id,
        upload_status=saved_record.upload_status,
        file_name=saved_record.file_name,
        file_size_bytes=saved_record.file_size_bytes,
        ocr_status="pending",
    )


@app.put("/api/v1/records/{record_id}/file", response_model=schemas.UploadRecordResponse)
async def replace_record_file(
    record_id: int,
    file: UploadFile = File(...),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Replace the uploaded file on an existing record and reset OCR status for re-extraction."""
    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "UPLOAD_RECORD_NOT_FOUND", "message": "Uploaded record not found"},
        )

    can_edit = await crud.can_edit_profile(db, record.profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "You are not allowed to update this record"},
        )

    await _validate_upload_file(file)

    old_file_path = record.file_path
    stored_file = await asyncio.to_thread(
        record_storage.save_upload,
        file,
        owner_user_id=record.profile.owner_user_id,
        profile_id=record.profile_id,
    )
    if old_file_path and old_file_path != stored_file.relative_path:
        try:
            await asyncio.to_thread(record_storage.delete_upload, old_file_path)
        except Exception as exc:
            logger.warning("Failed to delete old upload file %s: %s", old_file_path, exc)

    updated = await crud.replace_uploaded_record_file(
        db,
        record,
        file_name=stored_file.original_filename,
        file_path=stored_file.relative_path,
        mime_type=stored_file.content_type,
        file_size_bytes=stored_file.size_bytes,
    )

    return schemas.UploadRecordResponse(
        record_id=updated.id,
        profile_id=updated.profile_id,
        upload_status=updated.upload_status,
        file_name=updated.file_name,
        file_size_bytes=updated.file_size_bytes,
        ocr_status="pending",
    )


# from weasyprint import HTML  # Commented out - requires GTK libraries on Windows
import io

templates = Jinja2Templates(directory=f"{os.path.dirname(__file__)}/templates")


@app.get("/api/v1/records/{record_id}", response_model=schemas.RecordDetails)
async def read_record_details(
    record_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    encoded_uploaded_id = _decode_uploaded_record_order_id(record_id)
    if encoded_uploaded_id is not None:
        uploaded_record = await crud.get_uploaded_record_if_accessible(db, encoded_uploaded_id, current_user)
        if not uploaded_record:
            raise HTTPException(status_code=404, detail="Record not found")

        source = uploaded_record.source_facility or uploaded_record.source_doctor or "Manual Upload"
        confirmed_tags = _split_csv_tags(uploaded_record.ocr_result.confirmed_tags) if uploaded_record.ocr_result else []
        extracted_tags = _split_csv_tags(uploaded_record.ocr_result.extracted_tags) if uploaded_record.ocr_result else []
        tags = confirmed_tags or extracted_tags
        test_names = tags or ([uploaded_record.title] if uploaded_record.title else [uploaded_record.file_name])
        date_value = (
            datetime.combine(uploaded_record.issued_date, datetime.min.time()).isoformat()
            if uploaded_record.issued_date
            else uploaded_record.created_at.isoformat()
        )

        analyte_items = [
            schemas.Analyte(
                name=a.analyte_name,
                result=a.value,
                unit=a.unit or "",
                reference_range=a.reference_range or "",
                status_color="RED" if (a.status or "").lower() in {"high", "low"} else "GREEN",
                method="OCR Extracted",
                test_name=a.test_name,
            )
            for a in (uploaded_record.analytes or [])
        ]

        return schemas.RecordDetails(
            order_details=schemas.Record(
                order_id=record_id,
                display_id=f"UPL-{uploaded_record.id}",
                date=date_value,
                lab_name=source,
                status=uploaded_record.upload_status,
                test_names=test_names,
                metadata=schemas.RecordMetadata(
                    record_type=uploaded_record.record_type or "lab_report",
                    source=source,
                    source_type="lab",
                    tags=tags,
                ),
            ),
            analytes=analyte_items,
        )

    encoded_lims_id = _decode_lims_record_order_id(record_id)
    if encoded_lims_id is not None:
        lims_details = await lims_client.get_lims_report_details(encoded_lims_id, current_user.contact_phone)
        if not lims_details:
            raise HTTPException(status_code=404, detail="LIMS record not found")

        return schemas.RecordDetails(
            order_details=schemas.Record(
                order_id=record_id,
                display_id=lims_details["localOrderValue"],
                date=lims_details["createdAt"],
                lab_name=lims_details.get("labName") or "Lab",
                status=lims_details["status"],
                test_names=lims_details.get("tests", []),
                metadata=schemas.RecordMetadata(
                    record_type="lab_report",
                    source="lims",
                    source_type="lab",
                    tags=lims_details.get("tests", []),
                ),
            ),
            analytes=[
                schemas.Analyte(
                    name=a["name"],
                    result=a["result"] or "",
                    unit=a["unit"] or "",
                    reference_range=a["referenceRange"] or "",
                    status_color=a["statusColor"] or "GREEN",
                    method="",
                    test_name=a.get("testName"),
                )
                for a in lims_details.get("analytes", [])
            ],
        )

    # Find patient by phone number

    patient = await crud.get_patient_by_phone(db, phone_number=current_user.contact_phone)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient record not found")
    
    record_details = await crud.get_record_details(
        db, record_id=record_id, patient_id=patient.id
    )
    if record_details is None:
        raise HTTPException(status_code=404, detail="Record not found")
    return record_details


from fastapi.responses import FileResponse

@app.get("/api/v1/records/{record_id}/download")
async def download_record_file(
    record_id: int,
    request: Request,
    format: str | None = Query(default=None),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if format in ("html", "pdf"):
        normalized_record_id = _normalize_uploaded_record_id(record_id)
        record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
        context = None

        if record:
            summary = await crud.generate_report_summary(db, normalized_record_id)
            if not summary:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=_error_payload(request, "DOWNLOAD_FAILED", "Unable to prepare record for download"),
                )

            context = {
                "patient_name": record.profile.full_name,
                "generated_date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "record_type": record.record_type,
                "title": record.title,
                "record_date": str(record.issued_date or "N/A"),
                "facility": record.source_facility or "Not specified",
                "doctor": record.source_doctor or "Not specified",
                "summary_text": summary["summary_text"],
                "key_findings": summary["key_findings"],
                "clinical_significance": summary["clinical_significance"],
                "disclaimer": summary["disclaimer"],
                "current_year": datetime.now().year,
            }
        else:
            encoded_lims_id = _decode_lims_record_order_id(record_id)
            if encoded_lims_id is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
                )

            lims_details = await lims_client.get_lims_report_details(encoded_lims_id, current_user.contact_phone)
            if not lims_details:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=_error_payload(request, "RECORD_NOT_FOUND", "LIMS record not found or not accessible"),
                )

            context = _build_lims_download_context(lims_details, record_id)

        template = templates.get_template("report.html")
        html_content = template.render(**context)
        
        if format == "pdf":
            try:
                from weasyprint import HTML

                async with _pdf_semaphore:
                    pdf_bytes = await asyncio.to_thread(lambda: HTML(string=html_content).write_pdf())
                pdf_filename = _build_phr_record_filename(
                    record_type=context.get("record_type"),
                    title=context.get("title"),
                    patient_name=context.get("patient_name"),
                    issued_date=context.get("record_date"),
                    record_id=record_id,
                    ext=".pdf",
                )

                return StreamingResponse(
                    iter([pdf_bytes]),
                    media_type="application/pdf",
                    headers={
                        "Content-Disposition": f'attachment; filename="{pdf_filename}"',
                        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                        "Pragma": "no-cache",
                        "Expires": "0",
                    },
                )
            except Exception as e:
                logger.exception("PDF generation failed for record_id=%s: %s", record_id, e)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=_error_payload(
                        request,
                        "PDF_GENERATION_FAILED",
                        "Failed to generate PDF report",
                    ),
                )
        else:  # HTML
            return HTMLResponse(content=html_content)

    encoded_uploaded_id = _decode_uploaded_record_order_id(record_id)
    if not encoded_uploaded_id:
        raise HTTPException(status_code=400, detail="Cannot download original file for this type of record")
        
    uploaded_record = await crud.get_uploaded_record_if_accessible(db, encoded_uploaded_id, current_user)
    if not uploaded_record:
        raise HTTPException(status_code=404, detail="Record not found")

    file_bytes = await asyncio.to_thread(record_storage.read_upload, uploaded_record.file_path)
    if file_bytes is None:
        raise HTTPException(status_code=404, detail="File not found on server")

    _, orig_ext = os.path.splitext(uploaded_record.file_name or "")
    download_filename = _build_phr_record_filename(
        record_type=uploaded_record.record_type,
        title=uploaded_record.title,
        patient_name=uploaded_record.profile.full_name if uploaded_record.profile else None,
        issued_date=str(uploaded_record.issued_date) if uploaded_record.issued_date else None,
        record_id=record_id,
        ext=orig_ext or ".bin",
    )

    return StreamingResponse(
        iter([file_bytes]),
        media_type=uploaded_record.mime_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{download_filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/api/v1/records/{record_id}/download-legacy")
async def download_report(
    record_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Find patient by phone number
    patient = await crud.get_patient_by_phone(db, phone_number=current_user.contact_phone)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient record not found")
    
    record_details = await crud.get_record_details(
        db, record_id=record_id, patient_id=patient.id
    )
    if record_details is None:
        raise HTTPException(status_code=404, detail="Record not found")

    patient = record_details.order_details.patient
    organization = record_details.order_details.encounter.organization
    practitioner = record_details.order_details.requester
    template_context = {
        "request": {},
        "lab_name": organization.organization_name,
        "lab_address": organization.address_line1,
        "patient_name": f"{patient.first_name} {patient.last_name}",
        "patient_age": (datetime.now().date() - patient.date_of_birth).days // 365,
        "patient_gender": patient.gender,
        "order_id": record_details.order_details.display_id,
        "order_date": record_details.order_details.date,
        "doctor_name": f"{practitioner.first_name} {practitioner.last_name}",
        "analytes": record_details.analytes,
    }

    html_content = templates.get_template("report.html").render(template_context)
    # PDF generation disabled - requires GTK libraries on Windows
    # pdf_bytes = HTML(string=html_content).write_pdf()
    
    # Return HTML instead for now
    return HTMLResponse(content=html_content)

# MVP scope keeps auth, profiles, records, OCR, and linked LIMS endpoints.


async def _run_ocr_job(record_id: int, *, enhanced: bool = False) -> None:
    async with SessionLocal() as bg_db:
        rec = None
        try:
            res = await bg_db.execute(
                select(models.UploadedRecord)
                .options(selectinload(models.UploadedRecord.ocr_result), selectinload(models.UploadedRecord.analytes))
                .where(models.UploadedRecord.id == record_id)
            )
            rec = res.scalars().first()
            if not rec:
                return
            file_bytes = await asyncio.to_thread(record_storage.read_upload, rec.file_path)
            artifacts = await asyncio.to_thread(
                build_ocr_artifacts,
                file_path=rec.file_path,
                mime_type=rec.mime_type,
                filename=rec.file_name,
                title=rec.title,
                declared_record_type=rec.record_type,
                file_bytes=file_bytes,
                enhanced=enhanced,
            )
            await crud.complete_ocr_extraction(
                bg_db,
                rec,
                extracted_record_type=artifacts["extracted_record_type"],
                extracted_title=artifacts["extracted_title"],
                extracted_issued_date=artifacts["extracted_issued_date"],
                extracted_source_facility=rec.source_facility or artifacts["extracted_source_facility"],
                extracted_source_doctor=rec.source_doctor or artifacts["extracted_source_doctor"],
                extracted_tags=artifacts["extracted_tags"],
                confidence=artifacts["confidence"],
                raw_text=artifacts["raw_text"],
                analytes=artifacts.get("analytes", []),
            )
        except Exception as exc:
            logger.exception("Background OCR job failed for record_id=%s: %s", record_id, exc)
            try:
                if rec is not None and rec.ocr_result is not None:
                    rec.ocr_result.status = "failed"
                    rec.ocr_result.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await bg_db.commit()
            except Exception as inner_exc:
                logger.warning("Failed to mark OCR status=failed for record_id=%s: %s", record_id, inner_exc)


@app.post("/api/v1/ocr/extract/{record_id}")
async def extract_ocr(
    record_id: int,
    async_mode: bool = Query(default=False),
    enhanced: bool = Query(default=False),
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = await crud.get_uploaded_record_if_accessible(db, _normalize_uploaded_record_id(record_id), current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "UPLOAD_RECORD_NOT_FOUND", "message": "Uploaded record not found"},
        )

    can_edit = await crud.can_edit_profile(db, record.profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "OCR_EXTRACT_FORBIDDEN", "message": "You are not allowed to run OCR for this record"},
        )

    await crud.mark_ocr_processing(db, record)

    if async_mode:
        task = asyncio.create_task(_run_ocr_job(record.id, enhanced=enhanced))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return _to_ocr_response(record)

    file_bytes = await asyncio.to_thread(record_storage.read_upload, record.file_path)
    artifacts = await asyncio.to_thread(
        build_ocr_artifacts,
        file_path=record.file_path,
        mime_type=record.mime_type,
        filename=record.file_name,
        title=record.title,
        declared_record_type=record.record_type,
        file_bytes=file_bytes,
        enhanced=enhanced,
    )

    completed = await crud.complete_ocr_extraction(
        db,
        record,
        extracted_record_type=artifacts["extracted_record_type"],
        extracted_title=artifacts["extracted_title"],
        extracted_issued_date=artifacts["extracted_issued_date"],
        extracted_source_facility=record.source_facility or artifacts["extracted_source_facility"],
        extracted_source_doctor=record.source_doctor or artifacts["extracted_source_doctor"],
        extracted_tags=artifacts["extracted_tags"],
        confidence=artifacts["confidence"],
        raw_text=artifacts["raw_text"],
        analytes=artifacts.get("analytes", []),
    )

    return _to_ocr_response(completed)


@app.get("/api/v1/ocr/{record_id}")
async def get_ocr_status(
    record_id: int,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = await crud.get_uploaded_record_if_accessible(db, _normalize_uploaded_record_id(record_id), current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "UPLOAD_RECORD_NOT_FOUND", "message": "Uploaded record not found"},
        )
    return _to_ocr_response(record)


@app.post("/api/v1/ocr/{record_id}/confirm", response_model=schemas.OCRExtractionResponse)
async def confirm_ocr_tags(
    record_id: int,
    payload: schemas.OCRConfirmRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = await crud.get_uploaded_record_if_accessible(db, _normalize_uploaded_record_id(record_id), current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "UPLOAD_RECORD_NOT_FOUND", "message": "Uploaded record not found"},
        )

    can_edit = await crud.can_edit_profile(db, record.profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "OCR_CONFIRM_FORBIDDEN", "message": "You are not allowed to confirm OCR tags for this record"},
        )

    updated = await crud.confirm_ocr_tags(db, record, payload)
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "OCR_NOT_AVAILABLE", "message": "OCR extraction is not available for this record"},
        )

    return _to_ocr_response(updated)

    # return StreamingResponse(
    #     io.BytesIO(pdf_bytes),
    #     media_type="application/pdf",
    #     headers={"Content-Disposition": f"attachment; filename=report_{record_id}.pdf"},
    # )


# Part 6 — My Reports (Advanced Behavior)

@app.post("/api/v1/records/{record_id}/summary", response_model=schemas.ReportSummaryResponse)
async def summarize_report(
    record_id: int,
    request: Request,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a plain-language summary of a record"""
    request_id = request.state.request_id

    encoded_lims_id = _decode_lims_record_order_id(record_id)
    if encoded_lims_id is not None:
        lims_details = await lims_client.get_lims_report_details(encoded_lims_id, current_user.contact_phone)
        if not lims_details:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "RECORD_NOT_FOUND", "LIMS record not found or not accessible"),
            )
        summary = crud.build_lims_report_summary(record_id, lims_details)
        summary["generated_at"] = datetime.now(timezone.utc).isoformat()
        return summary

    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )
    
    summary = await crud.generate_report_summary(db, normalized_record_id)
    if not summary:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_error_payload(request, "SUMMARY_GENERATION_FAILED", "Unable to generate summary for this record"),
        )
    
    summary["generated_at"] = datetime.now(timezone.utc).isoformat()
    
    return summary


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            parsed_date = date.fromisoformat(value)
            return datetime.combine(parsed_date, datetime.min.time(), tzinfo=timezone.utc)
        except ValueError:
            return None


def _extract_numeric_value(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _extract_reference_bounds(reference_text: str | None) -> tuple[float | None, float | None]:
    if not reference_text:
        return None, None
    nums = re.findall(r"-?\d+(?:\.\d+)?", reference_text)
    if len(nums) < 2:
        return None, None
    try:
        return float(nums[0]), float(nums[1])
    except ValueError:
        return None, None


def _trend_direction_from_values(values: list[float]) -> str:
    if not values:
        return "stable"
    split_idx = max(1, len(values) // 3)
    first_avg = sum(values[:split_idx]) / split_idx
    last_avg = sum(values[-split_idx:]) / split_idx
    if last_avg < first_avg * 0.95:
        return "improving"
    if last_avg > first_avg * 1.05:
        return "worsening"
    return "stable"


def _map_lims_status_color(status_color: str | None) -> str:
    normalized = (status_color or "").upper()
    if normalized == "RED":
        return "high"
    if normalized == "AMBER":
        return "low"
    return "normal"


async def _build_lims_trend_data(reports: list[dict], analyte: str, days: int, mobile: str) -> dict | None:
    analyte_lower = analyte.strip().lower()
    if not analyte_lower:
        return None

    now = datetime.now(timezone.utc)
    start_at = now - timedelta(days=days)

    trend_points: list[dict] = []
    ref_low: float | None = None
    ref_high: float | None = None
    ref_unit: str | None = None

    sorted_reports = sorted(
        reports,
        key=lambda report: _parse_iso_datetime(report.get("createdAt")) or datetime.min.replace(tzinfo=timezone.utc),
    )

    for report in sorted_reports:
        created_at = _parse_iso_datetime(report.get("createdAt"))
        if not created_at or created_at < start_at:
            continue

        report_id = report.get("serviceRequestId")
        if report_id is None:
            continue

        details = await lims_client.get_lims_report_details(int(report_id), mobile)
        if not details:
            continue

        analytes = details.get("analytes") or []
        matched = None
        for item in analytes:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            normalized_name = name.lower()
            if analyte_lower == normalized_name or analyte_lower in normalized_name or normalized_name in analyte_lower:
                matched = item
                break

        if not matched:
            continue

        numeric_value = _extract_numeric_value(matched.get("result"))
        if numeric_value is None:
            continue

        unit = str(matched.get("unit") or "").strip() or "mg/dL"
        status = _map_lims_status_color(matched.get("statusColor"))

        low, high = _extract_reference_bounds(matched.get("referenceRange"))
        if ref_low is None and low is not None:
            ref_low = low
        if ref_high is None and high is not None:
            ref_high = high
        if not ref_unit:
            ref_unit = unit

        trend_points.append(
            {
                "date": created_at.date(),
                "value": numeric_value,
                "unit": unit,
                "status": status,
            }
        )

    if not trend_points:
        return None

    values = [point["value"] for point in trend_points]
    stats = {
        "min": min(values),
        "max": max(values),
        "avg": round(sum(values) / len(values), 2),
        "trend_direction": _trend_direction_from_values(values),
    }

    reference_range = None
    if ref_low is not None and ref_high is not None:
        reference_range = {
            "low": ref_low,
            "high": ref_high,
            "unit": ref_unit or "mg/dL",
        }

    return {
        "trend_data": trend_points,
        "statistics": stats,
        "reference_range": reference_range,
    }


@app.get("/api/v1/records/{record_id}/trends/{analyte}", response_model=schemas.TrendComparisonResponse)
async def get_analyte_trends(
    record_id: int,
    analyte: str,
    request: Request,
    days: int = 30,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get trend data for an analyte over time"""
    request_id = request.state.request_id

    if days < 1 or days > 365:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_error_payload(request, "INVALID_DAYS", "Days must be between 1 and 365"),
        )

    encoded_lims_id = _decode_lims_record_order_id(record_id)
    if encoded_lims_id is not None:
        linked_reports = await lims_client.get_lims_reports(current_user.contact_phone)
        owns_selected_report = any(
            int(report.get("serviceRequestId", -1)) == encoded_lims_id
            for report in linked_reports
        )
        if not owns_selected_report:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
            )

        trend_data = await _build_lims_trend_data(linked_reports, analyte, days, current_user.contact_phone)
        if not trend_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "NO_TREND_DATA", f"No trend data found for analyte '{analyte}'"),
            )

        profile = await crud.ensure_primary_profile(db, current_user)
        return {
            "profile_id": profile.id,
            "analyte": analyte,
            **trend_data,
        }
    
    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )
    
    trend_data = await crud.generate_trend_data(db, record.profile_id, analyte, days)
    if not trend_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "NO_TREND_DATA", f"No trend data found for analyte '{analyte}'"),
        )
    
    return {
        "profile_id": record.profile_id,
        "analyte": analyte,
        **trend_data,
    }


def _build_lims_download_context(lims_details: dict, record_id: int) -> dict:
    tests = lims_details.get("tests") or []
    analytes = []

    for analyte in lims_details.get("analytes", []):
        status_color = str(analyte.get("statusColor") or "GREEN").upper()
        if status_color == "RED":
            status = "high"
        elif status_color == "AMBER":
            status = "low"
        else:
            status = "normal"

        analytes.append(
            {
                "analyte": analyte.get("name") or "Unknown",
                "value": analyte.get("result") or "",
                "unit": analyte.get("unit") or "",
                "status": status,
                "clinical_note": analyte.get("referenceRange") or "",
            }
        )

    report_title = lims_details.get("localOrderValue") or f"Report {record_id}"
    lab_name = lims_details.get("labName") or "Lab"
    patient_name = lims_details.get("patientName") or "Patient"

    return {
        "patient_name": patient_name,
        "generated_date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "record_type": "lab_report",
        "title": report_title,
        "record_date": lims_details.get("createdAt") or "N/A",
        "facility": lab_name,
        "doctor": lims_details.get("requesterName") or lims_details.get("doctorName") or "Not specified",
        "summary_text": (
            f"This laboratory report contains results for {', '.join(tests) if tests else 'the ordered tests'} "
            f"from {lab_name}."
        ),
        "key_findings": analytes,
        "clinical_significance": (
            "Review the listed analytes alongside the ordering clinician's interpretation and the patient's "
            "clinical context. Values highlighted as abnormal may require follow-up."
        ),
        "disclaimer": (
            "This copy is provided for convenience and does not replace the original laboratory record or "
            "professional medical advice."
        ),
        "current_year": datetime.now().year,
    }


# download_report_as_pdf logic merged into download_record_file above


@app.post("/api/v1/records/{record_id}/share", response_model=schemas.ShareLinkResponse)
async def create_share_link(
    record_id: int,
    request: Request,
    payload: schemas.ShareLinkCreateRequest,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a secure share link for a record"""
    request_id = request.state.request_id

    encoded_lims_id = _decode_lims_record_order_id(record_id)
    if encoded_lims_id is not None:
        lims_details = await lims_client.get_lims_report_details(encoded_lims_id, current_user.contact_phone)
        if not lims_details:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "RECORD_NOT_FOUND", "LIMS record not found or not accessible"),
            )
        share_link = await crud.create_share_link(
            db,
            record_id=None,
            owner_user_id=current_user.id,
            recipient_email=payload.recipient_email,
            access_duration_hours=payload.access_duration_hours,
            lims_order_id=encoded_lims_id,
            lims_owner_phone=current_user.contact_phone,
        )
        app_url = os.getenv("APP_URL", "http://localhost:5173").rstrip("/")
        return {
            "share_token": share_link.token,
            "link": f"{app_url}/share/{share_link.token}",
            "expires_at": share_link.expires_at.isoformat(),
            "recipient_email": share_link.recipient_email,
        }

    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )
    
    # Must be owner to create share link
    if record.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_payload(request, "SHARE_FORBIDDEN", "You are not the owner of this record"),
        )
    
    share_link = await crud.create_share_link(
        db,
        record_id=record.id,
        owner_user_id=current_user.id,
        recipient_email=payload.recipient_email,
        access_duration_hours=payload.access_duration_hours,
    )
    
    # Generate shareable URL
    app_url = os.getenv("APP_URL", "http://localhost:5173").rstrip("/")
    share_url = f"{app_url}/share/{share_link.token}"
    
    return {
        "share_token": share_link.token,
        "link": share_url,
        "expires_at": share_link.expires_at.isoformat(),
        "recipient_email": share_link.recipient_email,
    }


@app.get("/api/v1/records/{record_id}/share", response_model=list[schemas.ShareLinkSummary])
async def list_share_links(
    record_id: int,
    request: Request,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all active share links for a record"""
    request_id = request.state.request_id

    encoded_lims_id = _decode_lims_record_order_id(record_id)
    if encoded_lims_id is not None:
        lims_details = await lims_client.get_lims_report_details(encoded_lims_id, current_user.contact_phone)
        if not lims_details:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "RECORD_NOT_FOUND", "LIMS record not found or not accessible"),
            )
        links = await crud.list_share_links(db, None, current_user.id, lims_order_id=encoded_lims_id)
        return [
            {
                "id": link.id,
                "token": link.token,
                "recipient_email": link.recipient_email,
                "expires_at": link.expires_at.isoformat(),
                "is_revoked": link.is_revoked,
                "created_at": link.created_at.isoformat(),
            }
            for link in links
        ]

    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )
    
    if record.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_payload(request, "LIST_FORBIDDEN", "You are not the owner of this record"),
        )
    
    links = await crud.list_share_links(db, record.id, current_user.id)
    
    return [
        {
            "id": link.id,
            "token": link.token,
            "recipient_email": link.recipient_email,
            "expires_at": link.expires_at.isoformat(),
            "is_revoked": link.is_revoked,
            "created_at": link.created_at.isoformat(),
        }
        for link in links
    ]


@app.delete("/api/v1/records/{record_id}/share/{token}")
async def revoke_share_link(
    record_id: int,
    token: str,
    request: Request,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke a share link"""
    request_id = request.state.request_id

    encoded_lims_id = _decode_lims_record_order_id(record_id)
    if encoded_lims_id is not None:
        success = await crud.revoke_share_link(db, None, token, current_user.id, lims_order_id=encoded_lims_id)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "SHARE_LINK_NOT_FOUND", "Share link not found"),
            )
        return {"status": "ok"}

    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )
    
    if record.owner_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_payload(request, "REVOKE_FORBIDDEN", "You are not the owner of this record"),
        )
    
    success = await crud.revoke_share_link(db, record.id, token, current_user.id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "SHARE_LINK_NOT_FOUND", "Share link not found"),
        )
    
    return {"status": "ok"}


@app.put("/api/v1/records/{record_id}")
async def update_uploaded_record(
    record_id: int,
    request: Request,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update metadata for an uploaded record (title, description, record_type, issued_date, source_facility, source_doctor)."""
    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )

    can_edit = await crud.can_edit_profile(db, record.profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_payload(request, "UPDATE_FORBIDDEN", "You are not allowed to update this record"),
        )

    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_error_payload(request, "INVALID_PAYLOAD", "Request body must be a JSON object"),
        )

    if "title" in payload and payload["title"] is not None:
        title = str(payload["title"]).strip()
        if not title:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_error_payload(request, "INVALID_TITLE", "Title cannot be empty"),
            )
        record.title = title[:255]
    if "description" in payload or "notes" in payload:
        val = payload.get("description") if "description" in payload else payload.get("notes")
        record.description = str(val).strip() if val is not None else None
    if "record_type" in payload and payload["record_type"]:
        record.record_type = str(payload["record_type"]).strip()[:50]
    if "source_facility" in payload:
        record.source_facility = str(payload["source_facility"]).strip()[:255] if payload["source_facility"] else None
    if "source_doctor" in payload:
        record.source_doctor = str(payload["source_doctor"]).strip()[:255] if payload["source_doctor"] else None
    if "issued_date" in payload or "record_date" in payload:
        raw_date = payload.get("issued_date") if "issued_date" in payload else payload.get("record_date")
        if raw_date in (None, ""):
            record.issued_date = None
        else:
            try:
                record.issued_date = date.fromisoformat(str(raw_date)[:10])
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=_error_payload(request, "INVALID_DATE", "issued_date must be YYYY-MM-DD"),
                )

    record.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    await db.refresh(record)
    return {
        "id": record.id,
        "profile_id": record.profile_id,
        "record_type": record.record_type,
        "title": record.title,
        "description": record.description,
        "issued_date": record.issued_date.isoformat() if record.issued_date else None,
        "source_facility": record.source_facility,
        "source_doctor": record.source_doctor,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


@app.delete("/api/v1/records/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_uploaded_record(
    record_id: int,
    request: Request,
    current_user: models.PhrUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete an uploaded record"""
    normalized_record_id = _normalize_uploaded_record_id(record_id)
    record = await crud.get_uploaded_record_if_accessible(db, normalized_record_id, current_user)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "RECORD_NOT_FOUND", "Record not found or not accessible"),
        )
    
    can_edit = await crud.can_edit_profile(db, record.profile, current_user)
    if not can_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_error_payload(request, "DELETE_FORBIDDEN", "You are not allowed to delete this record"),
        )
    
    try:
        await asyncio.to_thread(record_storage.delete_upload, record.file_path)
    except Exception as e:
        logger.error(f"Failed to delete file from storage: {e}")

    await crud.delete_uploaded_record(db, record)
    return None


@app.get("/api/v1/share/{token}")
async def access_shared_report(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Access a report via public share link (no auth required)"""
    request_id = request.state.request_id
    
    share_link = await crud.get_share_link_by_token(db, token)
    if not share_link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_error_payload(request, "SHARE_LINK_EXPIRED_OR_REVOKED", "This share link is invalid, expired, or has been revoked"),
        )
    
    shared_by_name = "Vaidya User"
    if share_link.owner_user:
        owner_name = f"{share_link.owner_user.first_name or ''} {share_link.owner_user.last_name or ''}".strip()
        shared_by_name = owner_name or _mask_phone(share_link.owner_user.contact_phone)

    if share_link.lims_order_id is not None:
        owner_phone = share_link.lims_owner_phone or (share_link.owner_user.contact_phone if share_link.owner_user else "")
        lims_details = await lims_client.get_lims_report_details(share_link.lims_order_id, owner_phone)
        if not lims_details:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=_error_payload(request, "RECORD_NOT_FOUND", "Shared LIMS report is no longer available"),
            )
        encoded_id = _encode_lims_record_order_id(share_link.lims_order_id)
        summary = crud.build_lims_report_summary(encoded_id, lims_details)
        return {
            "record": {
                "id": encoded_id,
                "title": summary["title"],
                "record_type": "lab_report",
                "issued_date": str(lims_details.get("createdAt") or "")[:10] or None,
                "source_facility": lims_details.get("labName") or "Lab",
                "source_doctor": None,
            },
            "summary": summary,
            "shared_by": shared_by_name,
            "expires_at": share_link.expires_at.isoformat(),
        }

    record = share_link.record
    summary = await crud.generate_report_summary(db, record.id)

    return {
        "record": {
            "id": record.id,
            "title": record.title,
            "record_type": record.record_type,
            "issued_date": record.issued_date,
            "source_facility": record.source_facility,
            "source_doctor": record.source_doctor,
        },
        "summary": summary,
        "shared_by": shared_by_name,
        "expires_at": share_link.expires_at.isoformat(),
    }


