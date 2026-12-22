# LastSeat plan

LastSeat is a flash sale ticket booking backend. The core story is a real race condition. Many users try to book the same seat at the same moment. We build a naive version that double books, then a fixed version, and measure both with k6 on one laptop.

Each phase is one session. A phase is done when its checks pass in CI and its work is committed.

## Phase 0. Setup

- FastAPI app with GET /health that checks Postgres and Redis
- Docker Compose with app, postgres and redis
- Alembic with an empty first migration
- pytest against real Postgres and Redis, plus ruff
- GitHub Actions running ruff and pytest with Postgres and Redis service containers
- Private GitHub repo

## Phase 1. Auth and roles

- Users with argon2 password hashes
- Login that returns a PyJWT token
- Two roles. Organizers create events and seats. Customers book.
- Tests for each role check

## Phase 2. Naive booking and k6

- Events, seats and bookings tables
- A booking endpoint that reads then writes with no locking
- A k6 script where many users book the same seat at once
- Show and count the double bookings, with results saved to a committed file

## Phase 3. Row locks, holds and idempotency

- SELECT FOR UPDATE on the seat row
- Seat holds that expire if the user does not confirm in time
- Idempotency keys so a retried request does not book twice
- Rerun the same k6 script and save the results to a committed file

## Phase 4. Redis seat map cache

- Cache the seat map in Redis
- Keep the cache correct when seats are held, booked or released
- Measure read speed with and without the cache

## Phase 5. Frozen final measurements

- Fix the versions, settings and machine state for every run
- Run every k6 scenario again and commit the raw results
- Every number in the README must come from these files

## Phase 6. README and release

- README that tells the story with the measured numbers
- How to run it in a few commands
- Tag a release
