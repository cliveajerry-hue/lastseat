# LastSeat

[![ci](https://github.com/cliveajerry-hue/lastseat/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/cliveajerry-hue/lastseat/actions/workflows/ci.yml)

When a popular event goes on sale, many people try to book the same seat at the same moment. A simple backend checks that the seat is free and then books it, so two people can both pass the check and both get the seat. LastSeat is a ticket booking API that makes this bug happen on purpose, fixes it, and measures the difference.

Built with FastAPI, Postgres, Redis and k6.

## Results

200 users try to book 10 seats at the same moment. Each cell is the median of 10 runs (lowest to highest).

| Setup | Double-booked seats | Bookings accepted for 10 seats | p95 of accepted bookings |
|---|---|---|---|
| No protection | 9 (6 to 10) | 33.5 (25 to 44) | 119.8 ms (102.5 to 135.0) |
| Unique index only | 0 (0 to 0) | 10 (10 to 10) | 100.8 ms (94.6 to 124.5) |
| Row lock only | 0 (0 to 0) | 10 (10 to 10) | 100.9 ms (77.9 to 109.6) |

- **The unique index alone also stopped every double booking.**
- **The lock was not faster than the index.** Each won 5 of 10 rounds on every response time compared.
- **The lock is still needed for seat holds that expire.** The index only sees finished bookings. It cannot tell who holds a seat or if that hold has run out.

The app uses both by default. The lock makes the decision and the index is the safety net.

### Seat list cache

50 users read a list of 500 seats without a pause, while a small share of requests book a seat.

| Bookings | Redis cache | Read p50 | Read p95 | Requests per second |
|---|---|---|---|---|
| 5% | off | 54.9 ms (53.2 to 57.8) | 100.1 ms (92.7 to 127.9) | 812 (797 to 824) |
| 5% | on | 31.2 ms (24.5 to 32.2) | 83.6 ms (75.6 to 88.4) | 1267 (1229 to 1524) |
| 1% | off | 54.8 ms (51.4 to 66.6) | 135.4 ms (98.2 to 149.5) | 796 (727 to 812) |
| 1% | on | 24.9 ms (17.6 to 27.4) | 78.2 ms (70.7 to 87.7) | 1444 (1320 to 1981) |

The cache won all 10 rounds on these three numbers. Early DEV runs hinted at slower bookings with the cache on. The final runs did not show it. Booking p95 at 5% bookings had no clear difference.

If Redis is down or slow, the API keeps working and reads the list from Postgres.

## How a hold and confirm work

```mermaid
sequenceDiagram
    actor User
    participant API
    participant Postgres
    participant Redis
    User->>API: Hold seat 7
    API->>Postgres: Lock the seat row and check it
    API->>Postgres: Save who holds it and until when, then commit
    API->>Redis: Clear the cached seat list
    API-->>User: 201 with the time the hold ends
    User->>API: Confirm seat 7 with an Idempotency-Key
    API->>Postgres: Lock the seat row and check it again
    alt This key already confirmed this seat
        API-->>User: 201 with the first booking
    else The hold is yours and still live
        API->>Postgres: Save the booking and the key, then commit
        API->>Redis: Clear the cached seat list
        API-->>User: 201 with the booking
    else Taken, expired or held by someone else
        API-->>User: 409
    end
```

## The race and the fix

**The race.** Two requests read the seat at the same moment and both see that it is free. Both insert a booking.

**The fix.** `SELECT ... FOR UPDATE` locks the seat row before the check. The second request waits for the first to commit, then sees that the seat is taken and gets a 409. Compare `book_naive` and `book_locked` in [app/bookings.py](app/bookings.py).

## Method

- The [benchmark plan](docs/benchmark-plan.md) was committed before the final session and never changed.
- One session made all 70 runs, 10 for each of 7 setups. No run was invalid.
- Every run got a new database, and SQL counted the double bookings.
- A setup counts as faster only if it wins at least 9 of 10 rounds.
- Every number here comes from [results/facts.json](results/facts.json), rounded. The raw files are in [results/final](results/final).

## Honest limits

- One laptop, with k6 on the same machine as everything else. The numbers compare setups. They do not show what a server could do.
- With no protection more bookings are accepted, so those response times cover a different mix of requests.
- With no double bookings, each run has only 10 accepted bookings, so that p95 is close to the slowest one.
- The flash sale measured the index and the lock one at a time, never together.
- No payments, and not deployed.
- No login rate limiting. Nothing slows down password guessing.
- No limit on holds per user. One user can hold many seats at once.
- No cleanup of old idempotency keys. The table only grows.
- The cache needs the Postgres and Redis clocks to agree. On two servers they can drift apart.
- After a cache clear, many readers can miss at once and all read from Postgres.
- Naive mode is only for comparison. It ignores holds and can deadlock with a confirm, which gives one request an error 500.
- The default passwords and secret in `docker-compose.yml` are for local use only.

## Run it

You need Docker with Compose, Git and Bash. It was tested on Ubuntu in WSL2.

```bash
git clone https://github.com/cliveajerry-hue/lastseat.git
cd lastseat
docker compose up -d --build
curl -s --retry 10 --retry-all-errors localhost:8000/health
```

Try the API at http://localhost:8000/docs. Only an admin can create events. Register a user first, then run:

```bash
docker compose exec app python -m app.make_admin you@example.com
```

Run the 99 tests, which also recalculate `facts.json` from the raw files:

```bash
docker compose --profile test run --rm --build test
```

## Reproduce the numbers

Stop the app first with `docker compose stop app`, so that it does not share the CPU.

```bash
# Flash sale: no protection, unique index only, row lock only
./bench.sh --users 200 --seats 10 --workers 4 --pool-size 20 --strategy naive --index off
./bench.sh --users 200 --seats 10 --workers 4 --pool-size 20 --strategy naive --index on
./bench.sh --users 200 --seats 10 --workers 4 --pool-size 20 --strategy locked --index off

# Seat list: change --cache to off and --booking-percent to 1 for the other rows
./bench.sh --scenario seat-list --users 50 --seats 500 --workers 4 --pool-size 10 --strategy locked --index on --cache on --booking-percent 5
```

Each command is one run and saves a file in `results/dev`. Your times will differ from mine.

The full session of 70 runs needs Windows with WSL2, because it checks how busy the laptop is. It refuses to start while `results/final` exists, so remove that folder in your clone first:

```bash
rm -r results/final
./final.sh
```

Stop everything and delete its data with `docker compose down -v`.

## License

[MIT](LICENSE)
