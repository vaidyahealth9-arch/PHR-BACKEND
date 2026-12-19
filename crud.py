from collections import namedtuple
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional

from sqlalchemy import and_, func
from sqlalchemy.future import select
from sqlalchemy.orm import Session, selectinload

import models
import schemas

logger = logging.getLogger(__name__)


from passlib.hash import pbkdf2_sha256


def hash_password(password: str) -> str:
    return pbkdf2_sha256.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False
    try:
        return pbkdf2_sha256.verify(plain_password, hashed_password)
    except Exception:
        return False



async def get_user_by_phone(db: Session, phone_number: str):
    result = await db.execute(select(models.PhrUser).filter(models.PhrUser.contact_phone == phone_number))
    return result.scalars().first()


async def get_user_by_email_or_phone(db: Session, identifier: str):
    clean_id = identifier.strip()
    digits = "".join(ch for ch in clean_id if ch.isdigit())
    normalized_phone = digits[-10:] if len(digits) >= 10 else clean_id
    
    result = await db.execute(
        select(models.PhrUser).filter(
            (models.PhrUser.contact_phone == normalized_phone) |
            (models.PhrUser.contact_phone == clean_id) |
            (func.lower(models.PhrUser.contact_email) == clean_id.lower())
        )
    )
    return result.scalars().first()


async def create_user(db: Session, user: schemas.UserCreate):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    hashed_pwd = hash_password(user.password) if user.password else None
    db_user = models.PhrUser(
        first_name=user.first_name,
        last_name=user.last_name,
        contact_phone=user.contact_phone,
        contact_email=user.contact_email,
        password_hash=hashed_pwd,
        gender=user.gender,
        date_of_birth=user.date_of_birth,
        address_line1=user.address_line1,
        city=user.city,
        state=user.state,
        postal_code=user.postal_code,
        country=user.country,
        created_at=now,
        updated_at=now,
    )
    db.add(db_user)
    await db.commit()
    await db.refresh(db_user)
    return db_user



async def update_user_profile(db: Session, user: models.PhrUser, payload: schemas.UserProfileUpdateRequest):
    updates = payload.model_dump(exclude_unset=True)
    blood_group = updates.pop("blood_group", None)
    
    for key, value in updates.items():
        setattr(user, key, value)

    user.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    
    if blood_group is not None:
        primary_profile = await ensure_primary_profile(db, user)
        primary_profile.blood_group = blood_group
        primary_profile.updated_at = user.updated_at
        db.add(primary_profile)

    await db.commit()
    await db.refresh(user)
    return user


async def get_patient_by_phone(db: Session, phone_number: str):
    result = await db.execute(select(models.Patient).filter(models.Patient.contact_phone == phone_number))
    return result.scalars().first()


async def get_records(
    db: Session,
    patient_id: int,
    search: str | None = None,
    status: str | None = None,
    record_type: str | None = None,
    source: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    page: int = 1,
    page_size: int = 20,
    sort_by: str = "date",
    sort_order: str = "desc",
):
    normalized_record_type = (record_type or "").strip().lower()
    if normalized_record_type and normalized_record_type != "lab_report":
        return [], 0

    query = (
        select(
            models.ServiceRequest.id,
            models.ServiceRequest.local_order_value,
            models.ServiceRequest.order_date,
            models.Organization.organization_name,
            models.ServiceRequest.status,
            models.Test.test_name,
        )
        .select_from(models.ServiceRequest)
        .join(models.Encounter, models.Encounter.id == models.ServiceRequest.encounter_id)
        .join(models.Organization, models.Organization.id == models.Encounter.service_provider_id)
        .join(models.ServiceRequestItem, models.ServiceRequest.id == models.ServiceRequestItem.service_request_id)
        .join(models.Test, models.Test.id == models.ServiceRequestItem.test_id)
        .where(models.ServiceRequest.patient_id == patient_id)
    )

    if search:
        query = query.where(
            (models.Test.test_name.ilike(f"%{search}%"))
            | (models.ServiceRequest.local_order_value.ilike(f"%{search}%"))
        )

    if status:
        query = query.where(func.lower(models.ServiceRequest.status) == status.lower())

    if source:
        query = query.where(models.Organization.organization_name.ilike(f"%{source}%"))

    if from_date:
        query = query.where(models.ServiceRequest.order_date >= from_date)

    if to_date:
        query = query.where(models.ServiceRequest.order_date <= to_date)

    result = await db.execute(query)
    rows = result.all()

    grouped_records: dict[int, dict] = {}
    for row in rows:
        if row.id not in grouped_records:
            grouped_records[row.id] = {
                "id": row.id,
                "local_order_value": row.local_order_value,
                "order_date": row.order_date,
                "organization_name": row.organization_name,
                "status": row.status,
                "test_names": [],
                "record_type": "lab_report",
            }
        grouped_records[row.id]["test_names"].append(row.test_name)

    records = list(grouped_records.values())

    sort_direction = (sort_order or "desc").lower()
    sort_field = (sort_by or "date").lower()

    def sort_key(item: dict):
        if sort_field == "display_id":
            key_value = (item.get("local_order_value") or "").lower()
        elif sort_field == "status":
            key_value = (item.get("status") or "").lower()
        elif sort_field == "source":
            key_value = (item.get("organization_name") or "").lower()
        elif sort_field == "type":
            key_value = (item.get("record_type") or "").lower()
        else:
            key_value = item.get("order_date")
        return (key_value, item.get("id", 0))

    records = sorted(records, key=sort_key, reverse=sort_direction == "desc")

    total = len(records)
    safe_page = max(1, page)
    safe_page_size = min(max(1, page_size), 100)
    start = (safe_page - 1) * safe_page_size
    end = start + safe_page_size
    paginated = records[start:end]

    RecordRow = namedtuple(
        "RecordRow",
        [
            "id",
            "local_order_value",
            "order_date",
            "organization_name",
            "status",
            "test_names",
            "record_type",
        ],
    )
    return [RecordRow(**data) for data in paginated], total


