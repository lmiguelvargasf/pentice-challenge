"""Run the booking protocol locally with real file writes and no network."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from httpx import ASGITransport, AsyncClient

from app.main import create_app

GUEST = "demo@example.com"
BOOKING = {"reservationId": "DEMO-1", "guest": GUEST}


@asynccontextmanager
async def server(directory: Path) -> AsyncIterator[AsyncClient]:
    app = create_app(directory)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://demo") as client,
    ):
        yield client


async def observe(client: AsyncClient, *, attempts: int, messages: int, ack: bool):
    """Poll for the visible result of a delivery instead of sleeping through a retry."""
    async with asyncio.timeout(12):
        while True:
            status = await client.get("/bookings/DEMO-1/delivery")
            state = status.raise_for_status().json()
            response = await client.get("/simulation/inbox", params={"guest": GUEST})
            inbox = response.raise_for_status().json()
            if len(inbox) > 1:
                raise AssertionError("Duplicate confirmation in the guest inbox")
            if (
                state["attempts"] >= attempts
                and state["acknowledged"] is ack
                and len(inbox) == messages
            ):
                return state, inbox
            await asyncio.sleep(0.025)


async def run(directory: Path) -> None:
    async with server(directory) as client:
        offline = await client.put(
            "/simulation/device", json={"guest": GUEST, "online": False}
        )
        offline.raise_for_status()
        created = await client.post("/bookings", json=BOOKING)
        assert created.status_code == 201 and created.json() == BOOKING
        print("1. Booking created. The POST response contains no confirmation code.")

        pending, _ = await observe(client, attempts=1, messages=0, ack=False)
        assert pending["lastAttemptAt"] and pending["nextAttemptAt"]
        print(
            f"2. Guest offline. Inbox empty. Retry scheduled for {pending['nextAttemptAt']}."
        )

        online = await client.put(
            "/simulation/device", json={"guest": GUEST, "dropAcks": 1}
        )
        online.raise_for_status()
        lost, received = await observe(
            client, attempts=pending["attempts"] + 1, messages=1, ack=False
        )
        assert lost["acknowledgedAt"] is None
        print("3. Guest online. One message saved, ACK lost. Restarting the app.")

    # A new app and worker share only the two saved snapshots with the first app.
    async with server(directory) as client:
        done, recovered = await observe(
            client, attempts=lost["attempts"] + 1, messages=1, ack=True
        )
        assert done["acknowledgedAt"] and done["nextAttemptAt"] is None
        assert recovered == received
        print(
            f"4. Attempt {done['attempts']} acknowledged. The inbox still has one message."
        )

        lookup = await client.get("/" + recovered[0]["confirmationCode"])
        assert lookup.raise_for_status().json() == BOOKING
        replay = await client.post("/bookings", json=BOOKING)
        assert replay.status_code == 200 and replay.json() == BOOKING
        assert await observe(
            client, attempts=done["attempts"], messages=1, ack=True
        ) == (done, received)
        print("5. Code lookup and booking replay passed. No extra delivery.")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="pentice-demo-") as directory:
        asyncio.run(run(Path(directory)))
