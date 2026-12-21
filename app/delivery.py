import asyncio
import logging
import time

from pydantic import ValidationError

from .bookings import Booking, Bookings
from .guest import Ack, Confirmation, SimulatedGuests
from .storage import JsonFile

logger = logging.getLogger(__name__)
MAX_DELAY = 30.0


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
                logger.error("Cannot access booking state. Retrying in one second.")
                delay = 1.0
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _dispatch(self) -> float:
        # Periodically rescan even if a request ended after saving but before
        # signalling the worker. Never hold the file lock during delivery.
        next_check = time.time() + MAX_DELAY
        snapshot = await self.bookings.read()
        for code, record in snapshot.by_code.items():
            if self.stopping:
                break
            if record.delivery.acknowledged:
                continue
            due = record.next_attempt_at
            if due <= time.time():
                due = await self._attempt(code, record.booking)
                if due is None:
                    continue
            next_check = min(next_check, due)
        return max(0.0, next_check - time.time())

    async def _attempt(self, code: str, booking: Booking) -> float | None:
        message = Confirmation(
            reservationId=booking.reservation_id, confirmationCode=code
        )
        try:
            async with asyncio.timeout(5):
                ack = await self.guests.receive(booking.guest, message)
        except (OSError, ValidationError):
            # TimeoutError is also an OSError.
            logger.warning("Guest channel unavailable. Scheduling retry.")
            ack = None

        def save_result(bookings: Bookings) -> float | None:
            record = bookings.by_code[code]
            record.delivery.attempts += 1
            if ack == Ack(booking.reservation_id):
                record.delivery.acknowledged = True
                return None
            exponent = min(record.delivery.attempts - 1, 30)
            delay = min(self.retry_seconds * 2**exponent, MAX_DELAY)
            record.next_attempt_at = time.time() + delay
            return record.next_attempt_at

        return await self.bookings.update(save_result)