async def get_record_details(db: Session, record_id: int, patient_id: int):
    query = (
        select(models.ServiceRequest)
        .options(
            selectinload(models.ServiceRequest.patient),
            selectinload(models.ServiceRequest.requester),
            selectinload(models.ServiceRequest.encounter).selectinload(models.Encounter.organization),
            selectinload(models.ServiceRequest.items).selectinload(models.ServiceRequestItem.test),
            selectinload(models.ServiceRequest.observations).options(
                selectinload(models.Observation.test_analyte).selectinload(models.TestAnalyte.test),
                selectinload(models.Observation.unit),
                selectinload(models.Observation.reference_range),
            ),
        )
        .where(and_(models.ServiceRequest.id == record_id, models.ServiceRequest.patient_id == patient_id))
    )

    result = await db.execute(query)
    service_request = result.scalars().first()

    if not service_request:
        return None

    patient = service_request.patient
    organization_name = "Unknown Lab"
    if service_request.encounter and service_request.encounter.organization:
        organization_name = service_request.encounter.organization.organization_name

    practitioner = service_request.requester

    order_details = schemas.Record(
        order_id=service_request.id,
        display_id=service_request.local_order_value,
        date=service_request.order_date.isoformat(),
        lab_name=organization_name,
        status=service_request.status,
        test_names=[item.test.test_name for item in service_request.items] if service_request.items else [],
        metadata=schemas.RecordMetadata(
            record_type="lab_report",
            source=organization_name,
            source_type="lab",
            tags=[item.test.test_name for item in service_request.items] if service_request.items else [],
        ),
        patient=patient,
        encounter=service_request.encounter,
        requester=practitioner,
    )

    analytes = []
    for obs in service_request.observations or []:
        try:
            result_str = str(obs.value_numeric) if obs.value_numeric is not None else obs.value_string
            status_color = "GREEN"

            if obs.value_numeric is not None and obs.reference_range:
                val = float(obs.value_numeric)
                low = float(obs.reference_range.low_value) if obs.reference_range.low_value is not None else None
                high = float(obs.reference_range.high_value) if obs.reference_range.high_value is not None else None

                if low is not None and val < low:
                    status_color = "RED"
                elif high is not None and val > high:
                    status_color = "RED"
                elif low is not None and high is not None:
                    span = high - low
                    if span > 0:
                        band = span * 0.1
                        if val <= (low + band) or val >= (high - band):
                            status_color = "AMBER"

            if status_color == "GREEN" and obs.interpretation_code:
                code = obs.interpretation_code.strip().upper()
                if code in ("H", "HH", "L", "LL", "A", "ABNORMAL", "POSITIVE", "reactive", "POS", "R"):
                    status_color = "RED"
                elif "BORDERLINE" in code or "WARN" in code or "AMBER" in code:
                    status_color = "AMBER"

            analytes.append(
                schemas.Analyte(
                    name=obs.test_analyte.analyte_name if obs.test_analyte else "Unknown",
                    result=result_str or "",
                    unit=obs.unit.name if obs.unit else "",
                    reference_range=obs.reference_range.text_range if obs.reference_range else "",
                    status_color=status_color,
                    method=(obs.test_analyte.test.method or "") if obs.test_analyte and obs.test_analyte.test else "",
                )
            )
        except Exception:
            continue

    return schemas.RecordDetails(order_details=order_details, analytes=analytes)


