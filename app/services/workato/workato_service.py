import logging
import math
from html import escape

import httpx

from app.config import (
    WORKATO_ENABLED,
    WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL,
    WORKATO_TIMEOUT,
)

logger = logging.getLogger(__name__)


def redact_workato_requests(record: logging.LogRecord) -> bool:
    """Keep HTTPX request logging from revealing the webhook address."""
    try:
        url = httpx.URL(WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL)
    except httpx.InvalidURL:
        return True
    # HTTPX logs a normalized URL. Compare its request URL argument directly.
    return not url.host or not any(
        isinstance(argument, httpx.URL) and argument == url
        for argument in record.args or ()
    )


async def trigger_student_registration(
    client: httpx.AsyncClient,
    *,
    student_id: str,
    full_name: str,
    email: str,
    registered_at: str,
) -> bool:
    """Return whether Workato acknowledged the event."""
    if not WORKATO_ENABLED:
        return False

    try:
        url = httpx.URL(WORKATO_STUDENT_REGISTRATION_WEBHOOK_URL)
        timeout = float(WORKATO_TIMEOUT)
        if url.scheme != "https" or not url.host or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except (httpx.InvalidURL, ValueError):
        logger.error("Invalid Workato webhook URL or timeout configuration")
        return False

    event_id = f"student_registered_{student_id}"
    payload = {
        "event_id": event_id,
        "event_type": "student.registered",
        "student_id": student_id,
        # The existing Gmail action inserts this value into HTML body text.
        "name": escape(full_name),
        "email": email,
        "registered_at": registered_at,
        "source": "learnyah",
    }

    try:
        response = await client.post(
            url,
            json=payload,
            headers={"X-Workato-Dedup": event_id},
            timeout=timeout,
            follow_redirects=False,
        )
    except httpx.TimeoutException:
        logger.warning("Workato registration webhook timed out")
        return False
    except httpx.RequestError as exc:
        logger.warning("Workato registration webhook request failed (%s)", type(exc).__name__)
        return False

    code = response.status_code
    if response.is_success:
        try:
            acknowledged = not response.content or response.json() == {"status": "ok"}
        except ValueError:
            acknowledged = False
        if acknowledged:
            logger.info("Workato registration webhook acknowledged")
            return True
        logger.error("Unexpected Workato registration webhook response body (HTTP %d)", code)
        return False

    if code == 429 or response.is_server_error:
        logger.warning("Workato registration webhook temporarily unavailable (HTTP %d)", code)
    elif code in (401, 403):
        logger.error("Workato registration webhook authorization failed (HTTP %d)", code)
    elif response.is_client_error:
        logger.error("Workato registration webhook rejected (HTTP %d)", code)
    else:
        logger.error("Unexpected Workato registration webhook response (HTTP %d)", code)
    return False
