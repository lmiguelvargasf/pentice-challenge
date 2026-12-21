# Booking confirmation delivery

FastAPI accepts a booking, saves a five-character code, and delivers it to a
simulated guest inbox. The POST response contains only the booking details.
The guest acknowledges receipt after saving the message. Everything runs locally.

## HOW TO RUN

Use Python 3.12+ and [uv](https://docs.astral.sh/uv/). Run commands from the
repository root.

### One-command demo

```sh
uv run --locked python -u demo.py
```

The demo runs the FastAPI app in-process with a temporary directory. It creates
a booking while the guest is offline, reconnects the device, drops the first ACK
and restarts the app. It checks that the retry gets an ACK, the inbox still has
one message, the code resolves and replaying the booking leaves delivery unchanged.
It prints progress to stdout and JSON events to stderr. No running server or
network connection is needed once dependencies are installed.

### Start the API

Run one server process per data directory. Disable access logs because request
URLs can contain guest contacts or confirmation codes.

```sh
uv sync --locked
uv run --locked uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

Open [the API docs](http://127.0.0.1:8000/docs) or use a second terminal.
The examples assume a fresh data directory. Set `BOOKING_DATA_DIR` before starting
the server to use a different directory. The default is `./data`.

### Try a booking

```sh
base=http://127.0.0.1:8000
curl -i -X POST "$base/bookings" -H 'Content-Type: application/json' \
  -d '{"reservationId":"R123","guest":"ana@example.com"}'

curl -s "$base/simulation/inbox?guest=ana%40example.com"
curl -s "$base/bookings/R123/delivery"
```

Delivery happens in the background. If the inbox is still empty, read it again.
For an inbox entry like `{"reservationId":"R123","confirmationCode":"a2b34"}`,
use the actual code in `curl "$base/a2b34"` to retrieve the booking.
An unknown code returns 404. Malformed codes and invalid request bodies return 422.

### Inspect delivery

`GET /bookings/{reservationId}/delivery` returns `attempts`, `acknowledged` and
three UTC timestamps. All three start as `null`.

| Field | Meaning |
| --- | --- |
| `lastAttemptAt` | When the worker recorded the latest attempt, just before sending. |
| `nextAttemptAt` | Earliest retry time if the ACK is missing. Cleared on acknowledgement. |
| `acknowledgedAt` | When the server recorded the matching ACK. |

The worker writes the attempt count and fallback deadline together before sending.
If the guest receives the message but the server cannot save the ACK, the deadline
still triggers a retry. A crash immediately before a send can therefore count an
attempt that never reached the guest. Older files retain pending deadlines.
Historical timestamps that were never recorded stay `null`.

The `bookings.delivery` logger emits one JSON object per event. Follow a
`reservationId` through `delivery_attempt`, `retry_scheduled`,
`duplicate_suppressed` and `delivery_acknowledged`. Retries include a reason
and deadline. An ACK write failure logs `ack_persistence_failed` as the reason.
Delivery events omit guest contacts, confirmation codes and raw exception text.

### Reproduce an offline device and a lost acknowledgement

```sh
curl -i -X PUT "$base/simulation/device" -H 'Content-Type: application/json' \
  -d '{"guest":"sam@example.com","online":false}'
curl -i -X POST "$base/bookings" -H 'Content-Type: application/json' \
  -d '{"reservationId":"R456","guest":"sam@example.com"}'
sleep 1
curl -s "$base/bookings/R456/delivery"
curl -s "$base/simulation/inbox?guest=sam%40example.com"

curl -i -X PUT "$base/simulation/device" -H 'Content-Type: application/json' \
  -d '{"guest":"sam@example.com","online":true,"dropAcks":1}'
```

Repeat the two GETs above. While offline, the inbox stays empty and the attempt
count increases. The first online attempt stores the message and loses its ACK.
The next retry gets an ACK. The inbox still contains one message. Changing device
settings leaves the current retry deadline in place.

To exercise recovery, stop the server while a booking is pending and restart it
with the same data directory. Device settings reset to online with no ACK loss.
The booking, retry deadline and inbox survive.

### Run the checks

```sh
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

The tests use temporary files. They cover concurrent requests, code collisions,
offline guests, missing or incorrect ACKs, restarts, failed writes, corrupt files
and log contents. One test fails the server's ACK write after the guest has saved
its message, then restarts the app and checks for duplicates. A controlled clock
verifies every backoff step, the 30-second cap and that retries never fire early.

### Delivery protocol

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI
    participant B as Booking file
    participant W as Delivery worker
    participant G as Simulated guest
    C->>A: POST /bookings
    A->>B: Save booking, code and pending status
    A-->>C: 201 with booking details only
    W->>B: Record attempt and retry deadline
    W->>G: Send reservation ID and confirmation code
    G->>G: Save one inbox entry for the reservation
    alt ACK arrives
        G-->>W: ACK with reservation ID
    else ACK lost
        G--xW: ACK lost in transit
        Note over W: Wait until the saved deadline
        W->>B: Record another attempt and deadline
        W->>G: Resend the same confirmation
        G->>G: Keep existing entry and suppress duplicate
        G-->>W: ACK with reservation ID
    end
    W->>B: Persist ACK and clear retry deadline
```

## ASSUMPTIONS

- `reservationId` uniquely identifies one immutable booking. It starts with a
  letter or digit and allows up to 128 ASCII letters, digits, dots, underscores
  and hyphens. `guest` is a case-sensitive contact identifier of 1–254 characters
  after trimming. Multiple bookings can go to one guest.
- The first POST returns 201. A replay with the same details returns 200 and
  leaves delivery state unchanged. A different guest for that ID returns 409.
- Codes use five random characters from `a-z` and `0-9`. The allocation check
  and insert share one write lock. After 100 collisions the request fails with
  503 and can be retried. Codes never expire. The `/redoc` route is disabled
  because `redoc` is a valid code.
- The server saves the booking, code and pending status in the same
  `bookings.json` snapshot. A FastAPI lifespan worker scans pending records at
  startup, on new bookings and on retry deadlines. A periodic scan also covers
  a missed wake-up. The worker waits up to five seconds for an ACK matching the
  reservation ID. Retry deadlines are 1, 2, 4, 8, 16 and then 30 seconds from
  the start of each attempt. The worker finishes the current attempt before
  retrying. Retries continue indefinitely. Eventual delivery requires a running
  server, working storage and a guest that eventually responds.
- **Delivery attempts can repeat. Each guest sees one inbox entry per booking.**
  The in-process guest saves the message in a separate `inboxes.json` snapshot
  keyed by guest and reservation ID before returning an ACK. If an ACK is lost
  or the server stops before recording it, the guest recognizes the repeated
  message and acknowledges it again. The duplicate check and inbox insertion
  are a single operation.
- File I/O runs off the event loop via `asyncio.to_thread`. Each file has a
  process-local writer lock. Updates flush and sync a temporary file before
  atomic replacement. Readers see a complete snapshot. Invalid JSON stops
  startup so existing files can be inspected.

## NOT BUILT

- No database, external messaging service, separate guest process or UI.
- No authentication, rate limiting or encryption. Use synthetic data on
  localhost. Short codes are guessable, and the simulation endpoints expose
  inboxes and device controls.
- No multi-process coordination, retention policy or large-volume optimization.
  The worker sends sequentially and updates rewrite a whole file. Keep both
  files together. Deleting the inbox removes duplicate protection.
- Recovery covers process restarts on the same filesystem. There are no
  backups or guarantees against disk loss, corruption or sudden power loss.

## AI LOG

OpenAI Codex read the brief, proposed the delivery assumptions, set up the
repository, wrote the FastAPI service, tests and README, and ran the checks.
The project owner chose FastAPI, ruled out databases and specified the failure
scenarios and delivery priorities. Codex used the local package cache and
tested a forced Uvicorn process restart after losing an ACK. ChatGPT's Skydive
assisted with reviewing the brief, directing Codex, manually testing the running
API, and preparing a demo guide.

For the follow-up, Codex checked for partial edits, added delivery timestamps
and JSON logs, wrote recovery and backoff tests, built the automated demo and
added the sequence diagram. Codex ran the tests and demo, parsed the Mermaid
diagram and checked a local Uvicorn log for exposed contacts and codes. All
checks used the existing environment.

## TIME SPENT

About 6 minutes of measured Codex time for implementation, testing and
documentation through the local checks (16:20:48–16:26:54 UTC). This excludes
publication. The earlier brief review and empty repository setup were untimed.
About 46 minutes elapsed from the initial challenge request to the completion
of the later manual checks. This includes pauses and other activity. Total
active work time was not measured.

The five follow-up changes took about 5 minutes of measured Codex time
(16:48:44–16:53:44 UTC) through implementation, documentation and verification.
A separate side-chat attempt was stopped after 7 seconds and left no local edits.
