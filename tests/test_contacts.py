import asyncio

import pytest

from app import bookings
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
        (SMS, {**SMS, "guest": "+14155550124"}),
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
        old_path = "/" + message["confirmationCode"]
        assert (await client.get(old_path)).json() == booking
        item = f"{CHECKLIST}/items/idReminder"
        review = await client.put(item, params=EMAIL, json={"reviewed": True})
        assert review.status_code == 200

        assert (await client.put(CONTACT, json=SMS)).status_code == 200
        # Revoke even a copied code as soon as the edit commits, while SMS is offline.
        assert (await client.get(old_path)).status_code == 404
        assert await inbox(client, EMAIL) == []
        assert await inbox(client, SMS) == []
        assert (await client.get(CHECKLIST, params=EMAIL)).status_code == 404
        assert (await client.get(CHECKLIST, params=SMS)).status_code == 404
        assert not (await client.get(DELIVERY)).json()["acknowledged"]

    async with running_app() as restarted:
        replacement = await wait_for_message(restarted, SMS)
        new_code = replacement["confirmationCode"]
        assert new_code != message["confirmationCode"]
        assert replacement == {**message, "confirmationCode": new_code}
        assert (await restarted.get(old_path)).status_code == 404
        assert (await restarted.get("/" + new_code)).json() == {**booking, **SMS}
        assert await inbox(restarted, EMAIL) == []
        progress = await restarted.get(CHECKLIST, params=SMS)
        assert progress.json() == {**review.json(), "deliveryAcknowledged": True}


async def test_competing_edits_and_late_retry_cannot_undo_the_latest_contact(client):
    other = {**EMAIL, "guest": "other@example.com"}
    for contact in (EMAIL, SMS, other):
        await configure(client, contact, online=False)
    await client.post("/bookings", json={"reservationId": "R1", **EMAIL})
    assert (await client.get(DELIVERY)).headers["Contact-Version"] == "0"

    # Two edits made from the same version. Exactly one can change the address.
    edits = [{**contact, "expectedVersion": 0} for contact in (SMS, other)]
    results = await asyncio.gather(*(client.put(CONTACT, json=edit) for edit in edits))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(i for i, r in enumerate(results) if r.status_code == 200)
    first, last = (SMS, other) if winner == 0 else (other, SMS)
    replay = await client.put(CONTACT, json=edits[winner])
    assert replay.status_code == 200 and replay.headers["Contact-Version"] == "1"

    changed = await client.put(CONTACT, json={**last, "expectedVersion": 1})
    assert changed.status_code == 200 and changed.headers["Contact-Version"] == "2"
    assert (await client.put(CONTACT, json=edits[winner])).status_code == 409
    assert (await client.get(DELIVERY)).headers["Contact-Version"] == "2"

    await configure(client, last, dropAcks=1)
    message = await wait_for_message(client, last)
    assert await inbox(client, EMAIL) == []
    assert await inbox(client, first) == []
    assert (await client.get("/" + message["confirmationCode"])).json() == {
        "reservationId": "R1",
        **last,
    }


async def test_timeout_after_sms_receipt_retries_the_same_confirmation(
    client, monkeypatch
):
    receive = SimulatedGuests.receive
    sms_attempts = []

    async def timeout_after_save(self, recipient, message):
        ack = await receive(self, recipient, message)
        if recipient.channel == "sms":
            sms_attempts.append(message.confirmation_code)
            if len(sms_attempts) == 1:
                raise TimeoutError("SMS inbox saved the message but the ACK timed out")
        return ack

    monkeypatch.setattr(SimulatedGuests, "receive", timeout_after_save)
    await configure(client, EMAIL, dropAcks=100)
    await client.post("/bookings", json={"reservationId": "R1", **EMAIL})
    original = await wait_for_message(client, EMAIL, acknowledged=False)
    assert (await client.put(CONTACT, json=SMS)).status_code == 200
    replacement = await wait_for_message(client, SMS)
    assert replacement["confirmationCode"] != original["confirmationCode"]
    assert sms_attempts == [replacement["confirmationCode"]] * 2
    assert await inbox(client, EMAIL) == []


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
            back = await client.put(CONTACT, json={**EMAIL, "expectedVersion": 1})
            assert back.status_code == 200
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


async def test_duplicate_events_and_retired_code_collisions_across_restart(
    running_app, monkeypatch
):
    third = {**EMAIL, "guest": "new@example.com"}
    original = {"reservationId": "R1", **EMAIL}
    async with running_app() as client:
        for contact in (EMAIL, SMS, third):
            await configure(client, contact, online=False)
        monkeypatch.setattr(bookings, "generate_code", lambda: "code1")
        created = await asyncio.gather(
            *(client.post("/bookings", json=original) for _ in range(8))
        )
        assert sorted(r.status_code for r in created) == [200] * 7 + [201]

        # Exhausting allocation must leave the old destination and version intact.
        assert (await client.put(CONTACT, json=SMS)).status_code == 503
        assert (await client.get("/code1")).json() == original
        assert (await client.get(DELIVERY)).headers["Contact-Version"] == "0"

        codes = iter(["code2", "code1", "code2", "code3"])
        monkeypatch.setattr(bookings, "generate_code", lambda: next(codes))
        edits = await asyncio.gather(*(client.put(CONTACT, json=SMS) for _ in range(8)))
        assert all(
            r.status_code == 200 and r.headers["Contact-Version"] == "1" for r in edits
        )
        assert (
            await client.put(CONTACT, json={**third, "expectedVersion": 1})
        ).status_code == 200
        # A delayed copy of the first edit cannot redirect the pending message.
        assert (await client.put(CONTACT, json=SMS)).status_code == 409
        assert (await client.post("/bookings", json=original)).status_code == 409
        assert (await client.get(DELIVERY)).headers["Contact-Version"] == "2"

    async with running_app() as restarted:
        assert await wait_for_message(restarted, third) == {
            "reservationId": "R1",
            "confirmationCode": "code3",
        }
        assert await inbox(restarted, EMAIL) == []
        assert await inbox(restarted, SMS) == []
        # Even an unrelated reservation cannot reissue either copied code.
        codes = iter(["code1", "code2", "code4"])
        other = {"reservationId": "R2", **EMAIL}
        assert (await restarted.post("/bookings", json=other)).status_code == 201
        assert (await restarted.get("/code4")).json() == other
        for old_code in ("code1", "code2"):
            assert (await restarted.get("/" + old_code)).status_code == 404
