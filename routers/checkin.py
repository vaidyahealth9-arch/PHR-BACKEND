from datetime import date
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from pydantic import BaseModel, Field
from sqlalchemy.future import select
from sqlalchemy.orm import Session

import auth
import crud
import models
import schemas
from database import get_db
from integrations import lims_client

router = APIRouter(prefix="/api/v1/checkin", tags=["QR Walk-In Check-In"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")


async def _get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> models.PhrUser:
    exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "UNAUTHORIZED", "message": "Could not validate credentials"},
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = auth.decode_token(token)
        if payload.get("type") != "access":
            raise exc
        jti = payload.get("jti")
        if jti:
            revoked = await db.execute(select(models.RevokedToken.id).where(models.RevokedToken.jti == jti))
            if revoked.scalar_one_or_none() is not None:
                raise exc
        phone = payload.get("sub")
        if not phone:
            raise exc
    except JWTError:
        raise exc
    user = await crud.get_user_by_phone(db, phone_number=phone)
    if not user:
        raise exc
    return user


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    return digits


class WalkInCheckInSubmitRequest(BaseModel):
    organization_id: int = Field(..., ge=1)
    profile_id: Optional[int] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    gender: Optional[str] = None
    age_years: Optional[int] = Field(default=None, ge=0, le=120)
    date_of_birth: Optional[date] = None
    relationship: str = "self"


@router.get("/lab-info")
async def get_lab_info(org_id: int = Query(..., ge=1)):
    info = await lims_client.get_lims_lab_info(org_id)
    if not info:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "LAB_NOT_FOUND", "message": "Lab organization not found or unavailable"},
        )
    return info


@router.get("/phone-status")
async def check_phone_status(
    phone_number: str = Query(..., min_length=10),
    db: Session = Depends(get_db),
):
    normalized = _normalize_phone(phone_number)
    if len(normalized) != 10:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_PHONE", "message": "Valid 10-digit mobile number is required"},
        )
    user = await crud.get_user_by_phone(db, phone_number=normalized)
    return {"exists": user is not None}


@router.post("/submit")
async def submit_walkin_checkin(
    payload: WalkInCheckInSubmitRequest,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    first_name = (payload.first_name or "").strip()
    last_name = (payload.last_name or "").strip() or None
    gender = (payload.gender or "unknown").strip().lower()
    dob = payload.date_of_birth
    age_years = payload.age_years
    relationship = (payload.relationship or "self").strip().lower()

    if payload.profile_id is not None:
        profile = await crud.get_profile_if_accessible(db, payload.profile_id, current_user)
        if not profile:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "PROFILE_NOT_FOUND", "message": "Selected profile not found"},
            )
        name_parts = (profile.full_name or "").strip().split(None, 1)
        if name_parts:
            first_name = name_parts[0]
            last_name = name_parts[1] if len(name_parts) > 1 else None
        if profile.gender:
            gender = profile.gender.strip().lower()
        if profile.date_of_birth:
            dob = profile.date_of_birth
        relationship = (profile.relationship_type or "self").strip().lower()
    else:
        if not first_name:
            first_name = (current_user.first_name or "").strip()
            last_name = (current_user.last_name or "").strip() or None
        if not first_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "NAME_REQUIRED", "message": "Patient first name is required"},
            )
        if relationship != "self":
            full_name = f"{first_name} {last_name}".strip() if last_name else first_name
            await crud.create_profile(
                db,
                current_user,
                schemas.ProfileCreateRequest(
                    full_name=full_name,
                    relationship=relationship,
                    date_of_birth=dob,
                    gender=gender if gender in {"male", "female", "other"} else None,
                ),
            )

    if gender not in {"male", "female", "other", "unknown"}:
        gender = "unknown"

    if dob is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "DOB_REQUIRED", "message": "Date of birth is required"},
        )

    lims_payload = {
        "organizationId": payload.organization_id,
        "firstName": first_name,
        "lastName": last_name,
        "gender": gender,
        "dateOfBirth": dob.isoformat(),
        "ageYears": age_years,
        "mobile": current_user.contact_phone,
        "relationship": relationship,
        "phrPatientId": str(current_user.id),
    }

    result = await lims_client.submit_lims_walkin_checkin(lims_payload, current_user.contact_phone)
    if not result:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": "LIMS_CHECKIN_FAILED", "message": "Unable to register walk-in with lab"},
        )

    return result
