from __future__ import annotations

from datetime import date
import io
import logging
from pathlib import Path
import re
from typing import Any

logger = logging.getLogger(__name__)


def infer_record_type(filename: str, declared: str | None = None) -> str:
    lowered = (declared or "").strip().lower()
    if lowered:
        return lowered

    name = filename.lower()
    if "prescription" in name or "rx" in name:
        return "prescription"
    if "xray" in name or "ct" in name or "mri" in name or "radiology" in name:
        return "radiology"
    return "lab_report"


def infer_record_type_from_text(raw_text: str, fallback_filename: str, declared: str | None = None) -> str:
    lowered = (declared or "").strip().lower()
    if lowered:
        return lowered

    text = (raw_text or "").lower()
    if any(token in text for token in ["prescription", "rx", "tablet", "capsule", "dosage"]):
        return "prescription"
    if any(token in text for token in ["x-ray", "xray", "mri", "ct scan", "radiology", "ultrasound"]):
        return "radiology"
    if any(token in text for token in ["hemoglobin", "cbc", "glucose", "wbc", "platelet", "analyte"]):
        return "lab_report"
    return infer_record_type(fallback_filename, declared)


def infer_tags(title: str | None, filename: str) -> list[str]:
    text = f"{title or ''} {filename}".lower()
    candidates = [
        "cbc",
        "glucose",
        "thyroid",
        "lft",
        "kft",
        "xray",
        "mri",
        "ct",
        "prescription",
    ]
    tags = [token.upper() if len(token) <= 3 else token.title() for token in candidates if token in text]
    return tags or ["General"]


def infer_tags_from_text(title: str | None, filename: str, raw_text: str) -> list[str]:
    text = f"{title or ''} {filename} {raw_text or ''}".lower()
    candidates = [
        "cbc",
        "glucose",
        "hba1c",
        "thyroid",
        "tsh",
        "lft",
        "kft",
        "creatinine",
        "lipid",
        "xray",
        "mri",
        "ct",
        "prescription",
        "blood pressure",
    ]
    force_upper = {"hba1c", "tsh", "lft", "kft", "cbc", "ct", "mri"}
    mapped: list[str] = []
    for token in candidates:
        if token in text:
            if token in force_upper:
                mapped.append(token.upper())
            else:
                mapped.append(token.upper() if len(token) <= 3 else token.title())
    return list(dict.fromkeys(mapped)) or infer_tags(title, filename)


_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def infer_issued_date(raw: str | None) -> date | None:
    if not raw:
        return None

    patterns = [r"(\d{4}-\d{2}-\d{2})", r"(\d{2}/\d{2}/\d{4})"]
    for pattern in patterns:
        match = re.search(pattern, raw)
        if match:
            value = match.group(1)
            try:
                if "/" in value:
                    day, month, year = value.split("/")
                    return date(int(year), int(month), int(day))
                return date.fromisoformat(value)
            except ValueError:
                return None

    named_match = re.search(r"\b([0-3]?\d)\s+([A-Za-z]{3,9})\s+(\d{4})\b", raw)
    if named_match:
        day_s, mon_s, year_s = named_match.groups()
        month_num = _MONTH_MAP.get(mon_s[:3].lower())
        if month_num:
            try:
                return date(int(year_s), month_num, int(day_s))
            except ValueError:
                return None

    return None


def infer_issued_date_from_text(raw_text: str | None) -> date | None:
    if not raw_text:
        return None

    direct_iso = infer_issued_date(raw_text)
    if direct_iso:
        return direct_iso

    patterns = [
        r"(?:date|dated|collected on|reported on)[:\s-]*([0-3]?\d[/-][0-1]?\d[/-]\d{4})",
        r"(?:date|dated|collected on|reported on)[:\s-]*(\d{4}[/-][0-1]?\d[/-][0-3]?\d)",
    ]
    for pattern in patterns:
        match = re.search(pattern, raw_text, flags=re.IGNORECASE)
        if match:
            parsed = infer_issued_date(match.group(1))
            if parsed:
                return parsed
    return None


