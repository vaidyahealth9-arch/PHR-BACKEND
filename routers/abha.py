from datetime import datetime, timedelta, timezone
import re
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from pydantic import BaseModel, Field
from sqlalchemy.future import select
from sqlalchemy.orm import Session

import auth
import crud
import models
from auth_lifecycle import AuthLifecycleManager
from database import get_db

router = APIRouter(prefix="/api/v1/abha", tags=["ABHA / ABDM"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

ABHA_ADDRESS_REGEX = re.compile(r"^[a-zA-Z0-9._-]{3,50}@(abdm|sbx|ndhm)$", re.IGNORECASE)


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


class AbhaLinkRequest(BaseModel):
    profile_id: int
    abha_address: str
    abha_number: Optional[str] = None


class AbhaConsentCreateRequest(BaseModel):
    profile_id: int
    hiu_name: str = Field(..., min_length=2, max_length=150)
    purpose: str = Field(default="Care Management", max_length=100)
    hi_types: list[str] = Field(default_factory=lambda: ["DiagnosticReport", "Prescription"])
    date_from: str
    date_to: str
    duration_hours: int = Field(default=24, ge=1, le=720)


def _mask_abha_number(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) != 14:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_ABHA_NUMBER", "message": "ABHA number must be 14 digits"},
        )
    return f"XX-XXXX-XXXX-{digits[-4:]}"


@router.get("/profile/{profile_id}")
async def get_abha_profile(
    profile_id: int,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"})

    res = await db.execute(select(models.AbhaLink).where(models.AbhaLink.profile_id == profile_id))
    link = res.scalars().first()
    if not link or link.status != "linked":
        return {"linked": False, "profile_id": profile_id}

    return {
        "linked": True,
        "profile_id": profile_id,
        "abha_address": link.abha_address,
        "abha_number_masked": link.abha_number_masked,
        "kyc_verified": link.kyc_verified,
        "status": link.status,
        "updated_at": link.updated_at.isoformat(),
    }


@router.post("/link")
async def link_abha_address(
    payload: AbhaLinkRequest,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, payload.profile_id, current_user)
    if not profile:
        raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"})
    if not await crud.can_edit_profile(db, profile, current_user):
        raise HTTPException(status_code=403, detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "Not allowed to edit this profile"})

    addr = payload.abha_address.strip().lower()
    if not ABHA_ADDRESS_REGEX.match(addr):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_ABHA_ADDRESS", "message": "ABHA address must end with @abdm, @sbx, or @ndhm"},
        )

    masked_num = _mask_abha_number(payload.abha_number)
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    res = await db.execute(select(models.AbhaLink).where(models.AbhaLink.profile_id == profile.id))
    link = res.scalars().first()
    if link:
        link.abha_address = addr
        link.abha_number_masked = masked_num or link.abha_number_masked
        link.status = "linked"
        link.kyc_verified = True
        link.updated_at = now
    else:
        link = models.AbhaLink(
            profile_id=profile.id,
            owner_user_id=profile.owner_user_id,
            abha_address=addr,
            abha_number_masked=masked_num,
            kyc_verified=True,
            status="linked",
            created_at=now,
            updated_at=now,
        )
        db.add(link)

    await db.commit()
    await db.refresh(link)
    return {
        "linked": True,
        "profile_id": profile.id,
        "abha_address": link.abha_address,
        "abha_number_masked": link.abha_number_masked,
        "kyc_verified": link.kyc_verified,
        "status": link.status,
    }


@router.delete("/link/{profile_id}")
async def unlink_abha_address(
    profile_id: int,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"})
    if not await crud.can_edit_profile(db, profile, current_user):
        raise HTTPException(status_code=403, detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "Not allowed to edit this profile"})

    res = await db.execute(select(models.AbhaLink).where(models.AbhaLink.profile_id == profile.id))
    link = res.scalars().first()
    if link:
        await db.delete(link)
        await db.commit()
    return {"linked": False, "profile_id": profile.id}


@router.get("/consents/{profile_id}")
async def list_abha_consents(
    profile_id: int,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, profile_id, current_user)
    if not profile:
        raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"})

    res = await db.execute(
        select(models.AbhaConsent)
        .where(models.AbhaConsent.profile_id == profile.id)
        .order_by(models.AbhaConsent.created_at.desc())
    )
    consents = res.scalars().all()
    return [
        {
            "id": c.id,
            "consent_artefact_id": c.consent_artefact_id,
            "hiu_name": c.hiu_name,
            "purpose": c.purpose,
            "hi_types": [t for t in c.hi_types.split(",") if t],
            "date_from": c.date_from,
            "date_to": c.date_to,
            "status": c.status,
            "expires_at": c.expires_at.isoformat(),
            "created_at": c.created_at.isoformat(),
        }
        for c in consents
    ]


@router.post("/consents")
async def create_abha_consent(
    payload: AbhaConsentCreateRequest,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    profile = await crud.get_profile_if_accessible(db, payload.profile_id, current_user)
    if not profile:
        raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND", "message": "Profile not found"})
    if not await crud.can_edit_profile(db, profile, current_user):
        raise HTTPException(status_code=403, detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "Not allowed to manage consents"})

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    consent = models.AbhaConsent(
        profile_id=profile.id,
        owner_user_id=profile.owner_user_id,
        consent_artefact_id=f"ABDM-{uuid.uuid4().hex[:12].upper()}",
        hiu_name=payload.hiu_name.strip(),
        purpose=payload.purpose.strip(),
        hi_types=",".join(payload.hi_types),
        date_from=payload.date_from,
        date_to=payload.date_to,
        status="granted",
        expires_at=now + timedelta(hours=payload.duration_hours),
        created_at=now,
    )
    db.add(consent)
    await db.commit()
    await db.refresh(consent)
    return {
        "id": consent.id,
        "consent_artefact_id": consent.consent_artefact_id,
        "status": consent.status,
        "expires_at": consent.expires_at.isoformat(),
    }


@router.post("/consents/{consent_id}/revoke")
async def revoke_abha_consent(
    consent_id: int,
    current_user: models.PhrUser = Depends(_get_current_user),
    db: Session = Depends(get_db),
):
    res = await db.execute(select(models.AbhaConsent).where(models.AbhaConsent.id == consent_id))
    consent = res.scalars().first()
    if not consent:
        raise HTTPException(status_code=404, detail={"code": "CONSENT_NOT_FOUND", "message": "Consent artefact not found"})

    profile = await crud.get_profile_if_accessible(db, consent.profile_id, current_user)
    if not profile or not await crud.can_edit_profile(db, profile, current_user):
        raise HTTPException(status_code=403, detail={"code": "PROFILE_EDIT_FORBIDDEN", "message": "Not allowed to revoke consent"})

    consent.status = "revoked"
    await db.commit()
    return {"id": consent.id, "status": consent.status}
