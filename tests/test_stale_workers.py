import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from app import delivery
from app.bookings import Booking, Bookings, ContactUpdate
from app.delivery import DeliveryWorker
from app.guest import Inboxes, SimulatedGuests
from app.storage import JsonFile

pytestmark = pytest.mark.anyio


async def test_late_ack_cannot_complete_the_same_delivery_twice(
    tmp_path, monkeypatch, caplog
):
    now = datetime(2030, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(delivery, "utc_now", lambda: now)
    store = JsonFile(tmp_path / "bookings.json", Bookings)
    inboxes = JsonFile(tmp_path / "inboxes.json", Inboxes)
    await store.update(lambda data: data.add(Booking(reservationId="R1", guest="sam")))
    guests = SimulatedGuests(inboxes, store)
    first = DeliveryWorker(store, guests)
    second = DeliveryWorker(store, SimulatedGuests(inboxes, store))

    receive = guests.receive
    saved, resume = asyncio.Event(), asyncio.Event()

    async def delayed_ack(recipient, message):
        ack = await receive(recipient, message)
        saved.set()
        await resume.wait()
        return ack

    monkeypatch.setattr(guests, "receive", delayed_ack)
    pending = asyncio.create_task(first._dispatch())
    try:
        await asyncio.wait_for(saved.wait(), 2)
        now += timedelta(seconds=1)
        await second._dispatch()
        completed = (await store.read()).find("R1").delivery
        assert completed.acknowledged_at == now
        now += timedelta(seconds=1)
    finally:
        resume.set()
        await pending

    assert (await store.read()).find("R1").delivery == completed
    assert len((await inboxes.read()).by_reservation) == 1
    assert caplog.text.count("delivery_acknowledged") == 1


async def test_cancelled_inbox_write_cannot_overwrite_a_redirect_after_restart(
    tmp_path, monkeypatch
):
    store = JsonFile(tmp_path / "bookings.json", Bookings)
    inboxes = JsonFile(tmp_path / "inboxes.json", Inboxes)
    worker = DeliveryWorker(store, SimulatedGuests(inboxes, store))
    first = Booking(reservationId="R1", guest="before@example.com")
    await store.update(lambda data: data.add(first))
    (old_code,) = (await store.read()).by_code
    replace = inboxes._replace
    writing, resume = Event(), Event()

    def pause_before_commit(data):
        writing.set()
        assert resume.wait(3)
        replace(data)

    monkeypatch.setattr(inboxes, "_replace", pause_before_commit)
    pending = asyncio.create_task(worker._attempt(old_code))
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        reopened = JsonFile(store.path, Bookings)
        receipts = JsonFile(inboxes.path, Inboxes)
        # The thread still owns both files after its awaiting task was cancelled.
        assert reopened._writer.locked() and receipts._writer.locked()
    finally:
        resume.set()

    sms = ContactUpdate(channel="sms", guest="+14155550123")
    await reopened.update(lambda data: data.change_contact("R1", sms))
    restarted = DeliveryWorker(reopened, SimulatedGuests(receipts, reopened))
    # A worker holding a pre-edit queue scan must ignore a removed code.
    assert await worker._attempt(old_code) is None
    await restarted._dispatch()
    current = await reopened.read()
    assert old_code in current.retired_codes
    assert current.find("R1").delivery.acknowledged
    (receipt,) = (await receipts.read()).by_reservation.values()
    assert receipt.visible_to(current, first.guest) is None
    assert receipt.visible_to(current, sms.guest, "sms") is not None
