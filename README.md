# Booking confirmation delivery

FastAPI accepts a booking, saves a five-character code, and delivers it to a
simulated SMS or email inbox. The POST response contains only the booking details.
The guest acknowledges receipt after saving the message. Everything runs locally.

Bookings can opt into a **simulated pre-arrival checklist**. The same inbox
message carries the code and reminders. Its ACK confirms receipt only. Guests
can report which reminders they reviewed, and a host can see what remains.
**A self-report never proves identity verification, deposit approval or payment.**

## HOW TO RUN

Use Python 3.12+ and [uv](https://docs.astral.sh/uv/). Run commands from the
repository root.

### One-command demo

```sh
uv run --locked python -u demo.py
```

The demo runs FastAPI in-process with temporary files. It creates a synthetic
stay with an offline email inbox, switches to SMS and drops the first SMS ACK.
The guest marks the ID reminder reviewed before the app restarts. The retry
gets an ACK, the inbox still has one message, the code resolves and replaying
the booking preserves progress. The demo sets the deadline one minute in the
past so the host sees three overdue items. Reporting those items reviewed
clears the follow-up list.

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

### Switch from email to SMS

Use `guest` for the destination and `channel` for the delivery method.
Keep the original address offline so you have time to change it before the ACK.

```sh
curl -i -X PUT "$base/simulation/device" -H 'Content-Type: application/json' \
  -d '{"guest":"jo@example.com","online":false}'
curl -i -X POST "$base/bookings" -H 'Content-Type: application/json' \
  -d '{"reservationId":"R234","channel":"email","guest":"jo@example.com"}'
curl -i -X PUT "$base/bookings/R234/contact" -H 'Content-Type: application/json' \
  -d '{"channel":"sms","guest":"+14155550123","expectedVersion":0}'
curl -s "$base/simulation/inbox?channel=email&guest=jo%40example.com"
curl -s "$base/simulation/inbox?channel=sms&guest=%2B14155550123"
```

Only the SMS inbox should show the confirmation once the worker runs.
The `channel` filter is optional. Encode the leading `+` as `%2B` in URLs.
To try a lost ACK, set `dropAcks` on the original device instead of taking
it offline. A successful change immediately hides the previous inbox entry
and makes the old code return 404, even while the new device is offline.
The worker replaces the reservation's single entry with the new code when
the new device comes online. Retries to that contact reuse the new code.

`PUT /bookings/{reservationId}/contact` requires `guest` and `channel`. It returns
the updated booking without the code. Repeating the current contact is safe,
even after acknowledgement. A different contact after acknowledgement returns
409. An unknown reservation returns 404. An invalid contact returns 422.

The first contact edit can omit `expectedVersion`, which defaults to zero.
For subsequent changes, send the current version as a JSON integer. Read
the `Contact-Version` header from `GET /bookings/{reservationId}/delivery` or
the last successful contact PUT. Keep that version when retrying an edit.
A stale edit to a different destination returns 409. Repeating the current
destination leaves both the version and the code unchanged.

### Try the optional pre-arrival checklist

Include `preArrival` at creation to supply times, a review deadline and a
simulated host chat alias for this stay. The values below are fictional.
Omitting the object preserves the original booking and inbox responses.

```sh
curl -i -X POST "$base/bookings" -H 'Content-Type: application/json' \
  -d '{
    "reservationId": "R789",
    "guest": "lee@example.com",
    "preArrival": {
      "checkInAt": "2032-06-18T16:00:00-04:00",
      "checkOutAt": "2032-06-21T10:00:00-04:00",
      "dueAt": "2032-06-18T10:00:00-04:00",
      "hostContact": "demo-desk"
    }
  }'
curl -s "$base/simulation/inbox?guest=lee%40example.com"
```

Once the message appears, inspect `checklist.details` and `checklist.reminders`.
The four item IDs are `checkIn`, `idReminder`, `depositReminder` and `hostContact`.
The ID and deposit reminders ask guests to check which requirements apply.

```sh
list="$base/simulation/checklists/R789"
curl -s "$list?guest=lee%40example.com"
curl -s -X PUT "$list/items/idReminder?guest=lee%40example.com" \
  -H 'Content-Type: application/json' -d '{"reviewed":true}'
curl -s "$base/simulation/host/follow-ups"
```

The PUT sets the guest's self-report. Repeating it has the same effect.
Use `{"reviewed":false}` to reopen an item. A different guest, an undelivered
checklist or a booking without one returns 404. Unknown items, non-boolean
values and extra report fields return 422.

The host view lists incomplete checklists by earliest deadline, including
bookings awaiting delivery. Each row shows the reservation ID, deadline,
`deliveryAcknowledged`, `selfReported`, `outstanding` and `overdue`. All open
items for a stay become overdue at `now >= dueAt`. The API evaluates this
when queried. Completing every item removes the row. Reopening one restores it.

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
`duplicate_suppressed` and `delivery_acknowledged`. A stale send or ACK logs
`delivery_superseded` if the contact changed or another attempt already
recorded the ACK. Retries include a reason and deadline. An ACK write
failure logs `ack_persistence_failed` as the reason.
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

The tests use temporary files. They cover competing edits, timeouts after
inbox receipt, stale worker scans, duplicate ACKs, cancelled writes,
contact changes during a send or ACK, switching back to an earlier address,
concurrent requests, retired code collisions and lookup after restart,
offline guests, missing or incorrect ACKs, restarts, failed writes, corrupt files
and log contents. One test fails the server's ACK write after the guest has saved
its message, then restarts the app and checks for duplicates. A controlled clock
verifies every backoff step, the 30-second cap and that retries never fire early.
Checklist tests cover old snapshots, guest isolation, repeated and concurrent
reports, deadline boundaries, input validation and recovery after a lost ACK.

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
    opt Contact changes before acknowledgement
        C->>A: PUT updated contact
        A->>B: Retire old code, save replacement and increment contact version
    end
    W->>B: Read current contact and record attempt and deadline
    W->>G: Send code and optional checklist to current contact
    G->>G: Check contact version and save one entry per reservation
    alt ACK arrives
        G-->>W: ACK with reservation ID and contact version
    else ACK lost
        G--xW: ACK lost in transit
        alt Contact version unchanged
            Note over W: Wait until the saved deadline
        else Contact changes before retry
            C->>A: PUT updated contact
            A->>B: Rotate code, increment version and clear retry deadline
        end
        W->>B: Record another attempt and deadline
        W->>G: Retry the current code at the current contact
        alt Stored entry matches the current version
            G->>G: Keep existing entry and suppress duplicate
        else Stored entry belongs to an older version
            G->>G: Replace the entry with the new contact and code
        end
        G-->>W: ACK with reservation ID and contact version
    end
    W->>B: Save first matching ACK and clear deadline
    opt Guest self-report
        Note over A,G: Available after inbox receipt, even if the ACK is lost
        G->>A: Mark a reminder reviewed or reopen it
        A->>B: Save progress separately from the ACK
    end
```

## ASSUMPTIONS

- `reservationId` uniquely identifies one booking. It starts with a
  letter or digit and allows up to 128 ASCII letters, digits, dots, underscores
  and hyphens. `guest` is a case-sensitive contact identifier of 1–254 characters
  after trimming. Multiple bookings can go to one guest. Explicit `sms` requires
  an international number with a leading `+` and `email` requires a basic email
  address. Older requests without a channel still work. International numbers
  use SMS and other identifiers, including simulator aliases, use email.
- The first POST returns 201. A replay with the same details returns 200 and
  preserves delivery and checklist state. A conflicting POST returns 409, so
  replaying an old booking cannot undo a contact change.
- A contact edit and an ACK compete for the same booking lock. If the edit
  commits first, it retires the old code, allocates a new one, increments
  the contact version and clears the retry deadline in one write. Attempts
  and checklist progress survive. A late send or ACK for the old version
  cannot complete the new delivery, even after switching back to the same
  address. If the ACK commits first, a redirect returns 409.
- Each opted-in stay supplies timezone-aware timestamps with
  `dueAt <= checkInAt < checkOutAt`. Past deadlines allow overdue simulations.
  The host alias starts with a letter and allows up to 64 ASCII letters, digits,
  underscores and hyphens. No listing's schedule or policy is assumed.
- The optional checklist shares the confirmation's retry schedule, ACK and
  duplicate protection. The reminders stay fixed. Guest reports live in
  the booking record so a retry cannot reset progress. An incomplete checklist
  never causes a resend. A completed checklist cannot stop an unacknowledged
  delivery from retrying.
- Codes use five random characters from `a-z` and `0-9`. The allocation check
  and insert share one write lock. After 100 collisions the request fails with
  503 without changing the booking. Retired codes remain reserved across
  restarts so another booking cannot reuse them. Active codes have no time
  limit. The `/redoc` route is disabled because `redoc` is a valid code.
- The server saves the booking, code and pending status in the same
  `bookings.json` snapshot. A FastAPI lifespan worker scans pending records at
  startup, on new bookings and on retry deadlines. A periodic scan also covers
  a missed wake-up. The worker waits up to five seconds for an ACK matching the
  reservation ID and contact version. Retry deadlines are 1, 2, 4, 8, 16 and
  then 30 seconds from the start of each attempt. The worker finishes the
  current attempt before retrying. Retries continue indefinitely. Delivery
  requires a running server, working storage and a guest that eventually responds.
- **Delivery attempts can repeat. Each booking has at most one inbox entry.**
  The in-process guest saves the message in a separate `inboxes.json` snapshot
  keyed by reservation ID across both channels. After a lost ACK or restart,
  the worker reads the current contact and code. On delivery, the simulator
  creates an entry if none exists. If the entry matches the current contact
  version, the simulator acknowledges it without adding a copy. If the entry
  has an older version, the simulator replaces it with the new contact and code.
  The simulator holds the booking lock while checking the version and
  committing the inbox write.
  Inbox and checklist reads also check that version. Older inbox files load
  as version zero. Startup rejects an inbox entry whose key differs from
  its reservation ID, since it could otherwise appear twice.
- File I/O runs off the event loop via `asyncio.to_thread`. Handles for the
  same path share a process-local writer lock, including when a cancelled
  task's thread is still writing. Updates flush and sync a temporary file before
  atomic replacement. Readers see a complete snapshot. Invalid JSON stops
  startup so existing files can be inspected.

## NOT BUILT

- **The simulator guarantees at most one visible entry and one active code
  per reservation.** A lost ACK can follow a successful read. Revoking the code
  blocks future lookups but cannot undo that read or recall a delivered SMS
  or email. Code rotation applies to new edits. Existing snapshots keep
  their saved codes until a successful redirect.
- No provider is connected or tested. A timeout can mean a provider accepted
  the send but the response was lost. Retrying can duplicate a message and
  skipping the retry can lose it. Real delivery needs a provider integration,
  a way to resolve uncertain sends, and an agreed cutoff for edits, such as
  before dispatch. Even provider deduplication cannot guarantee exactly one
  message reaches a person across both channels.
- No database, separate guest process or UI.
- No identity documents, ID verification, deposit processing, payment collection
  or proof of completion. The simulation accepts a reviewed flag for each item.
  The host alias and follow-up list are informational. No chat thread, automatic
  escalation or real guest contact is implemented.
- No authentication, rate limiting or encryption. Use synthetic data on
  localhost. The guest query parameter selects a simulated inbox. Anyone with
  API access can impersonate a guest or inspect host follow-ups. Short codes
  are guessable.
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

The project owner requested a synthetic pre-arrival checklist inspired by
guest booking workflows. Codex added optional stay details, shared confirmation
delivery, independent self-reports and the host follow-up view. Codex also
extended the tests, demo and documentation and ran the local checks.

For `change-1`, Codex added simulated SMS and email delivery, contact updates
and one inbox entry per reservation. It tested delayed sends and ACKs,
restarts and contact changes, and updated the demo and documentation.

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

For the pre-arrival checklist, 4 minutes 54 seconds elapsed in the Codex
session from initial inspection through the local test run (17:03:00–17:07:54
UTC). This measures session time only. Total active work remains unmeasured.
