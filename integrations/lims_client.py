import os
import logging
import re
import uuid
from typing import Optional

from integrations.internal_service_client import InternalServiceClient

logger = logging.getLogger(__name__)

def _default_lims_base_url() -> str:
    # If backend is running in Docker, localhost points to the backend container itself.
    # On Docker Desktop (Windows/macOS), host.docker.internal routes to the host machine.
    if os.path.exists("/.dockerenv"):
        return "http://lims-backend:8080"
    return "http://localhost:8080"


LIMS_LOCAL_BASE_URL = os.getenv("LIMS_SERVICE_URL", os.getenv("LIMS_BASE_URL", _default_lims_base_url()))
LIMS_CLOUD_BASE_URL = os.getenv("LIMS_SERVICE_URL_CLOUD", LIMS_LOCAL_BASE_URL)

_internal_client = InternalServiceClient(
    service_name="lims",
    local_base_url=LIMS_LOCAL_BASE_URL,
    cloud_base_url=LIMS_CLOUD_BASE_URL,
    timeout_seconds=12.0,
    max_retries=3,
    circuit_failure_threshold=5,
    circuit_cooldown_seconds=30,
)


async def close_lims_client() -> None:
    """Close shared outbound HTTP pool on application shutdown."""
    await _internal_client.aclose()


def _mask_mobile(mobile: str) -> str:
    digits = re.sub(r"\D", "", str(mobile or ""))
    return f"***{digits[-4:]}" if len(digits) > 4 else "****"


async def get_lims_reports(mobile: str) -> list[dict]:
    masked = _mask_mobile(mobile)
    logger.info("Fetching LIMS reports for mobile: %s", masked)
    try:
        response = await _internal_client.request(
            method="GET",
            path="/api/integration/phr/reports",
            params={"mobile": mobile},
            timeout_seconds=10.0,
            user_mobile=mobile,
        )
        if response.status_code == 200:
            reports = response.json()
            logger.info("Successfully fetched %s reports from LIMS for %s", len(reports), masked)
            return reports
        logger.error("LIMS reports fetch error: status=%s for %s", response.status_code, masked)
        return []
    except Exception as e:
        logger.error("LIMS reports connection error: %s", str(e))
        return []


async def get_lims_bills(mobile: str, patient_name: Optional[str] = None) -> list[dict]:
    masked = _mask_mobile(mobile)
    logger.info("Fetching LIMS bills for mobile: %s", masked)
    params = {"mobile": mobile}
    if patient_name:
        params["patientName"] = patient_name
    try:
        response = await _internal_client.request(
            method="GET",
            path="/api/integration/phr/bills",
            params=params,
            timeout_seconds=10.0,
            user_mobile=mobile,
        )
        if response.status_code == 200:
            bills = response.json()
            logger.info("Successfully fetched %s bills from LIMS for %s", len(bills), masked)
            return bills
        logger.error("LIMS bills fetch error: status=%s for %s", response.status_code, masked)
        return []
    except Exception as e:
        logger.error("LIMS bills connection error: %s", str(e))
        return []


async def get_lims_report_details(report_id: int, mobile: str) -> dict | None:
    logger.info("Fetching LIMS report details for ID: %s", report_id)
    try:
        response = await _internal_client.request(
            method="GET",
            path=f"/api/integration/phr/reports/{report_id}",
            params={"mobile": mobile},
            timeout_seconds=10.0,
            user_mobile=mobile,
        )
        if response.status_code == 200:
            logger.info("Successfully fetched LIMS report details for %s", report_id)
            return response.json()
        logger.error("LIMS report details fetch error: status=%s report_id=%s", response.status_code, report_id)
        return None
    except Exception as e:
        logger.error("LIMS report details connection error: %s", str(e))
        return None


def _extract_filename_from_disposition(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    match = re.search(r'filename="?([^";]+)"?', header_value)
    return match.group(1).strip() if match else None


async def get_lims_report_pdf(
    report_id: int,
    mobile: str,
    report_type: str = "regular",
    with_header: bool = True,
) -> tuple[bytes, str, Optional[str]] | None:
    logger.info("Fetching LIMS report PDF for ID: %s", report_id)
    try:
        response = await _internal_client.request(
            method="GET",
            path=f"/api/integration/phr/reports/{report_id}/pdf",
            params={
                "mobile": mobile,
                "reportType": report_type,
                "withHeader": str(with_header).lower(),
            },
            timeout_seconds=30.0,
            user_mobile=mobile,
        )
        if response.status_code == 200:
            content_type = response.headers.get("content-type", "application/pdf")
            filename = _extract_filename_from_disposition(response.headers.get("content-disposition"))
            logger.info("Successfully fetched LIMS report PDF for %s (filename=%s)", report_id, filename)
            return response.content, content_type, filename

        logger.error("LIMS report PDF fetch error: status=%s report_id=%s", response.status_code, report_id)
        return None
    except Exception as e:
        logger.error("LIMS report PDF connection error: %s", str(e))
        return None

async def get_lims_analyte_history(mobile: str, patient_name: Optional[str] = None) -> dict | None:
    masked = _mask_mobile(mobile)
    logger.info("Fetching LIMS analyte history for mobile: %s", masked)
    params = {"mobile": mobile}
    if patient_name:
        params["patientName"] = patient_name
    try:
        response = await _internal_client.request(
            method="GET",
            path="/api/integration/phr/analyte-history",
            params=params,
            timeout_seconds=15.0,
            user_mobile=mobile,
        )
        if response.status_code == 200:
            data = response.json()
            logger.info("Successfully fetched LIMS analyte history for %s", masked)
            return data
        logger.error("LIMS analyte history fetch error: status=%s for %s", response.status_code, masked)
        return None
    except Exception as e:
        logger.error("LIMS analyte history connection error: %s", str(e))
        return None


async def get_lims_lab_info(org_id: int) -> dict | None:
    logger.info("Fetching LIMS lab info for orgId=%s", org_id)
    try:
        response = await _internal_client.request(
            method="GET",
            path="/api/integration/phr/lab-info",
            params={"orgId": org_id},
            timeout_seconds=10.0,
        )
        if response.status_code == 200:
            return response.json()
        logger.error("LIMS lab info fetch error: status=%s orgId=%s", response.status_code, org_id)
        return None
    except Exception as e:
        logger.error("LIMS lab info connection error: %s", str(e))
        return None


async def submit_lims_walkin_checkin(
    payload: dict,
    mobile: str,
    idempotency_key: Optional[str] = None,
) -> dict | None:
    masked = _mask_mobile(mobile)
    idem_key = idempotency_key or str(uuid.uuid4())
    logger.info("Submitting LIMS walk-in check-in for mobile=%s orgId=%s", masked, payload.get("organizationId"))
    try:
        response = await _internal_client.request(
            method="POST",
            path="/api/integration/phr/walkin-checkin",
            json=payload,
            timeout_seconds=12.0,
            user_mobile=mobile,
            extra_headers={"Idempotency-Key": idem_key},
            allow_retry=False,
        )
        if response.status_code == 200:
            return response.json()
        logger.error("LIMS walk-in check-in error: status=%s orgId=%s", response.status_code, payload.get("organizationId"))
        return None
    except Exception as e:
        logger.error("LIMS walk-in check-in connection error: %s", str(e))
        return None
