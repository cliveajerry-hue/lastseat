# Benchmark plan for the final session

This plan is committed together with the code before any final run starts. That commit is the freeze. Nothing in this plan or in the measured code changes after it.

All final results come from one session, started once with `./final.sh`.

## What we run

Every setup runs 10 times, one run at a time, for 70 runs in total. All runs use 4 workers.

### Part 1, flash sale

200 users try to book 10 seats at the same moment. Each user sends one request. The pool size is 20 connections per worker and the seat cache is off.

| Setup | Strategy | Unique index |
|---|---|---|
| naive-index-off | naive | off |
| naive-index-on | naive | on |
| locked-index-off | locked | off |

### Part 2, seat list

50 users send requests without a pause to an event with 500 seats. Most requests read the seat list. The rest book a random seat and cancel it at once. The pool size is 10 connections per worker, the strategy is locked and the unique index is on. Each run warms up for 5 seconds and then measures for 20 seconds.

| Setup | Seat cache | Bookings |
|---|---|---|
| seat-list-cache-on-b5 | on | 5% |
| seat-list-cache-on-b1 | on | 1% |
| seat-list-cache-off-b5 | off | 5% |
| seat-list-cache-off-b1 | off | 1% |

### Order

Part 1 runs first, then part 2. A round runs every setup of the part once, in the order of the table. Each round starts one setup later than the round before, so no setup always goes first.

## How a run works

- The Docker image is built once, before the first run. Every run uses that same image.
- Every run gets a new empty database, an empty Redis database and new app workers.
- k6, the app, Postgres and Redis all run on the same laptop.
- The app container is stopped during the session, because the runs start their own app.
- Before each run, the session checks how busy the whole laptop is, Windows included. If the CPU is more than 15% busy, it waits and checks again for up to 2 minutes. Then the run starts anyway. The CPU number is saved for every run, and a busy start never makes a run invalid.
- The machine details are saved once, at the start. Whether the laptop is plugged in is also saved for every run.

## Rules

These rules are fixed before we see any final result.

1. A run is invalid only if the existing checks say so. The checks are a 5xx or any other unexpected status, a timeout or a missing response, a flash sale with a different number of requests than users, a seat list run without any reads or bookings, or counts that do not match the database.
2. Every invalid run is kept and reported.
3. The setup of an invalid run is run once more at the end of the session. If that rerun is valid, it takes the place of the invalid run in its round. If it is also invalid, the round stays empty for that setup.
4. A run that stops without a result file has no numbers. It is reported and rerun once, the same way as an invalid run.
5. A slow run is not an invalid run. No run is dropped or repeated because its number looks bad.
6. We say that one setup is faster only if it wins at least 9 of the 10 rounds. Otherwise we say that there was no clear difference. A tie or an empty round is a win for neither side.

## What we report

For every number below we report the median, the lowest and the highest value over the 10 rounds.

### Flash sale, for each of the 3 setups

- Double-booked seats, counted with SQL
- Extra bookings, counted with SQL. This is the number of active bookings beyond the first one on each seat.
- Successful bookings, which are the active bookings counted with SQL. The checks make sure that this equals the number of 201 responses.
- p50 and p95 response time of the 201 responses
- p50 and p95 response time of the 409 responses

Rounds won, for each of the four response times. Lower is better.

- naive-index-off against naive-index-on
- naive-index-off against locked-index-off
- naive-index-on against locked-index-off

### Seat list, for each of the 4 setups

- p50 and p95 response time of the seat list reads
- p50 and p95 response time of the bookings, with 201 and 409 responses together
- Requests per second, over all requests
- Cache hit rate of the seat list reads, only with the cache on
- Number of reads that skipped the cache because of a Redis error, only with the cache on
- Cache clears per second

Rounds won with the cache on against the cache off, for p50 and p95 of the reads, p50 and p95 of the bookings, and requests per second. This is done separately for 5% and for 1% bookings. Lower is better for p50 and p95, and higher is better for requests per second.

### Session

- Number of runs and every invalid run with its reason
- Number of runs that started while the laptop was busy
- Number of runs that were not plugged in

## Known limits

- The DEV runs showed slightly slower bookings with the cache on at 5% bookings. Clearing the cache is extra work for a booking, so the booking times are reported as the cost of the cache.
- A setup with no double bookings has only 10 successful bookings in a run. Its p95 for 201 responses is therefore close to the slowest one.
- naive-index-off accepts more bookings than the other two setups, so its 201 and 409 response times cover a different mix of requests.
- The load generator shares the CPU with the app, so the numbers are for comparing setups on this laptop. They do not show what a server could do.

## Files

- `results/final/` has one file per run, `session.jsonl` with one line per run in the order they ran, and `machine.json`
- `results/facts.json` has every reported number with the files it comes from. `bench/facts.py` makes it.
- `tests/test_facts.py` calculates every fact again from the raw files, on the laptop and in CI
