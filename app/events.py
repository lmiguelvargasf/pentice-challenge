import json
import logging
from datetime import UTC, datetime

logger = logging.getLogger("bookings.delivery")
logger.setLevel(logging.INFO)
if not logger.hasHandlers():
    logger.addHandler(logging.StreamHandler())


def log_event(
    event: str,
    reservation_id: str | None = None,
    *,
    attempt: int | None = None,
    next_attempt_at: datetime | None = None,
    reason: str | None = None,
    level: int = logging.INFO,
) -> None:
    """Only include delivery metadata. Never serialize payloads or exceptions."""
    fields = {
        "timestamp": datetime.now(UTC).isoformat(),
        "event": event,
        "reservationId": reservation_id,
        "attempt": attempt,
        "nextAttemptAt": next_attempt_at.isoformat() if next_attempt_at else None,
        "reason": reason,
    }
    logger.log(level, json.dumps({k: v for k, v in fields.items() if v is not None}))
