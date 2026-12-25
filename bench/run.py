"""Race many users for a few seats, count double bookings with SQL and save a JSON result.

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

DB_URL = make_url(os.environ["DATABASE_URL"])
# Runs on import, before anything can touch a database. This command drops it.
if not (DB_URL.database or "").endswith("_bench"):
    raise SystemExit(f"Refusing to run: database name {DB_URL.database!r} does not end in _bench")

BASE_URL = "http://127.0.0.1:8000"
K6_TIMEOUT_CODE = "1050"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="./bench.sh", description=__doc__)
    parser.add_argument("--users", type=int, default=200, help="each sends one booking")
    parser.add_argument("--seats", type=int, default=10, help="users are spread evenly over them")
    parser.add_argument("--workers", type=int, default=4, help="uvicorn workers")
    parser.add_argument("--pool-size", type=int, default=10, help="connections per worker")
    parser.add_argument("--strategy", choices=sorted(STRATEGIES), default="naive")
    parser.add_argument("--index", choices=["on", "off"], default="off", help="unique index")
    args = parser.parse_args()
    if min(args.users, args.seats, args.workers, args.pool_size) < 1:
        parser.error("users, seats, workers and pool size must be at least 1")
    return args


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


async def seed(conn: AsyncConnection, users: int, seats: int) -> list[dict]:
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
    return [
        {"token": make_access_token(user_id, secret), "seat_id": seat_ids[i % seats]}
        for i, user_id in enumerate(user_ids)
    ]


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


def read_responses(k6_output: Path) -> list[dict]:
    points = []
    for line in k6_output.read_text().splitlines():
        point = json.loads(line)
        if point["type"] == "Point" and point["metric"] == "http_req_duration":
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


def summarize(responses: list[dict], database: dict, users: int) -> dict:
    """Turn k6 http_req_duration points and SQL counts into one result."""
    statuses = Counter(r["tags"]["status"] for r in responses)
    timeouts = sum(r["tags"].get("error_code") == K6_TIMEOUT_CODE for r in responses)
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
    # k6 stamps each point when the request ends, so take off the duration to get the send time.
    sent = [
        datetime.fromisoformat(r["time"]) - timedelta(milliseconds=r["value"]) for r in responses
    ]
    return {
        "valid": not problems,
        "problems": problems,
        **database,
        "requests": len(responses),
        "responses_by_status": dict(sorted(statuses.items())),
        "errors": sum(n for status, n in statuses.items() if status not in ("201", "409")),
        "timeouts": timeouts,
        "latency_ms": {
            "all": latency(responses),
            "201": latency([r for r in responses if r["tags"]["status"] == "201"]),
            "409": latency([r for r in responses if r["tags"]["status"] == "409"]),
        },
        "send_spread_ms": (max(sent) - min(sent)) / timedelta(milliseconds=1) if sent else None,
    }


async def main() -> None:
    args = parse_args()
    commit = os.environ.get("COMMIT")
    if not commit:
        raise SystemExit("COMMIT is not set. Run ./bench.sh instead.")
    k6_version = subprocess.run(["k6", "version"], check=True, capture_output=True, text=True)
    connections = args.workers * args.pool_size
    max_connections = await recreate_database(connections)

    engine = create_async_engine(DB_URL, isolation_level="AUTOCOMMIT", pool_size=1)
    async with engine.connect() as conn:
        if args.index == "off":
            await conn.execute(text(f"DROP INDEX {ONE_ACTIVE_INDEX}"))
        users = await seed(conn, args.users, args.seats)
        with tempfile.TemporaryDirectory() as tmp:
            users_file = Path(tmp, "users.json")
            users_file.write_text(json.dumps(users))
            k6_output = Path(tmp, "k6.json")
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--no-access-log"]
                + ["--workers", str(args.workers)],
                env=os.environ
                | {"BOOKING_STRATEGY": args.strategy, "DB_POOL_SIZE": str(args.pool_size)},
            )
            try:
                await wait_until_warm(conn, server, connections)
                started_at = datetime.now(UTC)
                subprocess.run(
                    ["k6", "run", "--quiet", "--no-usage-report", "--out", f"json={k6_output}"]
                    + ["-e", f"USERS_FILE={users_file}", "-e", f"BASE_URL={BASE_URL}"]
                    + ["bench/book.js"],
                    check=True,
                )
            finally:
                server.terminate()
                server.wait()
            responses = read_responses(k6_output)
        database = await count_bookings(conn)
    await engine.dispose()

    result = {
        "label": "DEV",
        "started_at": started_at.isoformat(),
        **summarize(responses, database, args.users),
        "settings": {
            **vars(args),
            "max_connections": max_connections,
            "commit": commit,
            "k6_version": k6_version.stdout.strip(),
        },
    }
    name = (
        f"{started_at:%Y%m%dT%H%M%SZ}-{args.strategy}-index-{args.index}"
        f"-u{args.users}-s{args.seats}-w{args.workers}-p{args.pool_size}.json"
    )
    path = Path("results/dev", name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(path.read_text(), f"Saved {path}", sep="")
    if not result["valid"]:
        raise SystemExit("INVALID RUN: " + ". ".join(result["problems"]))


if __name__ == "__main__":
    asyncio.run(main())