async def ensure_primary_profile(db: Session, owner_user: models.PhrUser):
    result = await db.execute(
        select(models.Profile).where(
            and_(models.Profile.owner_user_id == owner_user.id, models.Profile.is_primary == True)
        )
    )
    primary_profile = result.scalars().first()
    if primary_profile:
        return primary_profile

    full_name = " ".join([n for n in [owner_user.first_name, owner_user.last_name] if n]).strip() or "User"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    primary_profile = models.Profile(
        owner_user_id=owner_user.id,
        full_name=full_name,
        relationship_type="self",
        is_primary=True,
        date_of_birth=owner_user.date_of_birth,
        gender=owner_user.gender,
        created_at=now,
        updated_at=now,
    )
    db.add(primary_profile)
    await db.commit()
    await db.refresh(primary_profile)
    return primary_profile


async def list_owned_profiles(db: Session, current_user: models.PhrUser):
    await ensure_primary_profile(db, current_user)

    owned_result = await db.execute(
        select(models.Profile)
        .where(models.Profile.owner_user_id == current_user.id)
        .order_by(models.Profile.is_primary.desc(), models.Profile.id.asc())
    )
    return list(owned_result.scalars().all())


async def list_accessible_profiles(db: Session, current_user: models.PhrUser):
    await ensure_primary_profile(db, current_user)

    owned_result = await db.execute(select(models.Profile).where(models.Profile.owner_user_id == current_user.id))
    owned_profiles = list(owned_result.scalars().all())

    caregiver_result = await db.execute(
        select(models.Profile)
        .join(models.ProfileCaregiver, models.ProfileCaregiver.profile_id == models.Profile.id)
        .where(
            and_(
                models.ProfileCaregiver.caregiver_user_id == current_user.id,
                models.ProfileCaregiver.can_view == True,
            )
        )
    )
    caregiver_profiles = list(caregiver_result.scalars().all())

    unique = {p.id: p for p in owned_profiles}
    for p in caregiver_profiles:
        unique[p.id] = p
    return list(unique.values())


async def get_profile_if_accessible(db: Session, profile_id: int, current_user: models.PhrUser):
    result = await db.execute(select(models.Profile).where(models.Profile.id == profile_id))
    profile = result.scalars().first()
    if not profile:
        return None

    if profile.owner_user_id == current_user.id:
        return profile

    caregiver_result = await db.execute(
        select(models.ProfileCaregiver).where(
            and_(
                models.ProfileCaregiver.profile_id == profile.id,
                models.ProfileCaregiver.caregiver_user_id == current_user.id,
                models.ProfileCaregiver.can_view == True,
            )
        )
    )
    caregiver_link = caregiver_result.scalars().first()
    if caregiver_link:
        return profile

    return None


async def can_edit_profile(db: Session, profile: models.Profile, current_user: models.PhrUser):
    if profile.owner_user_id == current_user.id:
        return True

    caregiver_result = await db.execute(
        select(models.ProfileCaregiver).where(
            and_(
                models.ProfileCaregiver.profile_id == profile.id,
                models.ProfileCaregiver.caregiver_user_id == current_user.id,
                models.ProfileCaregiver.can_edit == True,
            )
        )
    )
    return caregiver_result.scalars().first() is not None


