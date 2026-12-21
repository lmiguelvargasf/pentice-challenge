import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from app import main

pytestmark = pytest.mark.anyio

GUEST = {"guest": "traveler@example.com"}
STAY = {
    "checkInAt": "2032-06-18T16:00:00-04:00",
    "checkOutAt": "2032-06-21T10:00:00-04:00",
    "dueAt": "2032-06-18T10:00:00-04:00",
    "hostContact": "demo-desk",
}
BOOKING = {"reservationId": "R1", **GUEST, "preArrival": STAY}
ITEMS = ["checkIn", "idReminder", "depositReminder", "hostContact"]
CHECKLIST = "/simulation/checklists/R1"
FOLLOW_UPS = "/simulation/host/follow-ups"
DELIVERY = "/bookings/R1/delivery"


async def inbox(client):
    response = await client.get("/simulation/inbox", params=GUEST)
    return response.raise_for_status().json()


async def wait_for_receipt(client, *, ack=True):
    async with asyncio.timeout(4):
        while True:
            messages = await inbox(client)
            state = (await client.get(DELIVERY)).raise_for_status().json()
            if messages and state["acknowledged"] is ack:
                (message,) = messages
                return message
            await asyncio.sleep(0.005)


async def review(client, item, reviewed=True):
    response = await client.put(
        f"{CHECKLIST}/items/{item}", params=GUEST, json={"reviewed": reviewed}
    )
    return response.raise_for_status().json()


async def test_legacy_files_and_responses_stay_confirmation_only(tmp_path, running_app):
    # Pre-checklist snapshots with a received confirmation and a lost ACK.
    old = {"reservationId": "R1", **GUEST}
    message = {"reservationId": "R1", "confirmationCode": "ab123"}
    (tmp_path / "bookings.json").write_text(
        json.dumps(
            {"by_code": {"ab123": {"booking": old, "delivery": {"attempts": 1}}}}
        )
    )
    (tmp_path / "inboxes.json").write_text(
        json.dumps({"messages": {GUEST["guest"]: {"R1": message}}})
    )
    async with running_app() as client:
        assert await wait_for_receipt(client) == message
        assert (await client.get("/ab123")).json() == old
        replay = await client.post("/bookings", json=old)
        assert replay.status_code == 200 and replay.json() == old
        assert (await client.post("/bookings", json=BOOKING)).status_code == 409
        assert (await client.get(CHECKLIST, params=GUEST)).status_code == 404
        assert (await client.get(FOLLOW_UPS)).json() == []


async def test_ack_is_independent_of_idempotent_guest_reports(client):
    created = await client.post("/bookings", json=BOOKING)
    assert created.status_code == 201 and created.json() == BOOKING
    message = await wait_for_receipt(client)
    assert message["checklist"]["details"] == STAY
    assert list(message["checklist"]["reminders"]) == ITEMS
    assert (await client.get("/" + message["confirmationCode"])).json() == BOOKING
    delivered = (await client.get(DELIVERY)).json()
    progress = (await client.get(CHECKLIST, params=GUEST)).json()
    assert progress["deliveryAcknowledged"] is True
    assert progress["selfReported"] == []
    assert progress["outstanding"] == ITEMS

    first = await review(client, "idReminder")
    assert first["selfReported"] == ["idReminder"]
    assert await review(client, "idReminder") == first
    assert (await client.post("/bookings", json=BOOKING)).status_code == 200
    changed = {**BOOKING, "preArrival": {**STAY, "hostContact": "other-desk"}}
    assert (await client.post("/bookings", json=changed)).status_code == 409
    assert (await client.get(FOLLOW_UPS)).json() == [first]

    await asyncio.gather(*(review(client, item) for item in first["outstanding"]))
    assert (await client.get(FOLLOW_UPS)).json() == []
    reopened = await review(client, "depositReminder", False)
    assert reopened["outstanding"] == ["depositReminder"]
    assert (await client.get(DELIVERY)).json() == delivered
    assert await inbox(client) == [message]


