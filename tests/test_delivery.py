from datetime import UTC, datetime, timedelta

import pytest

from app import delivery
from app.bookings import Booking, Bookings, Record
from app.delivery import DeliveryWorker
from app.guest import DeviceSettings, Inboxes, SimulatedGuests
from app.storage import JsonFile


@pytest.mark.anyio
async def test_backoff_doubles_then_stays_capped_until_ack(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(delivery, "utc_now", lambda: now)
    store = JsonFile(tmp_path / "bookings.json", Bookings)
    guests = SimulatedGuests(JsonFile(tmp_path / "inboxes.json", Inboxes), store)
    guests.settings["sam"] = DeviceSettings(guest="sam", online=False)
    worker = DeliveryWorker(store, guests)
    await store.update(lambda data: data.add(Booking(reservationId="R1", guest="sam")))
    (code,) = (await store.read()).by_code

    async def status():
        record = (await store.read()).find("R1")
        assert record is not None
        return record.delivery

    initial = await status()
    assert initial.last_attempt_at is None
    assert initial.next_attempt_at is None
    assert initial.acknowledged_at is None
    for attempt, seconds in enumerate([1, 2, 4, 8, 16, 30, 30, 30], start=1):
        assert await worker._dispatch() == seconds
        pending = await status()
        assert pending.attempts == attempt
        assert pending.last_attempt_at == now
        assert pending.next_attempt_at == now + timedelta(seconds=seconds)
        assert pending.acknowledged_at is None

        # Prove the worker respects the persisted deadline, even at the cap.
        now = pending.next_attempt_at - timedelta(milliseconds=1)
        assert await worker._dispatch() == pytest.approx(0.001)
        # An older scan may have selected this code before the first claim.
        assert await worker._attempt(code) == pending.next_attempt_at
        assert await status() == pending
        now = pending.next_attempt_at

    guests.settings["sam"].online = True
    await worker._dispatch()
    done = await status()
    assert done.attempts == 9
    assert done.acknowledged_at == now
    assert done.next_attempt_at is None
    now += timedelta(hours=1)
    await worker._dispatch()
    assert await worker._attempt(code) is None
    assert await status() == done


@pytest.mark.parametrize("acknowledged", [False, True])
def test_legacy_deadline_is_preserved_only_for_pending_bookings(acknowledged):
    deadline = datetime(2026, 1, 1, tzinfo=UTC)
    record = Record.model_validate(
        {
            "booking": {"reservationId": "R1", "guest": "sam"},
            "delivery": {"attempts": 2, "acknowledged": acknowledged},
            "next_attempt_at": deadline.timestamp(),
        }
    )
    assert record.delivery.next_attempt_at == (None if acknowledged else deadline)
    assert record.delivery.last_attempt_at is None
    assert record.delivery.acknowledged_at is None