def infer_source_facility(raw_text: str | None) -> str | None:
    if not raw_text:
        return None
    # Clean phone/separator suffixes on facility lines (e.g. "DRLOGY PATHOLOGY LAB \ 0123456789")
    for line in raw_text.splitlines()[:15]:
        cleaned_line = re.split(r"\s*[\\|]\s*|\s{2,}\d", line.strip())[0].strip(" :-")
        if not cleaned_line or len(cleaned_line) < 4:
            continue
        if re.search(
            r"(?:pathology\s+lab|hospital|laboratory|diagnostics?|diagnostic\s+cent(?:er|re)|medical\s+cent(?:er|re)|clinic)\b",
            cleaned_line,
            flags=re.IGNORECASE,
        ) and not re.search(r"^(?:diagnostic\s+report|lab\s+report)$", cleaned_line, flags=re.IGNORECASE):
            if len(cleaned_line) <= 80:
                return cleaned_line

    label_pattern = re.compile(
        r"(?:hospital|lab|laboratory|diagnostics?)\s*[:\-]\s*([A-Za-z0-9 .,&()-]{4,80})",
        re.IGNORECASE,
    )
    match = label_pattern.search(raw_text)
    if match:
        value = match.group(1).strip(" :-")
        if value and value.lower() not in {"report", "summary", "result", "results"}:
            return value
    return None


def infer_source_doctor(raw_text: str | None) -> str | None:
    if not raw_text:
        return None
    pattern = r"\bDr\.?\s+([A-Z][A-Za-z .'-]{2,50})"
    match = re.search(pattern, raw_text)
    if not match:
        return None
    candidate = re.split(
        r"\s{2,}|\n|\b(?:Reported|Collected|Registered|Received|Sample|MBBS|MD|DM)\b",
        match.group(1).strip(),
        flags=re.IGNORECASE,
    )[0].strip(" .:-(")
    if not candidate or any(tok in candidate.lower() for tok in ("sample type", "report date", "collection date")):
        return None
    return f"Dr. {candidate}"


def _extract_pdf_tables_and_text(
    file_bytes: bytes,
    *,
    enhanced: bool = False,
) -> tuple[str, list[list[list[str | None]]], str]:
    try:
        import pdfplumber  # type: ignore

        chunks: list[str] = []
        tables: list[list[list[str | None]]] = []
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                text = page.extract_text(layout=True) or page.extract_text() or ""
                if text.strip():
                    chunks.append(text)
                for table in page.extract_tables() or []:
                    if table:
                        tables.append(table)
        if chunks or tables:
            return "\n".join(chunks), tables, "pdfplumber"
    except Exception as exc:
        logger.warning("pdfplumber extraction failed: %s", exc)

    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(file_bytes))
        chunks = []
        for page in reader.pages:
            text = page.extract_text() or ""
            if text.strip():
                chunks.append(text)
        if chunks:
            return "\n".join(chunks), [], "pypdf"
    except Exception as exc:
        logger.warning("pypdf extraction failed: %s", exc)

    # Scanned/image-only PDF fallback using pypdfium2 + pytesseract
    try:
        import pypdfium2 as pdfium  # type: ignore
        import pytesseract  # type: ignore

        pdf_doc = pdfium.PdfDocument(file_bytes)
        chunks = []
        max_pages = min(len(pdf_doc), 10)
        render_scale = 3.0 if enhanced else 2.0
        for idx in range(max_pages):
            page = pdf_doc[idx]
            pil_image = page.render(scale=render_scale).to_pil()
            if enhanced:
                text, _ = _extract_image_text_from_pil_enhanced(pil_image, pytesseract)
            else:
                from PIL import ImageOps  # type: ignore

                processed = ImageOps.autocontrast(pil_image.convert("L"))
                text = pytesseract.image_to_string(processed) or ""
            if text.strip():
                chunks.append(text)
        if chunks:
            return "\n".join(chunks), [], "pypdfium2_pytesseract_enhanced" if enhanced else "pypdfium2_pytesseract"
    except Exception as exc:
        logger.warning("Scanned PDF OCR failed: %s", exc)

    return "", [], "none"


