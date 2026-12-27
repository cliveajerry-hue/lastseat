"""Run one load test against the app, check it with SQL and save a JSON result.

flash-sale: many users race for a few seats once, always with the seat cache off.
seat-list: mostly seat list reads and a few bookings for a fixed time, to compare the cache.

Run it with ./bench.sh from the project root.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.auth import make_access_token
from app.bookings import ONE_ACTIVE_INDEX, STRATEGIES, insert_event
from app.seat_cache import SEAT_CACHE_TTL
from bench.clear_redis import clear_redis

DB_URL = make_url(os.environ["DATABASE_URL"])
# Runs on import, before anything can touch a database. This command drops it.
if not (DB_URL.database or "").endswith("_bench"):
    raise SystemExit(f"Refusing to run: database name {DB_URL.database!r} does not end in _bench")

BASE_URL = "http://127.0.0.1:8000"
K6_TIMEOUT_CODE = "1050"
SCRIPTS = {"flash-sale": "bench/book.js", "seat-list": "bench/seat_list.js"}
WARMUP_SECONDS = 5
MEASURE_SECONDS = 20
# What each kind of request may answer in the seat-list scenario. Anything else is an error.
EXPECTED = {"reads": {"200"}, "bookings": {"201", "409"}, "cancels": {"204"}}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="./bench.sh", description=__doc__)
    parser.add_argument("--scenario", choices=sorted(SCRIPTS), default="flash-sale")
    parser.add_argument("--users", type=int, default=200, help="how many at the same time")
    parser.add_argument("--seats", type=int, default=10, help="seats in the event")
    parser.add_argument("--workers", type=int, default=4, help="uvicorn workers")
    parser.add_argument("--pool-size", type=int, default=10, help="connections per worker")
    parser.add_argument("--strategy", choices=sorted(STRATEGIES), default="naive")
    parser.add_argument("--index", choices=["on", "off"], default="off", help="unique index")
    parser.add_argument(
        "--cache", dest="seat_cache", choices=["on", "off"], default="off", help="seat list cache"
    )
    parser.add_argument(
        "--booking-percent", type=int, help="seat-list only, the rest are reads (default 5)"
    )
    parser.set_defaults(label="DEV")
    parser.add_argument(
        "--final", dest="label", action="store_const", const="FINAL", help="needs a clean commit"
    )
    parser.add_argument(
        "--trial", dest="label", action="store_const", const="TRIAL", help="short, to throw away"
    )
    args = parser.parse_args()
    if min(args.users, args.seats, args.workers, args.pool_size) < 1:
        parser.error("users, seats, workers and pool size must be at least 1")
    if args.scenario == "flash-sale":
        if args.seat_cache == "on" or args.booking_percent is not None:
            parser.error("flash-sale always runs with the cache off and sends only bookings")
        return args
    if args.booking_percent is None:
        args.booking_percent = 5
    if not 1 <= args.booking_percent <= 99:
        parser.error("booking percent must be from 1 to 99")
    return args


def check_commit(label: str, commit: str | None) -> None:
    if not commit:
        raise SystemExit("COMMIT is not set. Run ./bench.sh instead.")
    if label == "FINAL" and commit.endswith("-dirty"):
        raise SystemExit("Refusing to run: a FINAL result needs a clean commit")


def check_connections(wanted: int, free: int) -> None:
    if wanted > free:
        raise SystemExit(
            f"Refusing to run: workers x pool size is {wanted}, but Postgres has only {free}"
            " connections free under max_connections"
        )


async def recreate_database(wanted_connections: int) -> int:
    engine = create_async_engine(DB_URL.set(database="postgres"), isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        max_connections = int(await conn.scalar(text("SHOW max_connections")))
        reserved = int(await conn.scalar(text("SHOW superuser_reserved_connections")))
        # Includes this connection, which stands for the one that watches the run later.
        in_use = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'"
                " AND datname IS DISTINCT FROM :name"
            ),
            {"name": DB_URL.database},
        )
        check_connections(wanted_connections, max_connections - reserved - in_use)
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{DB_URL.database}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{DB_URL.database}"'))
    await engine.dispose()
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    return max_connections


async def seed(conn: AsyncConnection, users: int, seats: int) -> dict:
    """Create the event and users, and sign the tokens here so argon2 is not part of the test."""
    event_id = await insert_event(conn, "Benchmark", seats)
    seat_ids = (
        await conn.scalars(
            text("SELECT id FROM seats WHERE event_id = :id ORDER BY number"), {"id": event_id}
        )
    ).all()
    user_ids = (
        await conn.scalars(
            text(
                "INSERT INTO users (email, password_hash) SELECT 'u' || n || '@bench.invalid', '!'"
                " FROM generate_series(1, CAST(:users AS integer)) AS n RETURNING id"
            ),
            {"users": users},
        )
    ).all()
    secret = os.environ["JWT_SECRET"]
    return {
        "event_id": event_id,
        "seat_ids": list(seat_ids),
        "users": [
            {"token": make_access_token(user_id, secret), "seat_id": seat_ids[i % seats]}
            for i, user_id in enumerate(user_ids)
        ],
    }


async def wait_until_warm(conn: AsyncConnection, server: subprocess.Popen, wanted: int) -> None:
    """Every worker opens its whole pool before it serves, so count the open connections."""
    deadline = time.monotonic() + 60
    opened = 0
    while opened != wanted:
        if server.poll() is not None:
            raise SystemExit("uvicorn stopped during startup, see the log above")
        if time.monotonic() > deadline:
            raise SystemExit(f"Only {opened} of {wanted} database connections opened")
        await asyncio.sleep(0.1)
        opened = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND backend_type = 'client backend' AND pid <> pg_backend_pid()"
            )
        )


async def count_bookings(conn: AsyncConnection) -> dict:
    result = await conn.execute(
        text(
            "SELECT coalesce(sum(n), 0)::int AS active_bookings,"
            " count(*) FILTER (WHERE n > 1)::int AS double_booked_seats,"
            " coalesce(sum(n - 1), 0)::int AS extra_bookings"
            " FROM (SELECT count(*) AS n FROM bookings WHERE status = 'active' GROUP BY seat_id)"
        )
    )
    return dict(result.one()._mapping)


def read_points(k6_output: Path, metric: str) -> list[dict]:
    points = []
    with k6_output.open() as lines:
        for line in lines:
            if metric not in line:  # skips most lines without parsing them
                continue
            point = json.loads(line)
            if point["type"] == "Point" and point["metric"] == metric:
                points.append(point["data"])
    return points


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * q
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def latency(responses: list[dict]) -> dict:
    values = [r["value"] for r in responses]
    return {"count": len(values), "p50": percentile(values, 0.5), "p95": percentile(values, 0.95)}


def sent_at(response: dict) -> datetime:
    # k6 stamps each point when the request ends, so take off the duration to get the send time.
    return datetime.fromisoformat(response["time"]) - timedelta(milliseconds=response["value"])


def count_timeouts(responses: list[dict]) -> int:
    return sum(r["tags"].get("error_code") == K6_TIMEOUT_CODE for r in responses)


def summarize(responses: list[dict], database: dict, users: int) -> dict:
    """Turn k6 http_req_duration points and SQL counts into one result."""
    statuses = Counter(r["tags"]["status"] for r in responses)
    problems = []
    if len(responses) != users:
        problems.append(f"{users} users but {len(responses)} requests")
    if statuses["201"] != database["active_bookings"]:
        problems.append(
            f"{statuses['201']} responses were 201 but the database has"
            f" {database['active_bookings']} active bookings"
        )
    # Status 0 means no response: a timeout or a broken connection.
    for status, count in sorted(statuses.items()):
        if status not in ("201", "409"):
            problems.append(f"{count} responses had status {status}")
    sent = [sent_at(r) for r in responses]
    return {
        "valid": not problems,
        "problems": problems,
        **database,
        "requests": len(responses),
        "responses_by_status": dict(sorted(statuses.items())),
        "errors": sum(n for status, n in statuses.items() if status not in ("201", "409")),
        "timeouts": count_timeouts(responses),
        "latency_ms": {
            "all": latency(responses),
            "201": latency([r for r in responses if r["tags"]["status"] == "201"]),
            "409": latency([r for r in responses if r["tags"]["status"] == "409"]),
        },
        "send_spread_ms": (max(sent) - min(sent)) / timedelta(milliseconds=1) if sent else None,
    }


def summarize_seat_list(responses: list[dict], cache_points: list[dict], database: dict) -> dict:
    """Speed comes from the measured part only. The checks also cover the warm-up."""
    statuses = Counter((r["tags"]["name"], r["tags"]["status"]) for r in responses)
    problems = []
    errors = 0
    # Status 0 means no response: a timeout or a broken connection.
    for (name, status), count in sorted(statuses.items()):
        if status not in EXPECTED[name]:
            errors += count
            problems.append(f"{count} {name} had status {status}")
    booked, cancelled = statuses["bookings", "201"], statuses["cancels", "204"]
    if booked - cancelled != database["active_bookings"]:
        problems.append(
            f"{booked} bookings minus {cancelled} cancels is not the"
            f" {database['active_bookings']} active bookings in the database"
        )

    measured = [r for r in responses if r["tags"]["scenario"] == "measure"]
    by_name = {name: [r for r in measured if r["tags"]["name"] == name] for name in EXPECTED}
    if not by_name["reads"] or not by_name["bookings"]:
        problems.append("no reads or no bookings in the measured part")
    seconds = None
    if measured:
        ended = max(datetime.fromisoformat(r["time"]) for r in measured)
        seconds = (ended - min(sent_at(r) for r in measured)).total_seconds()
    cache = {"reads": Counter(), "writes": Counter()}
    for point in cache_points:
        if point["tags"]["scenario"] == "measure":
            kind = "reads" if point["tags"]["name"] == "reads" else "writes"
            cache[kind][point["tags"]["result"]] += 1
    cache_used = cache["reads"].total() > cache["reads"]["off"]
    return {
        "valid": not problems,
        "problems": problems,
        **database,
        "errors": errors,
        "timeouts": count_timeouts(responses),
        "whole_run_booked": booked,
        "whole_run_cancelled": cancelled,
        "measured_seconds": seconds,
        "requests": len(measured),
        "requests_per_second": len(measured) / seconds if seconds else None,
        "responses_by_status": {
            name: dict(sorted(Counter(r["tags"]["status"] for r in rows).items()))
            for name, rows in by_name.items()
        },
        "latency_ms": {name: latency(rows) for name, rows in by_name.items()},
        "cache": {
            "hit_rate": cache["reads"]["hit"] / cache["reads"].total() if cache_used else None,
            "clears_per_second": cache["writes"]["cleared"] / seconds if seconds else None,
            "read_results": dict(sorted(cache["reads"].items())),
            "write_results": dict(sorted(cache["writes"].items())),
        },
    }


async def main() -> None:
    args = parse_args()
    commit = os.environ.get("COMMIT")
    check_commit(args.label, commit)
    warmup, measure = (1, 3) if args.label == "TRIAL" else (WARMUP_SECONDS, MEASURE_SECONDS)
    k6_version = subprocess.run(["k6", "version"], check=True, capture_output=True, text=True)
    connections = args.workers * args.pool_size
    max_connections = await recreate_database(connections)
    clear_redis(os.environ["REDIS_URL"])

    engine = create_async_engine(DB_URL, isolation_level="AUTOCOMMIT", pool_size=1)
    async with engine.connect() as conn:
        if args.index == "off":
            await conn.execute(text(f"DROP INDEX {ONE_ACTIVE_INDEX}"))
        seeded = await seed(conn, args.users, args.seats)
        with tempfile.TemporaryDirectory() as tmp:
            seed_file = Path(tmp, "seed.json")
            seed_file.write_text(json.dumps(seeded))
            k6_output = Path(tmp, "k6.json")
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--no-access-log"]
                + ["--workers", str(args.workers)],
                env=os.environ
                | {
                    "BOOKING_STRATEGY": args.strategy,
                    "DB_POOL_SIZE": str(args.pool_size),
                    "SEAT_CACHE": args.seat_cache,
                },
            )
            try:
                await wait_until_warm(conn, server, connections)
                started_at = datetime.now(UTC)
                subprocess.run(
                    ["k6", "run", "--quiet", "--no-usage-report", "--out", f"json={k6_output}"]
                    + ["-e", f"SEED_FILE={seed_file}", "-e", f"BASE_URL={BASE_URL}"]
                    + ["-e", f"BOOKING_PERCENT={args.booking_percent}"]
                    + ["-e", f"WARMUP_SECONDS={warmup}"]
                    + ["-e", f"MEASURE_SECONDS={measure}"]
                    + [SCRIPTS[args.scenario]],
                    check=True,
                )
            finally:
                server.terminate()
                server.wait()
            responses = read_points(k6_output, "http_req_duration")
            cache_points = read_points(k6_output, "x_cache")
        database = await count_bookings(conn)
    await engine.dispose()

    settings = vars(args)
    label = settings.pop("label")
    if args.scenario == "seat-list":
        summary = summarize_seat_list(responses, cache_points, database)
        settings |= {
            "seat_cache_ttl_seconds": SEAT_CACHE_TTL.total_seconds(),
            "warmup_seconds": warmup,
            "measure_seconds": measure,
        }
        kind = f"seat-list-cache-{args.seat_cache}-b{args.booking_percent}"
    else:
        summary = summarize(responses, database, args.users)
        kind = f"{args.strategy}-index-{args.index}"
    result = {
        "label": label,
        "started_at": started_at.isoformat(),
        **summary,
        "settings": {
            **settings,
            "max_connections": max_connections,
            "commit": commit,
            "k6_version": k6_version.stdout.strip(),
        },
    }
    name = (
        f"{started_at:%Y%m%dT%H%M%SZ}-{kind}"
        f"-u{args.users}-s{args.seats}-w{args.workers}-p{args.pool_size}.json"
    )
    path = Path("results", label.lower(), name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(path.read_text(), f"Saved {path}", sep="")
    if not result["valid"]:
        raise SystemExit("INVALID RUN: " + ". ".join(result["problems"]))


if __name__ == "__main__":
    asyncio.run(main())