@pytest.mark.parametrize("reported", [["hostContact"], ITEMS])
async def test_reports_survive_lost_ack_retry_and_restart(running_app, reported):
    async with running_app() as client:
        await client.put("/simulation/device", json={**GUEST, "dropAcks": 100})
        await client.post("/bookings", json=BOOKING)
        message = await wait_for_receipt(client, ack=False)
        for item in reported:
            report = await review(client, item)
        assert report["deliveryAcknowledged"] is False
        assert report["selfReported"] == reported
        assert not (await client.get(DELIVERY)).json()["acknowledged"]

    async with running_app() as restarted:
        assert await wait_for_receipt(restarted) == message
        saved = (await restarted.get(CHECKLIST, params=GUEST)).json()
        assert saved == {**report, "deliveryAcknowledged": True}
        expected = [saved] if saved["outstanding"] else []
        assert (await restarted.get(FOLLOW_UPS)).json() == expected


async def test_host_orders_stays_by_instant_and_keeps_reports_separate(client):
    # 13:00 UTC precedes 10:00 at UTC-04:00 despite the local clock times.
    earlier = {**STAY, "dueAt": "2032-06-18T13:00:00Z", "hostContact": "second-desk"}
    await client.post("/bookings", json=BOOKING)
    await client.post(
        "/bookings", json={"reservationId": "R2", "guest": "sam", "preArrival": earlier}
    )
    await wait_for_receipt(client)
    await review(client, "checkIn")
    rows = (await client.get(FOLLOW_UPS)).json()
    assert [row["reservationId"] for row in rows] == ["R2", "R1"]
    assert rows[0]["outstanding"] == ITEMS
    assert rows[1]["outstanding"] == ITEMS[1:]


async def test_deadline_is_inclusive_even_when_offline(client, monkeypatch):
    deadline = datetime(2032, 6, 18, 14, tzinfo=UTC)
    now = deadline - timedelta(microseconds=1)
    monkeypatch.setattr(main, "utc_now", lambda: now)
    await client.put("/simulation/device", json={**GUEST, "online": False})
    await client.post("/bookings", json=BOOKING)
    assert (await client.get(CHECKLIST, params=GUEST)).status_code == 404
    unseen = await client.put(
        f"{CHECKLIST}/items/checkIn", params=GUEST, json={"reviewed": True}
    )
    assert unseen.status_code == 404
    (pending,) = (await client.get(FOLLOW_UPS)).json()
    assert pending == {
        "reservationId": "R1",
        "dueAt": STAY["dueAt"],
        "deliveryAcknowledged": False,
        "selfReported": [],
        "outstanding": ITEMS,
        "overdue": False,
    }
    now = deadline
    assert (await client.get(FOLLOW_UPS)).json() == [{**pending, "overdue": True}]
    now += timedelta(seconds=1)
    await client.put("/simulation/device", json=GUEST)
    await wait_for_receipt(client)
    for item in ITEMS:
        progress = await review(client, item)
        assert progress["overdue"] is bool(progress["outstanding"])
    assert (await client.get(FOLLOW_UPS)).json() == []


async def test_only_received_items_accept_boolean_self_reports(client):
    await client.post("/bookings", json=BOOKING)
    await wait_for_receipt(client)
    other = {"guest": "other@example.com"}
    assert (await client.get(CHECKLIST, params=other)).status_code == 404
    path = f"{CHECKLIST}/items/idReminder"
    denied = await client.put(path, params=other, json={"reviewed": True})
    assert denied.status_code == 404
    for body in ({"reviewed": "yes"}, {"reviewed": True, "proof": "synthetic"}):
        assert (await client.put(path, params=GUEST, json=body)).status_code == 422
    unknown = await client.put(
        f"{CHECKLIST}/items/unknown", params=GUEST, json={"reviewed": True}
    )
    assert unknown.status_code == 422
    assert (await client.get(CHECKLIST, params=GUEST)).json()["selfReported"] == []


@pytest.mark.parametrize(
    "invalid",
    [
        {"dueAt": "2032-06-18T10:00:00"},
        {"dueAt": STAY["checkOutAt"]},
        {"checkOutAt": STAY["checkInAt"]},
        {"hostContact": "https://example.com"},
        {"payment": "synthetic"},
    ],
)
async def test_invalid_stay_cannot_queue_delivery(client, invalid):
    response = await client.post(
        "/bookings", json={**BOOKING, "preArrival": {**STAY, **invalid}}
    )
    assert response.status_code == 422
    assert (await client.get(DELIVERY)).status_code == 404