def _extract_pdf_text_bytes(file_bytes: bytes, *, enhanced: bool = False) -> tuple[str, str]:
    text, _, engine = _extract_pdf_tables_and_text(file_bytes, enhanced=enhanced)
    return text, engine


def _preprocess_image_for_ocr(image: Any) -> Any:
    from PIL import Image, ImageOps  # type: ignore

    img = ImageOps.exif_transpose(image).convert("L")
    width, height = img.size
    if min(width, height) < 1000 and min(width, height) > 0:
        scale = 2 if min(width, height) >= 500 else 3
        img = img.resize((width * scale, height * scale), Image.Resampling.LANCZOS)
    return ImageOps.autocontrast(img)


def _build_enhanced_image_variants(image: Any) -> list[Any]:
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps  # type: ignore

    base = ImageOps.exif_transpose(image).convert("L")
    width, height = base.size
    if min(width, height) < 1400 and min(width, height) > 0:
        scale = 2 if min(width, height) >= 700 else 3
        base = base.resize((width * scale, height * scale), Image.Resampling.LANCZOS)

    # Variant 1: Autocontrast + sharpen + contrast boost
    v1 = ImageEnhance.Contrast(ImageOps.autocontrast(base)).enhance(1.5).filter(ImageFilter.SHARPEN)

    # Variant 2: Denoise + unsharp mask for blurry camera shots
    v2 = (
        ImageOps.autocontrast(base)
        .filter(ImageFilter.MedianFilter(size=3))
        .filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
    )

    # Variant 3: Binarized high-contrast threshold based on image mean luminance
    hist = v1.histogram()
    total_px = sum(hist) or 1
    mean_val = sum(i * c for i, c in enumerate(hist)) / total_px
    cutoff = max(90, min(185, int(mean_val * 0.92)))
    v3 = v1.point(lambda p, c=cutoff: 255 if p > c else 0)

    return [v1, v2, v3]


def _score_ocr_pass(raw_text: str) -> tuple[int, int]:
    if not raw_text or not raw_text.strip():
        return (0, 0)
    analytes = extract_analytes_from_text(raw_text)
    alnum_count = sum(1 for ch in raw_text if ch.isalnum())
    return (len(analytes), alnum_count)


def _extract_image_text_from_pil_enhanced(image: Any, pytesseract: Any) -> tuple[str, str]:
    variants = _build_enhanced_image_variants(image)
    psm_configs = ("--oem 3 --psm 6", "--oem 3 --psm 4", "--oem 3 --psm 3")
    best_text = ""
    best_score = (0, 0)

    for variant in variants:
        for config in psm_configs:
            try:
                candidate = pytesseract.image_to_string(variant, config=config) or ""
            except TypeError:
                # Support simple test mocks that only accept (image)
                candidate = pytesseract.image_to_string(variant) or ""
            except Exception:
                continue
            score = _score_ocr_pass(candidate)
            if score > best_score:
                best_score = score
                best_text = candidate

    if best_text.strip():
        return best_text, "pytesseract_enhanced"
    return "", "none"


def _extract_image_text_bytes(file_bytes: bytes, *, enhanced: bool = False) -> tuple[str, str]:
    try:
        from PIL import Image  # type: ignore
        import pytesseract  # type: ignore

        image = Image.open(io.BytesIO(file_bytes))
        if enhanced:
            return _extract_image_text_from_pil_enhanced(image, pytesseract)
        processed = _preprocess_image_for_ocr(image)
        text = pytesseract.image_to_string(processed) or ""
        if text.strip():
            return text, "pytesseract"
    except Exception as exc:
        logger.warning("Tesseract image OCR failed: %s", exc)
    return "", "none"


