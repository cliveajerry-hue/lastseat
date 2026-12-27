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


def test_only_a_final_run_needs_a_clean_commit(bench):
    bench.check_commit("DEV", "abc-dirty")
    bench.check_commit("FINAL", "abc")
    with pytest.raises(SystemExit, match="clean commit"):
        bench.check_commit("FINAL", "abc-dirty")
    with pytest.raises(SystemExit, match="COMMIT is not set"):
        bench.check_commit("DEV", None)


@pytest.mark.parametrize(
    ("argv", "label"), [([], "DEV"), (["--final"], "FINAL"), (["--trial"], "TRIAL")]
)
def test_label_options(bench, monkeypatch, argv, label):
    monkeypatch.setattr(sys, "argv", ["bench", *argv])
    assert bench.parse_args().label == label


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


def seat_list_run(*extra, scenario="measure"):
    """Two reads and one booking that is cancelled, plus any extra (name, status, X-Cache)."""
    calls = [
        ("reads", "200", "miss"),
        ("reads", "200", "hit"),
        ("bookings", "201", "cleared"),
        ("cancels", "204", "cleared"),
        *extra,
    ]
    responses = [
        point(status, 500.0, time=f"2026-01-01T00:00:0{i}Z", name=name, scenario=scenario)
        for i, (name, status, _) in enumerate(calls, start=1)
    ]
    cache = [
        {"tags": {"name": name, "result": result, "scenario": scenario}}
        for name, _, result in calls
    ]
    return responses, cache


def seat_list_database(active):
    return {"active_bookings": active, "double_booked_seats": 0, "extra_bookings": 0}


def test_seat_list_run_reports_each_kind_and_leaves_out_the_warmup(bench):
    warmup, warmup_cache = seat_list_run(("reads", "200", "hit"), scenario="warmup")
    measured, cache = seat_list_run(("bookings", "409", "none"))
    result = bench.summarize_seat_list(
        warmup + measured, warmup_cache + cache, seat_list_database(active=0)
    )
    assert result["valid"] and result["errors"] == 0
    assert result["whole_run_booked"] == result["whole_run_cancelled"] == 2
    assert result["requests"] == 5
    assert result["measured_seconds"] == 4.5  # sent at 0.5 s, last one ended at 5 s
    assert result["requests_per_second"] == pytest.approx(5 / 4.5)
    assert result["responses_by_status"]["bookings"] == {"201": 1, "409": 1}
    assert result["latency_ms"]["reads"] == {"count": 2, "p50": 500.0, "p95": 500.0}
    assert result["cache"]["hit_rate"] == 0.5
    assert result["cache"]["clears_per_second"] == pytest.approx(2 / 4.5)


@pytest.mark.parametrize(
    ("extra", "active", "errors"),
    [
        ([], 1, 0),  # a booking in the database that no response explains
        ([("bookings", "201", "cleared")], 0, 0),  # a 201 without a booking
        ([("reads", "500", "none")], 0, 1),
        ([("bookings", "0", "none")], 0, 1),
        ([("cancels", "409", "none")], 0, 1),
    ],
)
def test_bad_seat_list_runs_are_marked_invalid(bench, extra, active, errors):
    result = bench.summarize_seat_list(*seat_list_run(*extra), seat_list_database(active))
    assert not result["valid"] and result["problems"]
    assert result["errors"] == errors


def test_an_error_in_the_warmup_makes_the_run_invalid(bench):
    warmup, warmup_cache = seat_list_run(("reads", "500", "none"), scenario="warmup")
    measured, cache = seat_list_run()
    result = bench.summarize_seat_list(
        warmup + measured, warmup_cache + cache, seat_list_database(active=0)
    )
    assert not result["valid"] and result["errors"] == 1


@pytest.mark.parametrize(
    ("argv", "cache", "percent"),
    [
        ([], "off", None),
        (["--scenario", "seat-list"], "off", 5),
        (["--scenario", "seat-list", "--cache", "on", "--booking-percent", "1"], "on", 1),
    ],
)
def test_cache_and_mix_options(bench, monkeypatch, argv, cache, percent):
    monkeypatch.setattr(sys, "argv", ["bench", *argv])
    args = bench.parse_args()
    assert (args.seat_cache, args.booking_percent) == (cache, percent)


@pytest.mark.parametrize(
    "argv",
    [
        ["--cache", "on"],  # the flash sale always runs with the cache off
        ["--booking-percent", "5"],
        ["--scenario", "seat-list", "--booking-percent", "0"],
        ["--scenario", "seat-list", "--booking-percent", "100"],
    ],
)
def test_refuses_options_that_do_not_fit_the_scenario(bench, monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["bench", *argv])
    with pytest.raises(SystemExit):
        bench.parse_args()
