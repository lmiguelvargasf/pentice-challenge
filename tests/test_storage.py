import json
import os

import pytest
from pydantic import ValidationError

from app.bookings import Booking, Bookings
from app.storage import JsonFile

pytestmark = pytest.mark.anyio


async def test_failed_replace_preserves_last_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "bookings.json"
    store = JsonFile(path, Bookings)
    await store.update(lambda data: data.add(Booking(reservationId="first", guest="a")))
    original = path.read_bytes()

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        await store.update(
            lambda data: data.add(Booking(reservationId="second", guest="b"))
        )
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))


async def test_no_delivery_when_booking_cannot_be_saved(client, monkeypatch):
    def fail_write(self, data):
        raise OSError("disk full")

    monkeypatch.setattr(JsonFile, "_replace", fail_write)
    response = await client.post(
        "/bookings", json={"reservationId": "R1", "guest": "a"}
    )
    assert response.status_code == 503
    assert (await client.get("/bookings/R1/delivery")).status_code == 404
    assert (await client.get("/simulation/inbox", params={"guest": "a"})).json() == []


@pytest.mark.parametrize("name", ["bookings.json", "inboxes.json"])
async def test_corruption_blocks_startup_instead_of_erasing_data(
    tmp_path, running_app, name
):
    path = tmp_path / name
    path.write_bytes(b'{"truncated":')
    with pytest.raises(ValidationError):
        async with running_app():
            pytest.fail("Corrupt state must not be served")
    assert path.read_bytes() == b'{"truncated":'


async def test_same_receipt_under_two_reservation_keys_blocks_startup(
    tmp_path, running_app
):
    receipt = {
        "recipient": {"guest": "ana@example.com", "channel": "email"},
        "message": {"reservationId": "R1", "confirmationCode": "abc12"},
    }
    path = tmp_path / "inboxes.json"
    original = json.dumps({"by_reservation": {"R1": receipt, "R2": receipt}})
    path.write_text(original)
    with pytest.raises(ValidationError, match="reservation"):
        async with running_app():
            pytest.fail("A mismatched key could expose a duplicate confirmation")
    assert path.read_text() == original


@pytest.mark.parametrize("conflict", ["retired", "duplicate"])
async def test_conflicting_booking_codes_block_startup(tmp_path, running_app, conflict):
    record = {"booking": {"reservationId": "R1", "guest": "ana@example.com"}}
    snapshot = {"by_code": {"abc12": record}}
    if conflict == "retired":
        snapshot["retired_codes"] = ["abc12"]
    else:
        snapshot["by_code"]["xyz34"] = record
    path = tmp_path / "bookings.json"
    original = json.dumps(snapshot)
    path.write_text(original)
    with pytest.raises(ValidationError, match="code"):
        async with running_app():
            pytest.fail("Conflicting codes must not be served")
    assert path.read_text() == original