def extract_text_from_document(
    file_path: str = "",
    mime_type: str | None = None,
    file_bytes: bytes | None = None,
    enhanced: bool = False,
) -> tuple[str, str]:
    data = file_bytes
    suffix = Path(file_path).suffix.lower() if file_path else ""
    if data is None:
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return "", "none"
        data = path.read_bytes()

    normalized_mime = (mime_type or "").lower()
    if normalized_mime == "application/pdf" or suffix == ".pdf":
        return _extract_pdf_text_bytes(data, enhanced=enhanced)

    if normalized_mime.startswith("image/") or suffix in {".png", ".jpg", ".jpeg", ".webp"}:
        return _extract_image_text_bytes(data, enhanced=enhanced)

    return "", "none"


def _compute_status_from_range(numeric_value: float | None, ref_range: str | None) -> str:
    if numeric_value is None or not ref_range:
        return "normal"
    match = re.search(r"(-?\d+(?:\.\d+)?)\s*[-–to]+\s*(-?\d+(?:\.\d+)?)", ref_range, re.IGNORECASE)
    if not match:
        return "normal"
    try:
        low = float(match.group(1))
        high = float(match.group(2))
        if numeric_value < low:
            return "low"
        if numeric_value > high:
            return "high"
        return "normal"
    except ValueError:
        return "normal"


_SKIP_ANALYTE_PREFIXES = (
    "page ",
    "date",
    "phone",
    "mobile",
    "age",
    "sex",
    "gender",
    "bill",
    "order",
    "reg",
    "id ",
    "pid",
    "patient",
    "referred",
    "sample",
    "collected",
    "registered",
    "reported",
    "received",
    "test name",
    "parameter",
    "investigation",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
    "mr.",
    "mrs.",
    "ms.",
    "me.",
    "dr.",
)

_STATUS_FLAGS = {"normal", "low", "high", "h", "l", "n", "borderline"}


def _build_analyte_row(
    name: str,
    val_str: str,
    unit: str | None,
    ref_range: str | None,
    explicit_flag: str | None = None,
    test_name: str | None = None,
) -> dict[str, Any]:
    try:
        numeric_val: float | None = float(val_str)
    except ValueError:
        numeric_val = None

    flag_lower = (explicit_flag or "").strip().lower()
    if flag_lower in {"h", "high"}:
        status = "high"
    elif flag_lower in {"l", "low"}:
        status = "low"
    elif flag_lower in {"n", "normal"}:
        status = "normal"
    else:
        status = _compute_status_from_range(numeric_val, ref_range)

    return {
        "analyte_name": name,
        "test_name": test_name,
        "value": val_str,
        "numeric_value": numeric_val,
        "unit": unit,
        "reference_range": ref_range,
        "status": status,
    }


