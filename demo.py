"""Run the booking protocol locally with real file writes and no network."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from httpx import ASGITransport, AsyncClient

from app.main import create_app

EMAIL = {"channel": "email", "guest": "demo@example.com"}
SMS = {"channel": "sms", "guest": "+14155550123"}


def demo_booking() -> dict:
    now = datetime.now(UTC)

    def timestamp(offset: timedelta) -> str:
        return (now + offset).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "reservationId": "DEMO-1",
        **EMAIL,
        "preArrival": {
            "checkInAt": timestamp(timedelta(days=1)),
            "checkOutAt": timestamp(timedelta(days=3)),
            "dueAt": timestamp(timedelta(minutes=-1)),
            "hostContact": "demo-desk",
        },
    }


async def review(client: AsyncClient, item: str) -> dict:
    response = await client.put(
        f"/simulation/checklists/DEMO-1/items/{item}",
        params={"guest": SMS["guest"]},
        json={"reviewed": True},
    )
    return response.raise_for_status().json()


@asynccontextmanager
async def server(directory: Path) -> AsyncIterator[AsyncClient]:
    app = create_app(directory)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://demo") as client,
    ):
        yield client


async def inbox(client: AsyncClient, contact: dict) -> list:
    response = await client.get("/simulation/inbox", params=contact)
    return response.raise_for_status().json()


async def observe(
    client: AsyncClient, contact: dict, *, attempts: int, messages: int, ack: bool
):
    """Poll for the visible result of a delivery instead of sleeping through a retry."""
    async with asyncio.timeout(12):
        while True:
            status = await client.get("/bookings/DEMO-1/delivery")
            state = status.raise_for_status().json()
            entries = await inbox(client, contact)
            if len(entries) > 1:
                raise AssertionError("Duplicate confirmation in the guest inbox")
            if (
                state["attempts"] >= attempts
                and state["acknowledged"] is ack
                and len(entries) == messages
            ):
                return state, entries
            await asyncio.sleep(0.025)


async def run(directory: Path) -> None:
    booking = demo_booking()
    async with server(directory) as client:
        offline = await client.put(
            "/simulation/device", json={**EMAIL, "online": False}
        )
        offline.raise_for_status()
        created = await client.post("/bookings", json=booking)
        assert created.status_code == 201 and created.json() == booking
        print("1. Booking created. The POST response contains no confirmation code.")

        pending, _ = await observe(client, EMAIL, attempts=1, messages=0, ack=False)
        assert pending["lastAttemptAt"] and pending["nextAttemptAt"]
        print(
            f"2. Email offline. Inbox empty. Retry scheduled for {pending['nextAttemptAt']}."
        )

        device = await client.put("/simulation/device", json={**SMS, "dropAcks": 1})
        device.raise_for_status()
        changed = await client.put("/bookings/DEMO-1/contact", json=SMS)
        booking.update(SMS)
        assert changed.raise_for_status().json() == booking
        lost, received = await observe(
            client, SMS, attempts=pending["attempts"] + 1, messages=1, ack=False
        )
        assert await inbox(client, EMAIL) == []
        assert lost["acknowledgedAt"] is None
        assert received[0]["checklist"]["details"] == booking["preArrival"]
        progress = await review(client, "idReminder")
        assert progress["selfReported"] == ["idReminder"]
        assert not progress["deliveryAcknowledged"]
        print("3. Switched to SMS. Only the phone received the code. Its ACK was lost.")
        print("   Guest marked the ID reminder reviewed. Restarting the app.")

    # A new app and worker share only the two saved snapshots with the first app.
    async with server(directory) as client:
        done, recovered = await observe(
            client, SMS, attempts=lost["attempts"] + 1, messages=1, ack=True
        )
        assert await inbox(client, EMAIL) == []
        assert done["acknowledgedAt"] and done["nextAttemptAt"] is None
        assert recovered == received
        print(
            f"4. Attempt {done['attempts']} acknowledged. The inbox still has one message."
        )

        lookup = await client.get("/" + recovered[0]["confirmationCode"])
        assert lookup.raise_for_status().json() == booking
        replay = await client.post("/bookings", json=booking)
        assert replay.status_code == 200 and replay.json() == booking
        assert await observe(
            client, SMS, attempts=done["attempts"], messages=1, ack=True
        ) == (done, received)
        print("5. Code lookup and booking replay passed. No extra delivery.")

        follow_ups = "/simulation/host/follow-ups"
        (pending,) = (await client.get(follow_ups)).raise_for_status().json()
        assert pending == {**progress, "deliveryAcknowledged": True}
        assert pending["overdue"] and len(pending["outstanding"]) == 3
        print("6. Host still sees three overdue reminders after the ACK.")
        for item in pending["outstanding"]:
            await review(client, item)
        assert (await client.get(follow_ups)).raise_for_status().json() == []
        print(
            "7. Guest reported all items reviewed. No ID check or payment took place."
        )


if __name__ == "__main__":
    with TemporaryDirectory(prefix="pentice-demo-") as directory:
        asyncio.run(run(Path(directory)))
