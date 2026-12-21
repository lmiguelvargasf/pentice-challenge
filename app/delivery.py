import asyncio
import logging
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError

from .bookings import Booking, Bookings
from .checklist import Checklist
from .events import log_event
from .guest import Ack, Confirmation, SimulatedGuests
from .storage import JsonFile

MAX_DELAY = 30.0


def utc_now() -> datetime:
    return datetime.now(UTC)


class DeliveryWorker:
    """The booking file is the queue. Wake-ups only reduce latency."""

    def __init__(
        self,
        bookings: JsonFile[Bookings],
        guests: SimulatedGuests,
        retry_seconds: float = 1.0,
    ):
        self.bookings = bookings
        self.guests = guests
        self.retry_seconds = retry_seconds
        self.wake = asyncio.Event()
        self.stopping = False

    def stop(self) -> None:
        self.stopping = True
        self.wake.set()

    async def run(self) -> None:
        while not self.stopping:
            self.wake.clear()
            try:
                delay = await self._dispatch()
            except (OSError, ValidationError):
                log_event("booking_storage_unavailable", level=logging.ERROR)
                delay = 1.0
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _dispatch(self) -> float:
        # Periodically rescan even if a request ended after saving but before
        # signalling the worker. Never hold the file lock during delivery.
        next_check = utc_now() + timedelta(seconds=MAX_DELAY)
        snapshot = await self.bookings.read()
        for code, record in snapshot.by_code.items():
            if self.stopping:
                break
            if record.delivery.acknowledged:
                continue
            due = record.delivery.next_attempt_at
            if due is None or due <= utc_now():
                due = await self._attempt(code, record.booking)
                if due is None:
                    continue
            next_check = min(next_check, due)
        return max(0.0, (next_check - utc_now()).total_seconds())

    async def _attempt(self, code: str, booking: Booking) -> datetime | None:
        # Save a fallback deadline before sending. A crash or failed ACK write
        # leaves a counted attempt and an actionable retry on disk.
        def start_attempt(bookings: Bookings) -> tuple[int, datetime]:
            status = bookings.by_code[code].delivery
            exponent = min(status.attempts, 30)
            delay = min(self.retry_seconds * 2**exponent, MAX_DELAY)
            status.attempts += 1
            status.last_attempt_at = utc_now()
            status.next_attempt_at = status.last_attempt_at + timedelta(seconds=delay)
            return status.attempts, status.next_attempt_at

        number, deadline = await self.bookings.update(start_attempt)
        reservation_id = booking.reservation_id
        log_event("delivery_attempt", reservation_id, attempt=number)
        reason = await self._send_and_acknowledge(code, booking)
        if reason is None:
            log_event("delivery_acknowledged", reservation_id, attempt=number)
            return None

        log_event(
            "retry_scheduled",
            reservation_id,
            attempt=number,
            next_attempt_at=deadline,
            reason=reason,
            level=logging.WARNING,
        )
        return deadline

    async def _send_and_acknowledge(self, code: str, booking: Booking) -> str | None:
        """Return a retry reason unless the matching ACK is durable."""
        message = Confirmation(
            reservationId=booking.reservation_id,
            confirmationCode=code,
            checklist=Checklist(details=booking.pre_arrival)
            if booking.pre_arrival
            else None,
        )
        try:
            async with asyncio.timeout(5):
                ack = await self.guests.receive(booking.guest, message)
        except (OSError, ValidationError):
            return "channel_unavailable"
        if ack is None:
            return "missing_ack"
        if ack != Ack(booking.reservation_id):
            return "invalid_ack"

        def acknowledge(bookings: Bookings) -> None:
            status = bookings.by_code[code].delivery
            status.acknowledged = True
            status.acknowledged_at = utc_now()
            status.next_attempt_at = None

        try:
            await self.bookings.update(acknowledge)
        except (OSError, ValidationError):
            return "ack_persistence_failed"
        return None