def extract_analytes_from_tables(tables: list[list[list[str | None]]]) -> list[dict[str, Any]]:
    """Parse structured lab analyte rows from pdfplumber-extracted tables."""
    if not tables:
        return []

    analytes: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    num_re = re.compile(r"^(-?\d+(?:\.\d+)?)$")
    ref_re = re.compile(r"-?\d+(?:\.\d+)?\s*[-–to]+\s*-?\d+(?:\.\d+)?", re.IGNORECASE)

    for table in tables:
        col_map: dict[str, int] = {}
        for row in table:
            cells = [re.sub(r"\s+", " ", (c or "")).strip() for c in row]
            if not any(cells):
                continue

            lower_cells = [c.lower() for c in cells]
            if any(any(k in c for k in ("test", "parameter", "analyte", "investigation")) for c in lower_cells) and any(
                any(k in c for k in ("result", "value", "observed")) for c in lower_cells
            ):
                col_map = {}
                for idx, c in enumerate(lower_cells):
                    if any(k in c for k in ("test", "parameter", "analyte", "investigation")) and "name" not in col_map:
                        col_map["name"] = idx
                    elif any(k in c for k in ("result", "value", "observed")) and "value" not in col_map:
                        col_map["value"] = idx
                    elif "unit" in c and "unit" not in col_map:
                        col_map["unit"] = idx
                    elif any(k in c for k in ("ref", "range", "interval", "normal")) and "ref" not in col_map:
                        col_map["ref"] = idx
                    elif any(k in c for k in ("flag", "status", "remark")) and "status" not in col_map:
                        col_map["status"] = idx
                continue

            if "name" in col_map and "value" in col_map:
                name = cells[col_map["name"]] if col_map["name"] < len(cells) else ""
                val_cell = cells[col_map["value"]] if col_map["value"] < len(cells) else ""
                unit = (cells[col_map["unit"]] if "unit" in col_map and col_map["unit"] < len(cells) else "") or None
                ref_range = (cells[col_map["ref"]] if "ref" in col_map and col_map["ref"] < len(cells) else "") or None
                flag = (cells[col_map["status"]] if "status" in col_map and col_map["status"] < len(cells) else "") or None
            else:
                non_empty = [c for c in cells if c]
                if len(non_empty) < 2:
                    continue
                name = non_empty[0]
                val_cell = non_empty[1]
                unit = None
                ref_range = None
                flag = None
                for extra in non_empty[2:]:
                    if extra.lower() in _STATUS_FLAGS and not flag:
                        flag = extra
                    elif ref_re.search(extra) and not ref_range:
                        ref_range = extra
                    elif not unit:
                        unit = extra

            if not name or len(name) < 2 or name.lower().startswith(_SKIP_ANALYTE_PREFIXES):
                continue
            val_match = num_re.match(val_cell.split()[0]) if val_cell else None
            if not val_match:
                continue
            val_str = val_match.group(1)

            key = name.lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            analytes.append(_build_analyte_row(name, val_str, unit, ref_range, flag))
            if len(analytes) >= 50:
                return analytes

    return analytes


_NON_ANALYTE_WORDS = (
    "demo-",
    "sr-",
    "generated",
    "normal:",
    "pre-diabetic",
    "diabetic",
    "verified diagnostic",
    "diagnostic report",
    "sample type",
    "collection date",
    "report date",
    "referring doctor",
    "patient name",
    "patient id",
)

_MONTH_TOKENS = set(_MONTH_MAP.keys()) | {
    "january", "february", "march", "april", "june", "july",
    "august", "september", "october", "november", "december",
}


def _preprocess_wrapped_lines(raw_text: str) -> list[str]:
    """Join wrapped analyte names (name on one line, indented numeric result on the next)."""
    raw_lines = raw_text.splitlines()
    merged: list[str] = []
    idx = 0
    while idx < len(raw_lines):
        cur = raw_lines[idx]
        cur_stripped = cur.strip()
        if (
            cur_stripped
            and idx + 1 < len(raw_lines)
            and not re.search(r"\d", cur_stripped)
            and not cur_stripped.lower().startswith(_SKIP_ANALYTE_PREFIXES)
            and not any(w in cur_stripped.lower() for w in _NON_ANALYTE_WORDS)
            and re.match(r"^\s{4,}-?\d+(?:\.\d+)?", raw_lines[idx + 1])
        ):
            merged.append(f"{cur_stripped}  {raw_lines[idx + 1].strip()}")
            idx += 2
            continue
        merged.append(cur)
        idx += 1
    return merged


_NON_ANALYTE_UNITS = {
    "am", "pm", "or.", "ref.", "years", "yrs", "year", "months", "month", "days", "day",
}

_KNOWN_SHORT_ANALYTES = {"hb", "mch", "mcv", "rdw", "tsh", "esr", "wbc", "rbc", "pcv", "alt", "ast", "alp", "bun", "crp"}


