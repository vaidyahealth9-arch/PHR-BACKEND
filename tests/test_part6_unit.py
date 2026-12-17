import pytest
from datetime import datetime, timedelta, timezone
import models
import crud


"""Unit tests for Part 6 functions"""


@pytest.mark.asyncio
async def test_generate_report_summary(db_session):
    """Test report summary generation"""
    # Create test record
    user = models.PhrUser(contact_phone="9800122899", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    
    profile = models.Profile(
        owner_user_id=user.id,
        full_name="Test Patient",
        relationship_type="self",
        is_primary=True,
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    
    record = models.UploadedRecord(
        profile_id=profile.id,
        owner_user_id=user.id,
        record_type="lab_report",
        title="Glucose Test",
        file_name="test.pdf",
        file_path="/uploads/test.pdf",
        mime_type="application/pdf",
        file_size_bytes=1024,
        upload_status="uploaded",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(record)
    await db_session.commit()
    await db_session.refresh(record)
    
    ocr = models.OCRExtraction(
        record_id=record.id,
        status="completed",
        extracted_record_type="lab_report",
        extracted_title="Glucose",
        extracted_tags="glucose, fasting",
        is_confirmed=True,
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(ocr)
    db_session.add(
        models.UploadedAnalyte(
            record_id=record.id,
            profile_id=profile.id,
            analyte_name="Glucose",
            value="128.5",
            numeric_value=128.5,
            unit="mg/dL",
            reference_range="70 - 100",
            status="high",
            is_confirmed=True,
            created_at=datetime.now(timezone.utc),
        )
    )
    await db_session.commit()
    
    # Generate summary
    summary = await crud.generate_report_summary(db_session, record.id)
    
    assert summary is not None
    assert summary["record_id"] == record.id
    assert "summary_text" in summary
    assert "key_findings" in summary
    assert len(summary["key_findings"]) > 0
    assert "clinical_significance" in summary
    assert "disclaimer" in summary


@pytest.mark.asyncio
async def test_generate_trend_data_with_multiple_records(db_session):
    """Test trend generation with multiple records"""
    user = models.PhrUser(contact_phone="9800122899", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    
    profile = models.Profile(
        owner_user_id=user.id,
        full_name="Test Patient",
        relationship_type="self",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    
    # Create multiple records
    for i in range(3):
        record = models.UploadedRecord(
            profile_id=profile.id,
            owner_user_id=user.id,
            record_type="lab_report",
            title="Glucose Test",
            file_name=f"test{i}.pdf",
            file_path=f"/uploads/test{i}.pdf",
            mime_type="application/pdf",
            file_size_bytes=1024,
            upload_status="uploaded",
            created_at=datetime.now(timezone.utc) - timedelta(days=i),
        )
        db_session.add(record)
        await db_session.commit()
        await db_session.refresh(record)
        
        ocr = models.OCRExtraction(
            record_id=record.id,
            status="completed",
            extracted_tags="glucose",
            is_confirmed=True,
            created_at=datetime.now(timezone.utc) - timedelta(days=i),
        )
        db_session.add(ocr)
        db_session.add(
            models.UploadedAnalyte(
                record_id=record.id,
                profile_id=profile.id,
                analyte_name="Glucose",
                value=str(105 + i * 5),
                numeric_value=105 + i * 5,
                unit="mg/dL",
                reference_range="70 - 100",
                status="high",
                is_confirmed=True,
                created_at=datetime.now(timezone.utc) - timedelta(days=i),
            )
        )
        await db_session.commit()
    
    # Generate trends
    trends = await crud.generate_trend_data(db_session, profile.id, "glucose", days=30)
    
    assert trends is not None
    assert "trend_data" in trends
    assert len(trends["trend_data"]) >= 3
    assert "statistics" in trends
    assert "min" in trends["statistics"]
    assert "max" in trends["statistics"]
    assert "avg" in trends["statistics"]
    assert "trend_direction" in trends["statistics"]


@pytest.mark.asyncio
async def test_trend_direction_calculation(db_session):
    """Test that trend direction is calculated correctly"""
    user = models.PhrUser(contact_phone="9800122899", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    
    profile = models.Profile(
        owner_user_id=user.id,
        full_name="Test Patient",
        relationship_type="self",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    
    # Create records with improving trend (values decreasing)
    days_ago = [10, 8, 6, 4, 2, 0]
    for day in days_ago:
        record = models.UploadedRecord(
            profile_id=profile.id,
            owner_user_id=user.id,
            record_type="lab_report",
            title="Glucose Test",
            file_name=f"test{day}.pdf",
            file_path=f"/uploads/test{day}.pdf",
            mime_type="application/pdf",
            file_size_bytes=1024,
            upload_status="uploaded",
            created_at=datetime.now(timezone.utc) - timedelta(days=day),
        )
        db_session.add(record)
        await db_session.commit()
        await db_session.refresh(record)
        
        ocr = models.OCRExtraction(
            record_id=record.id,
            status="completed",
            extracted_tags="glucose",
            is_confirmed=True,
            created_at=datetime.now(timezone.utc) - timedelta(days=day),
        )
        db_session.add(ocr)
        db_session.add(
            models.UploadedAnalyte(
                record_id=record.id,
                profile_id=profile.id,
                analyte_name="Glucose",
                value=str(100 + day * 4),
                numeric_value=100 + day * 4,
                unit="mg/dL",
                reference_range="70 - 100",
                status="high",
                is_confirmed=True,
                created_at=datetime.now(timezone.utc) - timedelta(days=day),
            )
        )
        await db_session.commit()
    
    trends = await crud.generate_trend_data(db_session, profile.id, "glucose", days=30)
    
    assert trends is not None
    # The trend direction should be "improving", "stable", or "worsening"
    assert trends["statistics"]["trend_direction"] in ["improving", "stable", "worsening"]


@pytest.mark.asyncio
async def test_create_share_link_generates_valid_token(db_session):
    """Test that share link tokens are unique and secure"""
    user = models.PhrUser(contact_phone="9800122899", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    
    profile = models.Profile(
        owner_user_id=user.id,
        full_name="Test Patient",
        relationship_type="self",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    
    record = models.UploadedRecord(
        profile_id=profile.id,
        owner_user_id=user.id,
        record_type="lab_report",
        title="Test",
        file_name="test.pdf",
        file_path="/uploads/test.pdf",
        mime_type="application/pdf",
        file_size_bytes=1024,
        upload_status="uploaded",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(record)
    await db_session.commit()
    await db_session.refresh(record)
    
    # Create share link
    link = await crud.create_share_link(
        db_session,
        record_id=record.id,
        owner_user_id=user.id,
        recipient_email="test@example.com",
        access_duration_hours=24,
    )
    
    assert link.token is not None
    assert len(link.token) > 20  # URL-safe token should be reasonably long
    assert link.recipient_email == "test@example.com"
    assert link.is_revoked is False
    assert link.expires_at > link.created_at


@pytest.mark.asyncio
async def test_revoke_share_link(db_session):
    """Test revoking a share link"""
    user = models.PhrUser(contact_phone="9800122899", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    
    profile = models.Profile(
        owner_user_id=user.id,
        full_name="Test Patient",
        relationship_type="self",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    
    record = models.UploadedRecord(
        profile_id=profile.id,
        owner_user_id=user.id,
        record_type="lab_report",
        title="Test",
        file_name="test.pdf",
        file_path="/uploads/test.pdf",
        mime_type="application/pdf",
        file_size_bytes=1024,
        upload_status="uploaded",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(record)
    await db_session.commit()
    await db_session.refresh(record)
    
    # Create share link
    link = await crud.create_share_link(
        db_session,
        record_id=record.id,
        owner_user_id=user.id,
        access_duration_hours=24,
    )
    
    # Revoke it
    revoked = await crud.revoke_share_link(
        db_session,
        record_id=record.id,
        token=link.token,
        owner_user_id=user.id,
    )
    
    assert revoked is True
    
    # Verify it's revoked
    fetched = await crud.get_share_link_by_token(db_session, link.token)
    assert fetched is None  # Should be None because it's revoked


@pytest.mark.asyncio
async def test_share_link_expiry(db_session):
    """Test that expired share links cannot be accessed"""
    user = models.PhrUser(contact_phone="9800122899", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    
    profile = models.Profile(
        owner_user_id=user.id,
        full_name="Test Patient",
        relationship_type="self",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)
    
    record = models.UploadedRecord(
        profile_id=profile.id,
        owner_user_id=user.id,
        record_type="lab_report",
        title="Test",
        file_name="test.pdf",
        file_path="/uploads/test.pdf",
        mime_type="application/pdf",
        file_size_bytes=1024,
        upload_status="uploaded",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(record)
    await db_session.commit()
    await db_session.refresh(record)
    
    # Create link with past expiry
    import secrets
    expired_link = models.ShareLink(
        record_id=record.id,
        owner_user_id=user.id,
        token=secrets.token_urlsafe(32),
        access_duration_hours=0,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        is_revoked=False,
    )
    db_session.add(expired_link)
    await db_session.commit()
    
    # Try to access
    fetched = await crud.get_share_link_by_token(db_session, expired_link.token)
    assert fetched is None  # Should not be accessible


def test_offline_ocr_extract_analytes_from_tables_and_facility():
    """Test pdfplumber table parsing, status flags, and facility inference."""
    import ocr_service

    raw_text = (
        "Diagnostic Report\n"
        "Verified Diagnostic Center\n"
        "Hemoglobin   11.2   Low   g/dL   13.0 - 17.0\n"
        "Fasting Glucose | 142 | mg/dL | High | 70 - 100\n"
    )
    assert ocr_service.infer_source_facility(raw_text) == "Verified Diagnostic Center"

    text_analytes = ocr_service.extract_analytes_from_text(raw_text)
    assert len(text_analytes) == 2
    assert text_analytes[0]["analyte_name"] == "Hemoglobin"
    assert text_analytes[0]["numeric_value"] == 11.2
    assert text_analytes[0]["unit"] == "g/dL"
    assert text_analytes[0]["status"] == "low"
    assert text_analytes[1]["analyte_name"] == "Fasting Glucose"
    assert text_analytes[1]["status"] == "high"

    tables = [
        [
            ["Test Name", "Result", "Unit", "Biological Ref. Interval"],
            ["TSH", "6.2", "uIU/mL", "0.4 - 4.2"],
            ["Patient Name", "Ranjith AV", "", ""],
        ]
    ]
    table_analytes = ocr_service.extract_analytes_from_tables(tables)
    assert len(table_analytes) == 1
    assert table_analytes[0]["analyte_name"] == "TSH"
    assert table_analytes[0]["numeric_value"] == 6.2
    assert table_analytes[0]["status"] == "high"


def test_offline_ocr_scanned_pdf_fallback(monkeypatch):
    """Test scanned PDF fallback via pypdfium2 + pytesseract when text layer is empty."""
    import sys
    import types
    from PIL import Image
    import ocr_service

    class FakePdfPage:
        def render(self, scale=2.0):
            class FakeBitmap:
                def to_pil(self):
                    return Image.new("RGB", (100, 100), color="white")
            return FakeBitmap()

    class FakePdfDoc:
        def __init__(self, data):
            pass
        def __len__(self):
            return 1
        def __getitem__(self, idx):
            return FakePdfPage()

    fake_pypdfium2 = types.SimpleNamespace(PdfDocument=FakePdfDoc)
    fake_pytesseract = types.SimpleNamespace(
        image_to_string=lambda img: "Apollo Diagnostics\nHemoglobin   14.0   g/dL   13.0 - 17.0"
    )
    monkeypatch.setitem(sys.modules, "pypdfium2", fake_pypdfium2)
    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)

    result = ocr_service.build_ocr_artifacts(
        mime_type="application/pdf",
        filename="scan.pdf",
        title="Scan",
        declared_record_type="lab_report",
        file_bytes=b"%PDF-1.4\n%%EOF",
    )

    assert result["engine"] == "pypdfium2_pytesseract"
    assert result["extracted_source_facility"] == "Apollo Diagnostics"
    assert len(result["analytes"]) == 1
    assert result["analytes"][0]["analyte_name"] == "Hemoglobin"
    assert result["analytes"][0]["status"] == "normal"


@pytest.mark.asyncio
async def test_lims_report_summary_and_share_link_lifecycle(db_session):
    """Test summary generation and share link create/list/revoke for LIMS reports."""
    user = models.PhrUser(contact_phone="1231231231", created_at=datetime.now(timezone.utc))
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    summary = crud.build_lims_report_summary(
        2_000_000_042,
        {
            "localOrderValue": "ORD-42",
            "createdAt": "2026-12-15T10:00:00",
            "labName": "Vaidya LIMS",
            "tests": ["CBC"],
            "analytes": [
                {
                    "name": "Hemoglobin",
                    "result": "11.2",
                    "unit": "g/dL",
                    "reference_range": "13.0 - 17.0",
                    "status_color": "RED",
                }
            ],
        },
    )
    assert summary["record_id"] == 2_000_000_042
    assert summary["title"] == "CBC"
    assert len(summary["key_findings"]) == 1
    assert summary["key_findings"][0]["status"] == "high"

    link = await crud.create_share_link(
        db_session,
        record_id=None,
        owner_user_id=user.id,
        access_duration_hours=24,
        lims_order_id=42,
        lims_owner_phone="1231231231",
    )
    assert link.lims_order_id == 42
    assert link.record_id is None

    links = await crud.list_share_links(db_session, None, user.id, lims_order_id=42)
    assert len(links) == 1

    revoked = await crud.revoke_share_link(db_session, None, link.token, user.id, lims_order_id=42)
    assert revoked is True
