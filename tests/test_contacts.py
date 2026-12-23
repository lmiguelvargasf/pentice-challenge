import asyncio

import pytest

from app.guest import SimulatedGuests

pytestmark = pytest.mark.anyio

EMAIL = {"guest": "ana@example.com", "channel": "email"}
SMS = {"guest": "+14155550123", "channel": "sms"}
CONTACT = "/bookings/R1/contact"
DELIVERY = "/bookings/R1/delivery"
CHECKLIST = "/simulation/checklists/R1"


async def configure(client, contact, **settings):
    response = await client.put(
        "/simulation/device", json={"guest": contact["guest"], **settings}
    )
    assert response.status_code == 204


async def inbox(client, contact):
    response = await client.get("/simulation/inbox", params=contact)
    return response.raise_for_status().json()


async def wait_for_message(client, contact, *, acknowledged=True):
    async with asyncio.timeout(4):
        while True:
            messages = await inbox(client, contact)
            state = (await client.get(DELIVERY)).raise_for_status().json()
            if messages and state["acknowledged"] is acknowledged:
                (message,) = messages
                return message
            await asyncio.sleep(0.005)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (EMAIL, SMS),
        (SMS, EMAIL),
        (EMAIL, {**EMAIL, "guest": "new@example.com"}),
    ],
)
async def test_change_offline_contact_then_retry_only_at_new_destination(
    client, old, new
):
    await configure(client, old, online=False)
    await configure(client, new, dropAcks=1)
    original = {"reservationId": "R1", **old}
    updated = {"reservationId": "R1", **new}
    created = await client.post("/bookings", json=original)
    assert created.status_code == 201 and created.json() == original
    changed = await client.put(CONTACT, json=new)
    assert changed.status_code == 200 and changed.json() == updated

    await configure(client, old, online=True)
    assert (await client.post("/bookings", json=original)).status_code == 409
    message = await wait_for_message(client, new)
    assert await inbox(client, old) == []
    other_channel = "sms" if new["channel"] == "email" else "email"
    assert await inbox(client, {**new, "channel": other_channel}) == []
    assert (await client.get("/" + message["confirmationCode"])).json() == updated

    done = (await client.get(DELIVERY)).json()
    assert done["attempts"] >= 2
    assert (await client.put(CONTACT, json=new)).status_code == 200
    assert (await client.put(CONTACT, json=old)).status_code == 409
    assert (await client.get(DELIVERY)).json() == done
    assert await inbox(client, new) == [message]


async def test_lost_ack_then_contact_change_preserves_one_receipt_on_restart(
    running_app,
):
    stay = {
        "checkInAt": "2032-06-18T16:00:00Z",
        "checkOutAt": "2032-06-21T10:00:00Z",
        "dueAt": "2032-06-18T10:00:00Z",
        "hostContact": "demo-desk",
    }
    async with running_app() as client:
        await configure(client, EMAIL, dropAcks=100)
        await configure(client, SMS, online=False)
        booking = {"reservationId": "R1", **EMAIL, "preArrival": stay}
        assert (await client.post("/bookings", json=booking)).status_code == 201
        message = await wait_for_message(client, EMAIL, acknowledged=False)
        item = f"{CHECKLIST}/items/idReminder"
        review = await client.put(item, params=EMAIL, json={"reviewed": True})
        assert review.status_code == 200

        assert (await client.put(CONTACT, json=SMS)).status_code == 200
        assert await inbox(client, EMAIL) == []
        assert await inbox(client, SMS) == []
        assert (await client.get(CHECKLIST, params=EMAIL)).status_code == 404
        assert (await client.get(CHECKLIST, params=SMS)).status_code == 404
        assert not (await client.get(DELIVERY)).json()["acknowledged"]

    async with running_app() as restarted:
        assert await wait_for_message(restarted, SMS) == message
        assert await inbox(restarted, EMAIL) == []
        progress = await restarted.get(CHECKLIST, params=SMS)
        assert progress.json() == {**review.json(), "deliveryAcknowledged": True}


async def test_invalid_contact_cannot_create_or_redirect_a_booking(client):
    assert (await client.put(CONTACT, json=SMS)).status_code == 404
    await configure(client, EMAIL, online=False)
    original = {"reservationId": "R1", **EMAIL}
    assert (await client.post("/bookings", json=original)).status_code == 201
    for invalid in (
        {**EMAIL, "guest": SMS["guest"]},
        {**SMS, "guest": EMAIL["guest"]},
        {**SMS, "guest": "123"},
        {**EMAIL, "channel": "fax"},
    ):
        booking = {"reservationId": "R2", **invalid}
        assert (await client.post("/bookings", json=booking)).status_code == 422
        assert (await client.put(CONTACT, json=invalid)).status_code == 422
    assert (await client.post("/bookings", json=original)).status_code == 200


@pytest.mark.parametrize("pause", ["before_receipt", "before_ack"])
async def test_in_flight_attempt_cannot_deliver_or_ack_an_obsolete_contact(
    client, monkeypatch, pause
):
    receive = SimulatedGuests.receive
    paused = asyncio.Event()
    resume = asyncio.Event()
    attempts = []
    received = []

    async def pause_once(stage):
        if len(attempts) == 1 and pause == stage:
            paused.set()
            await resume.wait()

    async def delayed(self, recipient, message):
        attempts.append(recipient)
        await pause_once("before_receipt")
        ack = await receive(self, recipient, message)
        received.append(ack.contact_version)
        await pause_once("before_ack")
        return ack

    monkeypatch.setattr(SimulatedGuests, "receive", delayed)
    booking = {"reservationId": "R1", **EMAIL}
    assert (await client.post("/bookings", json=booking)).status_code == 201
    try:
        await asyncio.wait_for(paused.wait(), 2)
        assert (await client.put(CONTACT, json=SMS)).status_code == 200
        target = SMS
        if pause == "before_ack":
            # Same address again, but the old ACK still belongs to version zero.
            assert (await client.put(CONTACT, json=EMAIL)).status_code == 200
            target = EMAIL
        assert await inbox(client, EMAIL) == []
        assert await inbox(client, SMS) == []
    finally:
        resume.set()

    await wait_for_message(client, target)
    first, last = attempts
    assert last.guest == target["guest"]
    assert last.version > first.version
    assert received == (
        [last.version] if pause == "before_receipt" else [first.version, last.version]
    )
    assert await inbox(client, EMAIL if target == SMS else SMS) == []