def extract_analytes_from_text(raw_text: str) -> list[dict[str, Any]]:
    """Parse structured lab analyte rows from OCR text using printed values and reference ranges."""
    if not raw_text:
        return []

    analytes: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    # Supports both:
    #   Name  Value  [Flag]  Unit     [Flag]  [RefRange]
    #   Name  Value  [Flag]  RefRange [Unit]
    ref_group = r"(?:Ref\.?\s*[:\-]?\s*)?(\(?\s*(?:-?\d+(?:\.\d+)?\s*[-–]\s*-?\d+(?:\.\d+)?|[<>]=?\s*-?\d+(?:\.\d+)?)\s*\)?)"
    unit_group = r"([a-zA-Z%/\u00b5\u03bc][a-zA-Z0-9^*/%.\u00b5\u03bc-]{0,18})"
    line_pattern = re.compile(
        rf"^\s*([A-Za-z][A-Za-z0-9 ()/%.,\u2013-]{{1,50}}?)\s*(?:[:|]\s*|\s+)(-?\d+(?:\.\d+)?)(?:\s*\*)?"
        rf"(?:\s+(High|Low|Normal|H|L)\b)?"
        rf"(?:\s+(?:{ref_group}\s+{unit_group}?|{unit_group}\s*(?:(High|Low|Normal|H|L)\b)?\s*(?:{ref_group})?))?",
        re.IGNORECASE,
    )

    current_test: str | None = None
    header_re = re.compile(r"^(?:\[[A-Z0-9 &/,-]+\]\s*)?([A-Z][A-Z0-9 ()/,&–-]{3,70})$")

    for line in _preprocess_wrapped_lines(raw_text):
        stripped = line.strip()
        lowered = stripped.lower()
        if len(stripped) < 5 or lowered.startswith(_SKIP_ANALYTE_PREFIXES) or any(w in lowered for w in _NON_ANALYTE_WORDS):
            continue
        if not re.search(r"\d", stripped) and not any(tok in lowered for tok in ("analyte", "result", "value", "unit", "reference", "method")):
            hdr_match = header_re.match(stripped)
            if hdr_match and len(stripped.split()) >= 2 and len(hdr_match.group(1).strip()) >= 8:
                current_test = hdr_match.group(1).strip(" :-[]")
                continue
        normalized_line = re.sub(r"\s*\|\s*", "  ", stripped)
        match = line_pattern.match(normalized_line)
        if not match:
            continue
        name = match.group(1).strip(" :-|.")
        val_str = match.group(2).strip()
        flag_1 = match.group(3)
        ref_before_unit = match.group(4)
        unit_after_ref = match.group(5)
        unit_before_ref = match.group(6)
        flag_2 = match.group(7)
        ref_after_unit = match.group(8)

        unit = (unit_after_ref or unit_before_ref or "").strip() or None
        ref_range = (ref_before_unit or ref_after_unit or "").strip("() ") or None
        flag = flag_1 or flag_2

        if unit and (unit.lower() in _MONTH_TOKENS or unit.lower() in _NON_ANALYTE_UNITS):
            continue
        if unit and unit.lower() in _STATUS_FLAGS:
            flag = flag or unit
            unit = None

        key = name.lower()
        if (
            key in seen_names
            or (len(name) < 4 and key not in _KNOWN_SHORT_ANALYTES and not any(c.isupper() for c in name))
            or len(name) < 2
            or key in {"normal", "generated", "page", "report"}
            or key.startswith(_SKIP_ANALYTE_PREFIXES)
            or any(w in key for w in _NON_ANALYTE_WORDS)
        ):
            continue
        seen_names.add(key)

        analytes.append(_build_analyte_row(name, val_str, unit, ref_range, flag, test_name=current_test))
        if len(analytes) >= 50:
            break

    return analytes


