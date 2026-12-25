import os
import subprocess
import sys

import pytest


@pytest.fixture
def bench(monkeypatch):
    url = os.environ["DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url.removesuffix("_test") + "_bench")
    from bench import run

    return run


def point(status, ms, time="2026-01-01T00:00:01.000000000Z", **tags):
    return {"value": ms, "time": time, "tags": {"status": status, **tags}}


GOOD = [point("201", 10.0), point("201", 30.0), point("409", 100.0)]
DATABASE = {"active_bookings": 2, "double_booked_seats": 1, "extra_bookings": 1}


def test_refuses_a_database_not_ending_in_bench():
    # Port 1 has no Postgres, so a broken guard cannot damage anything.
    env = {**os.environ, "DATABASE_URL": "postgresql+asyncpg://x:x@127.0.0.1:1/lastseat"}
    result = subprocess.run(
        [sys.executable, "-m", "bench.run"], env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "Refusing to run: database name 'lastseat'" in result.stderr


def test_refuses_more_connections_than_postgres_allows(bench):
    bench.check_connections(wanted=96, free=96)
    with pytest.raises(SystemExit, match="max_connections"):
        bench.check_connections(wanted=97, free=96)


def test_valid_run_splits_latency_by_status(bench):
    result = bench.summarize(GOOD, DATABASE, users=3)
    assert result["valid"] and result["problems"] == []
    assert result["responses_by_status"] == {"201": 2, "409": 1}
    assert result["latency_ms"]["201"] == {"count": 2, "p50": 20.0, "p95": 29.0}
    assert result["latency_ms"]["409"] == {"count": 1, "p50": 100.0, "p95": 100.0}
    assert result["latency_ms"]["all"]["p50"] == 30.0
    assert result["send_spread_ms"] == 90.0


@pytest.mark.parametrize(
    ("responses", "active", "users"),
    [
        (GOOD, 1, 3),  # a 201 without a booking
        (GOOD, 2, 4),  # a user that never sent a request
        ([*GOOD, point("500", 5.0)], 2, 4),
        ([*GOOD, point("0", 5.0, error_code="1050")], 2, 4),
    ],
)
def test_bad_runs_are_marked_invalid(bench, responses, active, users):
    result = bench.summarize(responses, {**DATABASE, "active_bookings": active}, users)
    assert not result["valid"] and result["problems"]
    assert result["errors"] == len(responses) - 3
