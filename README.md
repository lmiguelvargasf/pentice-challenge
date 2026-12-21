# Booking confirmation delivery

FastAPI accepts a booking, saves a five-character code, and delivers it to a
simulated guest inbox. The POST response contains only the booking details.
The guest acknowledges receipt after saving the message. Everything runs locally.

## HOW TO RUN

Use Python 3.12+ and [uv](https://docs.astral.sh/uv/). From the repository root,
run one server process per data directory.

```sh
uv sync --locked
uv run --locked uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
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

The tests use temporary files and short retry intervals. They cover concurrent
requests, code collisions, offline guests, missing or incorrect ACKs, restarts,
failed writes and corrupt files.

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
  reservation ID. It retries indefinitely after 1, 2, 4, 8, 16 and then 30
  seconds per attempt. Eventual delivery requires a running server, working
  storage and a guest that eventually responds.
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
tested a forced Uvicorn process restart after losing an ACK. ChatGPT's Skydive assisted with reviewing the brief, directing Codex, manually testing the running API, and preparing a demo guide.

## TIME SPENT

About 6 minutes of measured Codex time for implementation, testing and
documentation through the local checks (16:20:48–16:26:54 UTC). This excludes
publication. The earlier brief review and empty repository setup were untimed.
About 46 minutes elapsed from the initial challenge request to the completion of the later manual checks. This includes pauses and other activity; total active work time was not measured.
