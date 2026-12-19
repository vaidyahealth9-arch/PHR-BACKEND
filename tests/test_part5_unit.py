from pathlib import Path

from ocr_service import (
    build_ocr_artifacts,
    infer_issued_date,
    infer_issued_date_from_text,
    infer_record_type,
    infer_record_type_from_text,
    infer_tags,
    infer_tags_from_text,
)


def test_infer_record_type_prefers_declared_value():
    assert infer_record_type("scan.pdf", declared="radiology") == "radiology"


def test_infer_record_type_from_filename():
    assert infer_record_type("mri_brain_report.pdf") == "radiology"
    assert infer_record_type("rx_march.jpg") == "prescription"


def test_infer_tags_and_date():
    tags = infer_tags("CBC and Glucose report", "report_12_02_2026.pdf")
    assert "CBC" in tags
    assert "Glucose" in tags

    parsed = infer_issued_date("invoice_2026-02-12_report")
    assert parsed is not None
    assert parsed.isoformat() == "2026-02-12"


def test_infer_record_type_from_text_and_tags_from_text():
    text = "Prescription advised by Dr. Ravi for tablet use"
    assert infer_record_type_from_text(text, fallback_filename="file.pdf") == "prescription"

    tags = infer_tags_from_text("Report", "report.pdf", "HbA1c and glucose levels are high")
    assert "HBA1C" in tags
    assert "Glucose" in tags


def test_infer_issued_date_from_text_with_label():
    text = "Collected On: 14/03/2026"
    parsed = infer_issued_date_from_text(text)
    assert parsed is not None
    assert parsed.isoformat() == "2026-03-14"


def test_build_ocr_artifacts_graceful_when_no_engine(tmp_path: Path):
    txt_file = tmp_path / "sample.txt"
    txt_file.write_text("random plain text", encoding="utf-8")

    artifacts = build_ocr_artifacts(
        file_path=str(txt_file),
        mime_type="text/plain",
        filename="sample.txt",
        title="Sample",
        declared_record_type=None,
    )

    assert artifacts["engine"] == "none"
    assert artifacts["extracted_title"] == "Sample"
    assert artifacts["extracted_record_type"] in {"lab_report", "prescription", "radiology"}


def test_enhanced_image_ocr_picks_best_pass():
    from types import SimpleNamespace
    from PIL import Image
    from ocr_service import _extract_image_text_from_pil_enhanced

    img = Image.new("RGB", (200, 100), color="white")
    calls = []

    def fake_image_to_string(_variant, config=""):
        calls.append(config)
        if "--psm 4" in config:
            return "Hemoglobin   13.8   g/dL   13.0 - 17.0\nWBC Count   6500   /cumm   4000 - 11000"
        return "blurry text"

    fake_tesseract = SimpleNamespace(image_to_string=fake_image_to_string)
    text, engine = _extract_image_text_from_pil_enhanced(img, fake_tesseract)

    assert engine == "pytesseract_enhanced"
    assert "Hemoglobin" in text
    assert len(calls) == 9  # 3 image variants x 3 PSM configs


def test_compute_extraction_confidence_prefers_structured_output():
    from datetime import date
    from ocr_service import _compute_extraction_confidence

    noisy_score = _compute_extraction_confidence(
        raw_text="### @@@ !!! ??? 123 ### @@@",
        analytes=[],
        extracted_issued_date=None,
        extracted_source_facility=None,
        extracted_source_doctor=None,
        engine="pytesseract",
    )
    structured_score = _compute_extraction_confidence(
        raw_text="City Pathology Lab\nDr. Mehta\n" + ("Hemoglobin 13.8 g/dL 13.0-17.0\n" * 10),
        analytes=[
            {"numeric_value": 13.8, "unit": "g/dL", "reference_range": "13.0-17.0"},
            {"numeric_value": 6500, "unit": "/cumm", "reference_range": "4000-11000"},
            {"numeric_value": 250000, "unit": "/cumm", "reference_range": "150000-450000"},
            {"numeric_value": 42, "unit": "%", "reference_range": "40-50"},
        ],
        extracted_issued_date=date(2026, 3, 14),
        extracted_source_facility="City Pathology Lab",
        extracted_source_doctor="Dr. Mehta",
        engine="pdfplumber",
    )
    assert noisy_score < 0.45
    assert structured_score >= 0.85
    assert structured_score > noisy_score