def _compute_extraction_confidence(
    *,
    raw_text: str,
    analytes: list[dict[str, Any]],
    extracted_issued_date: date | None,
    extracted_source_facility: str | None,
    extracted_source_doctor: str | None,
    engine: str,
) -> float:
    stripped = (raw_text or "").strip()
    if not stripped:
        return 0.25

    # Readability signal: penalize noisy/garbled OCR output with low alphanumeric ratio
    alnum = sum(1 for ch in stripped if ch.isalnum())
    non_ws = sum(1 for ch in stripped if not ch.isspace()) or 1
    readability = min(1.0, (alnum / non_ws) / 0.78)

    # Text volume signal (0.0 -> 0.25)
    if len(stripped) < 80:
        volume_score = 0.08
    elif len(stripped) < 250:
        volume_score = 0.16
    else:
        volume_score = 0.25

    # Structured analyte completeness signal (0.0 -> 0.35)
    if analytes:
        complete_rows = sum(
            1
            for a in analytes
            if a.get("numeric_value") is not None and (a.get("unit") or a.get("reference_range"))
        )
        completeness = complete_rows / len(analytes)
        count_factor = min(1.0, len(analytes) / 4.0)
        analyte_score = 0.15 + 0.20 * (0.5 * count_factor + 0.5 * completeness)
    else:
        analyte_score = 0.0

    # Metadata signal (0.0 -> 0.15)
    meta_hits = sum(
        1 for val in (extracted_issued_date, extracted_source_facility, extracted_source_doctor) if val
    )
    meta_score = 0.05 * meta_hits

    # Base engine reliability bonus (native PDF text is cleaner than camera OCR)
    engine_base = 0.20 if engine in {"pdfplumber", "pypdf"} else 0.12

    raw_score = (engine_base + volume_score + analyte_score + meta_score) * (0.55 + 0.45 * readability)
    return round(max(0.20, min(0.98, raw_score)), 2)


def build_ocr_artifacts(
    *,
    file_path: str = "",
    mime_type: str | None,
    filename: str,
    title: str | None,
    declared_record_type: str | None,
    file_bytes: bytes | None = None,
    enhanced: bool = False,
) -> dict[str, Any]:
    data = file_bytes
    if data is None and file_path:
        p = Path(file_path)
        if p.exists() and p.is_file():
            data = p.read_bytes()

    tables: list[list[list[str | None]]] = []
    suffix = Path(filename or file_path).suffix.lower()
    normalized_mime = (mime_type or "").lower()
    if data is not None and (normalized_mime == "application/pdf" or suffix == ".pdf"):
        raw_text, tables, engine = _extract_pdf_tables_and_text(data, enhanced=enhanced)
    else:
        raw_text, engine = extract_text_from_document(
            file_path=file_path,
            mime_type=mime_type,
            file_bytes=data,
            enhanced=enhanced,
        )

    table_analytes = extract_analytes_from_tables(tables)
    text_analytes = extract_analytes_from_text(raw_text)
    seen = {a["analyte_name"].lower() for a in table_analytes}
    analytes = table_analytes + [a for a in text_analytes if a["analyte_name"].lower() not in seen]
    analytes = analytes[:50]

    extracted_record_type = infer_record_type_from_text(raw_text, filename, declared=declared_record_type)
    extracted_title = title or filename
    extracted_issued_date = infer_issued_date_from_text(raw_text) or infer_issued_date(filename)
    extracted_source_facility = infer_source_facility(raw_text)
    extracted_source_doctor = infer_source_doctor(raw_text)
    extracted_tags = infer_tags_from_text(title, filename, raw_text)

    confidence = _compute_extraction_confidence(
        raw_text=raw_text,
        analytes=analytes,
        extracted_issued_date=extracted_issued_date,
        extracted_source_facility=extracted_source_facility,
        extracted_source_doctor=extracted_source_doctor,
        engine=engine,
    )

    return {
        "extracted_record_type": extracted_record_type,
        "extracted_title": extracted_title,
        "extracted_issued_date": extracted_issued_date,
        "extracted_source_facility": extracted_source_facility,
        "extracted_source_doctor": extracted_source_doctor,
        "extracted_tags": extracted_tags,
        "analytes": analytes,
        "confidence": confidence,
        "raw_text": raw_text,
        "engine": engine,
    }
