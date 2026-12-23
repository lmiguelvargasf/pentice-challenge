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
    Channel,
    Code,
    CodeUnavailable,
    ContactUpdate,
    DeliveryStatus,
    Guest,
    ReservationConflict,
    ReservationId,
)
from .checklist import Item, ItemReport, Progress
from .delivery import DeliveryWorker, utc_now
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
        guests = SimulatedGuests(inboxes, bookings)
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

    @app.post(
        "/bookings",
        status_code=201,
        responses={200: {"model": Booking}},
        response_model_exclude_none=True,
    )
    async def create_booking(booking: Booking, response: Response) -> Booking:
        """Save a booking and queue its confirmation for the guest."""
        try:
            created = await bookings.update(lambda data: data.add(booking))
        except ReservationConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except CodeUnavailable as exc:
            raise HTTPException(503, "Could not allocate a unique code") from exc

        if created:
            app.state.worker.wake.set()
        else:
            response.status_code = status.HTTP_200_OK
        return booking

    @app.put("/bookings/{reservation_id}/contact", response_model_exclude_none=True)
    async def change_contact(
        reservation_id: ReservationId, contact: ContactUpdate, response: Response
    ) -> Booking:
        """Replace a pending contact and revoke the previous confirmation code."""
        try:
            result = await bookings.update(
                lambda data: data.change_contact(reservation_id, contact)
            )
        except ReservationConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except CodeUnavailable as exc:
            raise HTTPException(503, "Could not allocate a unique code") from exc
        if result is None:
            raise HTTPException(404, "Booking not found")
        record, changed = result
        if changed:
            app.state.worker.wake.set()
        response.headers["Contact-Version"] = str(record.contact_version)
        return record.booking

    @app.get("/bookings/{reservation_id}/delivery")
    async def delivery_status(
        reservation_id: ReservationId, response: Response
    ) -> DeliveryStatus:
        record = (await bookings.read()).find(reservation_id)
        if record is None:
            raise HTTPException(404, "Booking not found")
        response.headers["Contact-Version"] = str(record.contact_version)
        return record.delivery

    @app.put("/simulation/device", status_code=204, tags=["simulation"])
    async def configure_device(settings: DeviceSettings) -> None:
        """Replace a guest's connectivity and remaining ACK loss count."""
        app.state.guests.settings[settings.guest] = settings

    @app.get("/simulation/inbox", tags=["simulation"], response_model_exclude_none=True)
    async def guest_inbox(
        guest: Guest, channel: Channel | None = None
    ) -> list[Confirmation]:
        inbox = await inboxes.read()
        current = await bookings.read()
        return [
            receipt.message
            for receipt in inbox.by_reservation.values()
            if receipt.visible_to(current, guest, channel)
        ]

    async def guest_progress(
        reservation_id: str, guest: str, change: tuple[Item, bool] | None = None
    ) -> Progress:
        # Actual receipt is sufficient even when the return ACK was lost.
        receipt = (await inboxes.read()).by_reservation.get(reservation_id)
        if receipt is None or receipt.message.checklist is None:
            raise HTTPException(404, "Checklist not found")

        def access(data: Bookings) -> Progress | None:
            record = receipt.visible_to(data, guest)
            if record is None or record.booking.pre_arrival is None:
                return None
            if change is not None:
                item, reviewed = change
                if reviewed:
                    record.reported.add(item)
                else:
                    record.reported.discard(item)
            return record.progress(utc_now())

        progress = (
            await bookings.update(access)
            if change is not None
            else access(await bookings.read())
        )
        if progress is None:
            raise HTTPException(404, "Checklist not found")
        return progress

    @app.get("/simulation/checklists/{reservation_id}", tags=["simulation"])
    async def checklist(reservation_id: ReservationId, guest: Guest) -> Progress:
        """Show the simulated guest's self-reports for a received checklist."""
        return await guest_progress(reservation_id, guest)

    @app.put(
        "/simulation/checklists/{reservation_id}/items/{item}", tags=["simulation"]
    )
    async def review_item(
        reservation_id: ReservationId, item: Item, guest: Guest, report: ItemReport
    ) -> Progress:
        """Mark a reminder reviewed or reopen it. No documents or payments."""
        return await guest_progress(reservation_id, guest, (item, report.reviewed))

    @app.get("/simulation/host/follow-ups", tags=["simulation"])
    async def follow_ups() -> list[Progress]:
        """List incomplete checklists, including those still awaiting delivery."""
        now = utc_now()
        pending = []
        for record in (await bookings.read()).by_code.values():
            progress = record.progress(now)
            if progress and progress.outstanding:
                pending.append(progress)
        return sorted(pending, key=lambda row: (row.due_at, row.reservation_id))

    @app.get("/{code}", response_model_exclude_none=True)
    async def lookup(code: Code) -> Booking:
        record = (await bookings.read()).by_code.get(code)
        if record is None:
            raise HTTPException(404, "Booking not found")
        return record.booking

    return app


app = create_app(Path(os.getenv("BOOKING_DATA_DIR", "data")))
