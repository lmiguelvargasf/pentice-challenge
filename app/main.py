import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from .bookings import (
    Booking,
    Bookings,
    Code,
    CodeUnavailable,
    DeliveryStatus,
    Guest,
    ReservationConflict,
    ReservationId,
)
from .delivery import DeliveryWorker
from .guest import Confirmation, DeviceSettings, Inboxes, SimulatedGuests
from .storage import JsonFile


def create_app(data_dir: Path, *, retry_seconds: float = 1.0) -> FastAPI:
    bookings = JsonFile(data_dir / "bookings.json", Bookings)
    inboxes = JsonFile(data_dir / "inboxes.json", Inboxes)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Fail startup on corrupt snapshots instead of resetting user data.
        await bookings.read()
        await inboxes.read()
        guests = SimulatedGuests(inboxes)
        worker = DeliveryWorker(bookings, guests, retry_seconds)
        app.state.guests = guests
        app.state.worker = worker
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(worker.run())
            try:
                yield
            finally:
                worker.stop()

    # /redoc would shadow a valid confirmation code.
    app = FastAPI(title="Booking confirmations", lifespan=lifespan, redoc_url=None)

    @app.exception_handler(OSError)
    async def storage_error(request: Request, exc: OSError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "Storage unavailable"})

    @app.post("/bookings", status_code=201, responses={200: {"model": Booking}})
    async def create_booking(booking: Booking, response: Response) -> Booking:
        """Save a booking and queue its confirmation for the guest."""
        try:
            created = await bookings.update(lambda data: data.add(booking))
        except ReservationConflict as exc:
            raise HTTPException(409, "Reservation belongs to another guest") from exc
        except CodeUnavailable as exc:
            raise HTTPException(503, "Could not allocate a unique code") from exc

        if created:
            app.state.worker.wake.set()
        else:
            response.status_code = status.HTTP_200_OK
        return booking

    @app.get("/bookings/{reservation_id}/delivery")
    async def delivery_status(reservation_id: ReservationId) -> DeliveryStatus:
        record = (await bookings.read()).find(reservation_id)
        if record is None:
            raise HTTPException(404, "Booking not found")
        return record.delivery

    @app.put("/simulation/device", status_code=204, tags=["simulation"])
    async def configure_device(settings: DeviceSettings) -> None:
        """Replace a guest's connectivity and remaining ACK loss count."""
        app.state.guests.settings[settings.guest] = settings

    @app.get("/simulation/inbox", tags=["simulation"])
    async def guest_inbox(guest: Guest) -> list[Confirmation]:
        return list((await inboxes.read()).messages.get(guest, {}).values())

    @app.get("/{code}")
    async def lookup(code: Code) -> Booking:
        record = (await bookings.read()).by_code.get(code)
        if record is None:
            raise HTTPException(404, "Booking not found")
        return record.booking

    return app


app = create_app(Path(os.getenv("BOOKING_DATA_DIR", "data")))
