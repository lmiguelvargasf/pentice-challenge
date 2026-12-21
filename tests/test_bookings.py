import asyncio
import re

import pytest
from httpx import AsyncClient

from app import bookings
from app.guest import Ack, SimulatedGuests

pytestmark = pytest.mark.anyio

GUEST = "ana@example.com"
BOOKING = {"reservationId": "R123", "guest": GUEST}


async def configure(client: AsyncClient, **options):
    response = await client.put("/simulation/device", json={"guest": GUEST, **options})
    assert response.status_code == 204


async def inbox(client: AsyncClient, guest=GUEST):
    response = await client.get("/simulation/inbox", params={"guest": guest})
    assert response.status_code == 200
    return response.json()


async def wait_for_delivery(
    client: AsyncClient, reservation_id="R123", *, acknowledged=True, attempts=1
):
    async with asyncio.timeout(4):
        while True:
            response = await client.get(f"/bookings/{reservation_id}/delivery")
            assert response.status_code == 200
            state = response.json()
            if state["acknowledged"] is acknowledged and state["attempts"] >= attempts:
                return state
            await asyncio.sleep(0.005)


async def test_code_is_delivered_only_to_guest_and_resolves_booking(client):
    response = await client.post("/bookings", json=BOOKING)
    assert response.status_code == 201
    assert response.json() == BOOKING
    assert "location" not in response.headers

    assert await wait_for_delivery(client) == {"attempts": 1, "acknowledged": True}
    (message,) = await inbox(client)
    assert message["reservationId"] == "R123"
    assert await inbox(client, "somebody-else") == []
    code = message["confirmationCode"]
    assert re.fullmatch("[a-z0-9]{5}", code)
    assert (await client.get(f"/{code}")).json() == BOOKING


async def test_collision_retries_without_overwriting_an_existing_booking(
    client, monkeypatch
):
    # "redoc" is also a valid code and must reach the lookup route.
    codes = iter(["redoc", "redoc", "a2b34"])
    monkeypatch.setattr(bookings, "generate_code", lambda: next(codes))
    other = {**BOOKING, "reservationId": "R124"}
    assert (await client.post("/bookings", json=BOOKING)).status_code == 201
    assert (await client.post("/bookings", json=other)).status_code == 201
    assert (await client.get("/redoc")).json() == BOOKING
    assert (await client.get("/a2b34")).json() == other

    monkeypatch.setattr(bookings, "generate_code", lambda: "redoc")
    third = {**BOOKING, "reservationId": "R125"}
    assert (await client.post("/bookings", json=third)).status_code == 503
    assert (await client.get("/bookings/R125/delivery")).status_code == 404
    assert (await client.get("/redoc")).json() == BOOKING


async def test_concurrent_replays_are_idempotent_and_conflicts_are_rejected(client):
    responses = await asyncio.gather(
        *(client.post("/bookings", json=BOOKING) for _ in range(10))
    )
    assert sorted(r.status_code for r in responses) == [200] * 9 + [201]
    assert all(r.json() == BOOKING for r in responses)
    conflict = await client.post("/bookings", json={**BOOKING, "guest": "other"})
    assert conflict.status_code == 409
    await wait_for_delivery(client)
    assert len(await inbox(client)) == 1
    assert await inbox(client, "other") == []


async def test_concurrent_bookings_keep_all_codes_and_updates(client):
    payloads = [{**BOOKING, "reservationId": f"R{i}"} for i in range(12)]
    responses = await asyncio.gather(
        *(client.post("/bookings", json=body) for body in payloads)
    )
    assert all(r.status_code == 201 for r in responses)
    for body in payloads:
        await wait_for_delivery(client, body["reservationId"])
    messages = await inbox(client)
    assert len({m["confirmationCode"] for m in messages}) == len(payloads)
    for message in messages:
        response = await client.get("/" + message["confirmationCode"])
        assert response.json() == {**BOOKING, "reservationId": message["reservationId"]}


async def test_offline_device_retries_without_blocking_another_guest(client):
    await configure(client, online=False)
    await client.post("/bookings", json=BOOKING)
    await client.post("/bookings", json={"reservationId": "R2", "guest": "sam"})
    await wait_for_delivery(client, "R2")
    await wait_for_delivery(client, acknowledged=False, attempts=2)
    assert await inbox(client) == []
    assert len(await inbox(client, "sam")) == 1

    await configure(client, online=True)
    await wait_for_delivery(client, attempts=3)
    assert len(await inbox(client)) == 1


async def test_lost_ack_causes_retries_but_only_one_inbox_entry(client):
    await configure(client, dropAcks=2)
    await client.post("/bookings", json=BOOKING)
    assert (await wait_for_delivery(client))["attempts"] == 3
    assert len(await inbox(client)) == 1


async def test_timeout_and_wrong_ack_do_not_complete_delivery(client, monkeypatch):
    receive = SimulatedGuests.receive
    failures = [TimeoutError(), Ack("wrong-reservation")]

    async def unreliable(self, guest, message):
        if failures:
            result = failures.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return await receive(self, guest, message)

    monkeypatch.setattr(SimulatedGuests, "receive", unreliable)
    await client.post("/bookings", json=BOOKING)
    assert (await wait_for_delivery(client))["attempts"] == 3
    assert len(await inbox(client)) == 1


@pytest.mark.parametrize("device", [{"online": False}, {"dropAcks": 100}])
async def test_restart_recovers_pending_delivery_and_inbox(running_app, device):
    async with running_app() as first:
        await configure(first, **device)
        await first.post("/bookings", json=BOOKING)
        pending = await wait_for_delivery(first, acknowledged=False)
        before = await inbox(first)
        assert len(before) == (1 if "dropAcks" in device else 0)

    # Fresh app and guest simulator. Only the files survive.
    async with running_app() as second:
        state = await wait_for_delivery(second)
        assert state["attempts"] > pending["attempts"]
        (message,) = await inbox(second)
        if before:
            assert before == [message]
        assert (await second.get("/" + message["confirmationCode"])).json() == BOOKING

    async with running_app() as third:
        await third.post("/bookings", json={**BOOKING, "reservationId": "R2"})
        await wait_for_delivery(third, "R2")
        assert (await third.get("/bookings/R123/delivery")).json() == state
        assert len(await inbox(third)) == 2


async def test_invalid_booking_and_unknown_code(client):
    for body in (
        {},
        {**BOOKING, "guest": " "},
        {**BOOKING, "confirmationCode": "abcde"},
    ):
        assert (await client.post("/bookings", json=body)).status_code == 422
    assert (await client.get("/abcde")).status_code == 404
    assert (await client.get("/abc")).status_code == 422
    assert (await client.get("/bookings/R123/delivery")).status_code == 404
