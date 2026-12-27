# LastSeat plan

LastSeat is a flash sale ticket booking backend. The core story is a real race condition. Many users try to book the same seat at the same moment. We build a naive version that double books, then a fixed version, and measure both with k6 on one laptop.

Each phase is one session. A phase is done when its checks pass in CI and its work is committed.

## Phase 0. Setup

- FastAPI app with GET /health that checks Postgres and Redis
- Docker Compose with app, postgres and redis
- Alembic with an empty first migration
- pytest against real Postgres and Redis, plus ruff
- GitHub Actions running ruff and pytest with Postgres and Redis service containers
- GitHub repo, private until the project is finished

## Phase 1. Auth and roles

- Users with argon2 password hashes and one of two roles, user or admin
- Register, login, refresh and logout endpoints. Register can never set the role.
- JWT access tokens that last 15 minutes, HS256 only
- Refresh tokens that last 7 days, stored hashed in Postgres
- Refresh token rotation. Each refresh gives a new token and kills the old one.
- Reuse detection. If a used token comes back, the whole token family is revoked. Two refreshes at the same moment with the same token count as reuse.
- A require_admin check, and a command that makes a registered user an admin: `docker compose exec app python -m app.make_admin EMAIL`
- Tests use their own database, lastseat_test, and refuse to run if the name does not end in _test
- Out of scope: login rate limiting. Nothing slows down password guessing, and the README must list this as an honest limit.

## Phase 2. Naive booking and k6

- Events, seats and bookings tables
- A booking endpoint that reads then writes with no locking
- A k6 script where many users book the same seat at once
- Show and count the double bookings, with results saved to a committed file
- A partial unique index allows one active booking per seat. It is always on in the app database. Only the benchmark drops it in lastseat_bench, and four tests drop it for a moment in lastseat_test.

## Phase 3. Row locks, holds and idempotency

- `BOOKING_STRATEGY=locked` is the default. It uses SELECT FOR UPDATE on the seat row. The naive code stays unchanged for comparison.
- Lock order. In locked mode, every path that changes a seat locks the seat row first, then writes bookings or idempotency keys.
- Seat holds that expire if the user does not confirm in time. `HOLD_SECONDS` sets how long they last, and only the database clock decides.
- Idempotency keys on confirm, so a retried request does not book twice. Only successful confirms are stored, so a key can be tried again after a 409.
- Cancelling a booking
- The seat list shows held seats as well as taken seats
- Honest limits that the README must list:
  - No limit on holds per user. One user can hold many seats at once.
  - No cleanup of old idempotency keys. The table only grows.
  - Naive mode ignores holds, so it can book a seat that someone else is holding. It also writes the booking before it touches the seat row, so a confirm at the same moment can deadlock with it. Postgres then ends one of the two requests with an error 500.
- POST /bookings stays the endpoint that the benchmark measures
- Rerun the same k6 script and save the results to a committed file

## Phase 4. Redis seat map cache

- Cache the seat list of each event in Redis. `SEAT_CACHE` turns it on or off, and on is the default.
- The list is only for display. Postgres decides every booking, and no booking code reads Redis.
- Clear the list after a booking, hold, confirm or cancel commits. A failed write clears nothing.
- A cached list lives for 1 second, or until the earliest live hold ends if that is sooner. The time counts from just before Postgres reads the list, so an old list is gone at most 1 second after the write it missed.
- If Redis is down or slow, a cache call gives up after 100 ms and that worker skips Redis for 1 second
- Measure read speed with and without the cache, with 5% and with 1% bookings. Both mixes are reported whatever they show.
- The flash sale benchmark always runs with the cache off
- Honest limits that the README must list:
  - The lifetime of a cached list relies on the Postgres and Redis clocks agreeing. They do on one machine, but two servers can drift apart.
  - Nothing stops many readers from missing at once after a clear. Each of them then reads the list from Postgres.

## Phase 5. Frozen final measurements

- docs/benchmark-plan.md fixes the setups, settings and rules. It is committed together with the code before the first final run.
- `./final.sh` runs the whole session once, 10 rounds of 7 setups. It saves the versions and machine details in results/final/machine.json.
- Commit the raw results in results/final/
- bench/facts.py turns them into results/facts.json, and a test calculates it again
- Every number in the README must come from results/facts.json

## Phase 6. README and release

- README that tells the story with the measured numbers
- How to run it in a few commands
- MIT license
- Check the files and the git history before the repo goes public
- Make the repo public and tag a release