async def create_profile(db: Session, owner_user: models.PhrUser, data: schemas.ProfileCreateRequest):
    relationship = data.relationship
    is_primary = relationship == "self"

    if is_primary:
        existing_primary = await db.execute(
            select(models.Profile).where(
                and_(models.Profile.owner_user_id == owner_user.id, models.Profile.is_primary == True)
            )
        )
        if existing_primary.scalars().first():
            is_primary = False
            relationship = "other"

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    profile = models.Profile(
        owner_user_id=owner_user.id,
        full_name=data.full_name,
        relationship_type=relationship,
        date_of_birth=data.date_of_birth,
        gender=data.gender,
        blood_group=data.blood_group,
        is_primary=is_primary,
        created_at=now,
        updated_at=now,
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    return profile


async def update_profile(db: Session, profile: models.Profile, data: schemas.ProfileUpdateRequest):
    updates = data.model_dump(exclude_unset=True)
    for key, value in updates.items():
        setattr(profile, key, value)
    profile.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    await db.refresh(profile)
    return profile


async def delete_profile(db: Session, profile: models.Profile):
    await db.delete(profile)
    await db.commit()


async def grant_caregiver_permission(
    db: Session,
    profile: models.Profile,
    caregiver_user: models.PhrUser,
    can_view: bool,
    can_edit: bool,
):
    result = await db.execute(
        select(models.ProfileCaregiver).where(
            and_(
                models.ProfileCaregiver.profile_id == profile.id,
                models.ProfileCaregiver.caregiver_user_id == caregiver_user.id,
            )
        )
    )
    existing = result.scalars().first()

    if existing:
        existing.can_view = can_view
        existing.can_edit = can_edit
        permission = existing
    else:
        permission = models.ProfileCaregiver(
            profile_id=profile.id,
            caregiver_user_id=caregiver_user.id,
            can_view=can_view,
            can_edit=can_edit,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(permission)

    await db.commit()
    await db.refresh(permission)
    return permission


async def list_caregiver_permissions(db: Session, profile: models.Profile):
    result = await db.execute(
        select(models.ProfileCaregiver)
        .options(selectinload(models.ProfileCaregiver.caregiver_user))
        .where(models.ProfileCaregiver.profile_id == profile.id)
    )
    return result.scalars().all()


async def revoke_caregiver_permission(db: Session, profile: models.Profile, caregiver_user_id: int):
    result = await db.execute(
        select(models.ProfileCaregiver).where(
            and_(
                models.ProfileCaregiver.profile_id == profile.id,
                models.ProfileCaregiver.caregiver_user_id == caregiver_user_id,
            )
        )
    )
    permission = result.scalars().first()
    if not permission:
        return False
    await db.delete(permission)
    await db.commit()
    return True


async def create_uploaded_record(
    db: Session,
    *,
    profile: models.Profile,
    owner_user: models.PhrUser,
    record_type: str,
    title: str,
    description: str | None,
    issued_date,
    source_facility: str | None,
    source_doctor: str | None,
    file_name: str,
    file_path: str,
    mime_type: str,
    file_size_bytes: int,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    record = models.UploadedRecord(
        profile_id=profile.id,
        owner_user_id=owner_user.id,
        record_type=record_type,
        title=title,
        description=description,
        issued_date=issued_date,
        source_facility=source_facility,
        source_doctor=source_doctor,
        file_name=file_name,
        file_path=file_path,
        mime_type=mime_type,
        file_size_bytes=file_size_bytes,
        upload_status="uploaded",
        created_at=now,
        updated_at=now,
    )
    db.add(record)
    await db.flush()

    ocr = models.OCRExtraction(
        record_id=record.id,
        status="pending",
        created_at=now,
        updated_at=now,
    )
    db.add(ocr)

    await db.commit()
    await db.refresh(record)
    return record


async def get_uploaded_record_if_accessible(db: Session, record_id: int, current_user: models.PhrUser):
    result = await db.execute(
        select(models.UploadedRecord)
        .options(
            selectinload(models.UploadedRecord.profile),
            selectinload(models.UploadedRecord.ocr_result),
            selectinload(models.UploadedRecord.analytes),
        )
        .where(models.UploadedRecord.id == record_id)
    )
    record = result.scalars().first()
    if not record:
        return None

    profile = await get_profile_if_accessible(db, record.profile_id, current_user)
    if not profile:
        return None

    return record


async def delete_uploaded_record(db: Session, record: models.UploadedRecord):
    await db.delete(record)
    await db.commit()


async def replace_uploaded_record_file(
    db: Session,
    record: models.UploadedRecord,
    *,
    file_name: str,
    file_path: str,
    mime_type: str,
    file_size_bytes: int,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    record.file_name = file_name
    record.file_path = file_path
    record.mime_type = mime_type
    record.file_size_bytes = file_size_bytes
    record.upload_status = "uploaded"
    record.updated_at = now

    if record.ocr_result:
        record.ocr_result.status = "pending"
        record.ocr_result.extracted_record_type = None
        record.ocr_result.extracted_title = None
        record.ocr_result.extracted_issued_date = None
        record.ocr_result.extracted_source_facility = None
        record.ocr_result.extracted_source_doctor = None
        record.ocr_result.extracted_tags = None
        record.ocr_result.confidence = None
        record.ocr_result.raw_text = None
        record.ocr_result.is_confirmed = False
        record.ocr_result.confirmed_tags = None
        record.ocr_result.updated_at = now

    await _replace_record_analytes(db, record, [], is_confirmed=False)
    await db.commit()
    await db.refresh(record)
    return record


async def create_share_link(
    db: Session,
    record_id: Optional[int],
    owner_user_id: int,
    recipient_email: Optional[str] = None,
    access_duration_hours: int = 24,
    lims_order_id: Optional[int] = None,
    lims_owner_phone: Optional[str] = None,
) -> models.ShareLink:
    import secrets

    token = secrets.token_urlsafe(16)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires_at = now + timedelta(hours=access_duration_hours)

    share_link = models.ShareLink(
        record_id=record_id,
        lims_order_id=lims_order_id,
        lims_owner_phone=lims_owner_phone,
        owner_user_id=owner_user_id,
        token=token,
        recipient_email=recipient_email,
        access_duration_hours=access_duration_hours,
        created_at=now,
        expires_at=expires_at,
        is_revoked=False,
    )
    db.add(share_link)
    await db.commit()
    await db.refresh(share_link)
    return share_link


async def get_share_link_by_token(db: Session, token: str) -> Optional[models.ShareLink]:
    result = await db.execute(
        select(models.ShareLink)
        .options(selectinload(models.ShareLink.record), selectinload(models.ShareLink.owner_user))
        .where(models.ShareLink.token == token)
    )
    link = result.scalars().first()
    if not link:
        return None

    if link.is_revoked:
        return None

    now = datetime.now(timezone.utc)
    expires_at_aware = link.expires_at.replace(tzinfo=timezone.utc) if link.expires_at.tzinfo is None else link.expires_at
    if expires_at_aware < now:
        return None

    return link


async def revoke_share_link(
    db: Session,
    record_id: Optional[int],
    token: str,
    owner_user_id: int,
    lims_order_id: Optional[int] = None,
) -> bool:
    target_filter = (
        models.ShareLink.lims_order_id == lims_order_id
        if lims_order_id is not None
        else models.ShareLink.record_id == record_id
    )
    result = await db.execute(
        select(models.ShareLink).where(
            models.ShareLink.token == token,
            target_filter,
            models.ShareLink.owner_user_id == owner_user_id,
        )
    )
    link = result.scalars().first()
    if not link:
        return False

    link.is_revoked = True
    db.add(link)
    await db.commit()
    return True


async def list_share_links(
    db: Session,
    record_id: Optional[int],
    owner_user_id: int,
    lims_order_id: Optional[int] = None,
) -> list[models.ShareLink]:
    target_filter = (
        models.ShareLink.lims_order_id == lims_order_id
        if lims_order_id is not None
        else models.ShareLink.record_id == record_id
    )
    result = await db.execute(
        select(models.ShareLink).where(
            target_filter,
            models.ShareLink.owner_user_id == owner_user_id,
        )
    )
    return result.scalars().all()


async def cleanup_expired_share_links(db: Session) -> int:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = await db.execute(
        select(models.ShareLink).where(
            models.ShareLink.expires_at < now,
            models.ShareLink.is_revoked == False,
        )
    )
    links = result.scalars().all()
    count = len(links)

    for link in links:
        link.is_revoked = True
        db.add(link)

    await db.commit()
    return count


async def generate_trend_data(
    db: Session,
    profile_id: int,
    analyte: str,
    days: int = 30,
) -> Optional[dict]:
    start_date = (datetime.now(timezone.utc) - timedelta(days=days)).replace(tzinfo=None)
    analyte_lower = analyte.strip().lower()

    result = await db.execute(
        select(models.UploadedAnalyte, models.UploadedRecord)
        .join(models.UploadedRecord, models.UploadedAnalyte.record_id == models.UploadedRecord.id)
        .where(
            models.UploadedRecord.profile_id == profile_id,
            models.UploadedRecord.created_at >= start_date,
            models.UploadedAnalyte.numeric_value.isnot(None),
        )
        .order_by(models.UploadedRecord.created_at.asc())
    )
    rows = result.all()

    trend_data = []
    unit_val = None
    ref_range_str = None
    for analyte_row, record in rows:
        if analyte_lower not in (analyte_row.analyte_name or "").lower():
            continue
        val = float(analyte_row.numeric_value)
        unit_val = unit_val or analyte_row.unit
        ref_range_str = ref_range_str or analyte_row.reference_range
        trend_data.append(
            {
                "date": (record.issued_date or record.created_at.date()),
                "value": val,
                "unit": analyte_row.unit or "",
                "status": analyte_row.status or "normal",
            }
        )

    if not trend_data:
        return None

    values = [dp["value"] for dp in trend_data]
    min_val = min(values)
    max_val = max(values)
    avg_val = sum(values) / len(values)

    split_idx = max(1, len(values) // 3)
    first_third_avg = sum(values[:split_idx]) / split_idx
    last_third_avg = sum(values[-split_idx:]) / split_idx if split_idx > 0 else avg_val

    if last_third_avg < first_third_avg * 0.95:
        trend_direction = "improving"
    elif last_third_avg > first_third_avg * 1.05:
        trend_direction = "worsening"
    else:
        trend_direction = "stable"

    return {
        "trend_data": trend_data,
        "statistics": {
            "min": min_val,
            "max": max_val,
            "avg": round(avg_val, 2),
            "trend_direction": trend_direction,
        },
        "reference_range": {
            "raw": ref_range_str,
            "unit": unit_val or "",
        },
    }


def build_lims_report_summary(record_id: int, lims_details: dict) -> dict:
    """Build a report summary payload from LIMS report details."""
    analytes = lims_details.get("analytes") or []
    key_findings = []
    for a in analytes:
        color = str(a.get("statusColor") or a.get("status_color") or "").upper()
        status_val = "high" if color == "RED" else ("low" if color == "AMBER" else "normal")
        raw_result = a.get("result")
        try:
            parsed_val = float(raw_result) if raw_result is not None else raw_result
        except (TypeError, ValueError):
            parsed_val = raw_result
        ref_range = str(a.get("referenceRange") or a.get("reference_range") or "").strip()
        key_findings.append(
            {
                "analyte": a.get("name") or "Parameter",
                "value": parsed_val,
                "unit": a.get("unit") or "",
                "status": status_val,
                "clinical_note": (
                    f"Reference range: {ref_range}" if ref_range else f"Status: {status_val}"
                ),
                "test_name": (str(a.get("testName") or a.get("test_name") or "").strip() or None),
            }
        )

    lab_name = lims_details.get("labName") or "Lab"
    created_at = str(lims_details.get("createdAt") or "")[:10] or "unknown date"
    tests = lims_details.get("tests") or []
    title = ", ".join(tests) if tests else f"Lab Report ({lims_details.get('localOrderValue') or record_id})"
    abnormal_count = sum(1 for f in key_findings if f["status"] in {"high", "low"})
    summary_text = (
        f"This lab report from {lab_name} dated {created_at} "
        f"contains {len(key_findings)} parameter(s)"
        + (f", with {abnormal_count} outside the printed reference range." if abnormal_count else ".")
    )
    return {
        "record_id": record_id,
        "title": title,
        "summary_text": summary_text,
        "key_findings": key_findings,
        "clinical_significance": (
            "Please review these findings with your healthcare provider alongside the original report."
        ),
        "confidence": 1.0,
        "disclaimer": (
            "DISCLAIMER: This summary is automatically generated and should not be considered as medical advice. "
            "Always consult a qualified healthcare professional for medical guidance."
        ),
    }


async def generate_report_summary(
    db: Session,
    record_id: int,
) -> Optional[dict]:
    result = await db.execute(
        select(models.UploadedRecord)
        .options(
            selectinload(models.UploadedRecord.ocr_result),
            selectinload(models.UploadedRecord.analytes),
        )
        .where(models.UploadedRecord.id == record_id)
    )
    record = result.scalars().first()

    if not record or not record.ocr_result:
        return None

    ocr = record.ocr_result
    key_findings = []
    for a in (record.analytes or []):
        key_findings.append(
            {
                "analyte": a.analyte_name,
                "value": float(a.numeric_value) if a.numeric_value is not None else a.value,
                "unit": a.unit or "",
                "status": a.status or "normal",
                "clinical_note": (
                    f"Reference range: {a.reference_range}"
                    if a.reference_range
                    else f"Status: {a.status or 'normal'}"
                ),
                "test_name": (str(a.test_name or "").strip() or None),
            }
        )

    record_type = ocr.extracted_record_type or record.record_type or "lab report"
    facility = ocr.extracted_source_facility or record.source_facility or "unknown facility"
    doctor = ocr.extracted_source_doctor or record.source_doctor or "doctor"
    abnormal_count = sum(1 for f in key_findings if f["status"] in {"high", "low"})

    summary_text = (
        f"This {record_type} from {facility} dated {ocr.extracted_issued_date or record.issued_date or 'unknown date'} "
        f"({doctor}) contains {len(key_findings)} extracted parameter(s)"
        + (f", with {abnormal_count} outside the printed reference range." if abnormal_count else ".")
    )

    clinical_significance = (
        "Please review these extracted findings with your healthcare provider alongside the original report."
    )

    return {
        "record_id": record_id,
        "title": record.title,
        "summary_text": summary_text,
        "key_findings": key_findings,
        "clinical_significance": clinical_significance,
        "confidence": float(ocr.confidence) if ocr.confidence is not None else 0.85,
        "disclaimer": (
            "DISCLAIMER: This summary is automatically generated and should not be considered as medical advice. "
            "Always consult a qualified healthcare professional for medical guidance."
        ),
    }


async def mark_ocr_processing(db: Session, record: models.UploadedRecord):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    record.upload_status = "ocr_processing"
    record.updated_at = now
    if record.ocr_result:
        record.ocr_result.status = "processing"
        record.ocr_result.updated_at = now
    await db.commit()
    await db.refresh(record)
    return record


async def _replace_record_analytes(
    db: Session,
    record: models.UploadedRecord,
    analytes: list[dict],
    *,
    is_confirmed: bool,
) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    existing_res = await db.execute(
        select(models.UploadedAnalyte).where(models.UploadedAnalyte.record_id == record.id)
    )
    for old_row in existing_res.scalars().all():
        await db.delete(old_row)

    for item in analytes:
        name = str(item.get("analyte_name") or "").strip()
        val_str = str(item.get("value") or "").strip()
        if not name or not val_str:
            continue
        num_val = item.get("numeric_value")
        if num_val is None:
            try:
                num_val = float(val_str)
            except (TypeError, ValueError):
                num_val = None
        db.add(
            models.UploadedAnalyte(
                record_id=record.id,
                profile_id=record.profile_id,
                analyte_name=name[:120],
                test_name=(str(item.get("test_name") or "").strip()[:160] or None),
                value=val_str[:64],
                numeric_value=num_val,
                unit=(str(item.get("unit") or "").strip()[:40] or None),
                reference_range=(str(item.get("reference_range") or "").strip()[:120] or None),
                status=str(item.get("status") or "normal")[:20],
                is_confirmed=is_confirmed,
                created_at=now,
            )
        )


async def complete_ocr_extraction(
    db: Session,
    record: models.UploadedRecord,
    *,
    extracted_record_type: str,
    extracted_title: str,
    extracted_issued_date,
    extracted_source_facility: str | None,
    extracted_source_doctor: str | None,
    extracted_tags: list[str],
    confidence: float,
    raw_text: str,
    analytes: list[dict] | None = None,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    created_ocr = None
    if not record.ocr_result:
        ocr = models.OCRExtraction(
            record_id=record.id,
            created_at=now,
            updated_at=now,
        )
        db.add(ocr)
        await db.flush()
        created_ocr = ocr

    record.upload_status = "ocr_completed"
    record.updated_at = now

    ocr_result = record.ocr_result or created_ocr
    ocr_result.status = "completed"
    ocr_result.extracted_record_type = extracted_record_type
    ocr_result.extracted_title = extracted_title
    ocr_result.extracted_issued_date = extracted_issued_date
    ocr_result.extracted_source_facility = extracted_source_facility
    ocr_result.extracted_source_doctor = extracted_source_doctor
    ocr_result.extracted_tags = ",".join(extracted_tags)
    ocr_result.confidence = confidence
    ocr_result.raw_text = raw_text
    ocr_result.updated_at = now

    if analytes is not None:
        await _replace_record_analytes(db, record, analytes, is_confirmed=False)

    await db.commit()
    refreshed = await db.execute(
        select(models.UploadedRecord)
        .options(selectinload(models.UploadedRecord.ocr_result), selectinload(models.UploadedRecord.analytes))
        .where(models.UploadedRecord.id == record.id)
        .execution_options(populate_existing=True)
    )
    return refreshed.scalars().first() or record


async def confirm_ocr_tags(db: Session, record: models.UploadedRecord, payload: schemas.OCRConfirmRequest):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if not record.ocr_result:
        return None

    if payload.title is not None:
        record.title = payload.title
    if payload.record_type is not None:
        record.record_type = payload.record_type
    if payload.issued_date is not None:
        record.issued_date = payload.issued_date
    if payload.source_facility is not None:
        record.source_facility = payload.source_facility
    if payload.source_doctor is not None:
        record.source_doctor = payload.source_doctor

    record.upload_status = "tags_confirmed"
    record.updated_at = now

    ocr = record.ocr_result
    ocr.is_confirmed = True
    ocr.confirmed_tags = ",".join(payload.confirmed_tags)
    ocr.updated_at = now

    # Measure pre- vs post-confirmation OCR accuracy for prompt observability
    existing_analytes_res = await db.execute(
        select(models.UploadedAnalyte).where(models.UploadedAnalyte.record_id == record.id)
    )
    previous_analytes = list(existing_analytes_res.scalars().all())
    if payload.analytes is not None:
        confirmed_map = {
            a.analyte_name.strip().lower(): str(a.value).strip()
            for a in payload.analytes
            if a.analyte_name.strip()
        }
        extracted_map = {
            (row.analyte_name or "").strip().lower(): str(row.value or "").strip()
            for row in previous_analytes
        }
        matched_values = sum(
            1 for name, val in extracted_map.items() if name in confirmed_map and confirmed_map[name] == val
        )
        edited_values = sum(
            1 for name, val in extracted_map.items() if name in confirmed_map and confirmed_map[name] != val
        )
        removed_count = sum(1 for name in extracted_map if name not in confirmed_map)
        added_count = sum(1 for name in confirmed_map if name not in extracted_map)
    else:
        matched_values = len(previous_analytes)
        edited_values = 0
        removed_count = 0
        added_count = 0

    meta_checks = {
        "title_unchanged": (payload.title is None or payload.title == ocr.extracted_title),
        "record_type_unchanged": (payload.record_type is None or payload.record_type == ocr.extracted_record_type),
        "issued_date_unchanged": (payload.issued_date is None or payload.issued_date == ocr.extracted_issued_date),
        "facility_unchanged": (
            payload.source_facility is None or payload.source_facility == ocr.extracted_source_facility
        ),
        "doctor_unchanged": (payload.source_doctor is None or payload.source_doctor == ocr.extracted_source_doctor),
    }
    logger.info(
        "OCR_CONFIRM_ACCURACY record_id=%s confidence=%s matched_analytes=%d edited_analytes=%d "
        "removed_analytes=%d added_analytes=%d meta_unchanged=%s",
        record.id,
        float(ocr.confidence) if ocr.confidence is not None else None,
        matched_values,
        edited_values,
        removed_count,
        added_count,
        meta_checks,
    )

    if payload.analytes is not None:
        await _replace_record_analytes(
            db,
            record,
            [a.model_dump() for a in payload.analytes],
            is_confirmed=True,
        )
    else:
        for row in previous_analytes:
            row.is_confirmed = True

    await db.commit()
    refreshed = await db.execute(
        select(models.UploadedRecord)
        .options(selectinload(models.UploadedRecord.ocr_result), selectinload(models.UploadedRecord.analytes))
        .where(models.UploadedRecord.id == record.id)
        .execution_options(populate_existing=True)
    )
    return refreshed.scalars().first() or record


async def generate_access_code(db: Session, user_id: int) -> models.PhrAccessCode:
    import secrets
    import string
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires_at = now + timedelta(minutes=5)
    chars = string.ascii_uppercase + string.digits

    for _ in range(10):
        code = "".join(secrets.choice(chars) for _ in range(6))
        existing_res = await db.execute(
            select(models.PhrAccessCode.id).filter(models.PhrAccessCode.code == code)
        )
        if existing_res.scalars().first() is not None:
            continue

        db_code = models.PhrAccessCode(
            code=code,
            user_id=user_id,
            expires_at=expires_at,
            is_used=False,
        )
        db.add(db_code)
        try:
            await db.commit()
            await db.refresh(db_code)
            return db_code
        except IntegrityError:
            await db.rollback()
            continue

    raise RuntimeError("Failed to generate a unique access code after multiple attempts")


async def validate_and_use_access_code(db: Session, code: str, mobile: str) -> Optional[models.PhrUser]:
    from sqlalchemy import update

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    upper_code = code.strip().upper()

    result = await db.execute(
        select(models.PhrAccessCode).filter(
            models.PhrAccessCode.code == upper_code,
            models.PhrAccessCode.expires_at > now,
            models.PhrAccessCode.is_used == False,
        ).options(selectinload(models.PhrAccessCode.user))
    )
    access_code = result.scalars().first()
    if not access_code or not access_code.user:
        return None

    # Validate the mobile number matches the user's phone number
    def normalize_phone(val: str | None) -> str | None:
        if not val:
            return None
        digits = "".join(ch for ch in str(val) if ch.isdigit())
        if not digits:
            return None
        return digits[-10:] if len(digits) >= 10 else digits

    expected_mobile = normalize_phone(mobile)
    user_mobile = normalize_phone(access_code.user.contact_phone)

    if not expected_mobile or expected_mobile != user_mobile:
        return None

    # Atomic single-use claim to prevent concurrent double-redemption.
    claim = await db.execute(
        update(models.PhrAccessCode)
        .where(
            models.PhrAccessCode.id == access_code.id,
            models.PhrAccessCode.is_used == False,
            models.PhrAccessCode.expires_at > now,
        )
        .values(is_used=True)
    )
    if claim.rowcount != 1:
        await db.rollback()
        return None

    await db.commit()
    return access_code.user

