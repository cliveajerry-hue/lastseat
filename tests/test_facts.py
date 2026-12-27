import json
from pathlib import Path

import pytest

from bench import facts

FINAL = Path("results/final")
SETUPS = {setup for a, b, _ in facts.COMPARISONS for setup in (a, b)}


def flash_result(ms, valid=True):
    latency = {"count": 10, "p50": ms, "p95": ms * 2}
    return {
        "valid": valid,
        "problems": [] if valid else ["1 responses had status 500"],
        "double_booked_seats": 0,
        "extra_bookings": 0,
        "active_bookings": 10,
        "latency_ms": {"201": latency, "409": latency},
    }


def session(folder, runs):
    """Write a session from (setup, round, result). A result of None left no file."""
    lines = []
    for i, (setup, n, result) in enumerate(runs):
        file = folder / f"{i}.json"
        if result:
            file.write_text(json.dumps(result))
        lines.append(
            {"setup": setup, "round": n, "file": str(file) if result else None}
            | {"cpu_busy_percent": 16 if i == 0 else 15, "plugged_in": i != 0}
        )
    (folder / "session.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    return facts.build(folder)


def naive_and_locked(folder, naive_wins, ties=0):
    runs = []
    for n in range(1, 11):
        naive = 5.0 if n <= naive_wins else 20.0
        locked = naive if n > 10 - ties else 10.0
        runs += [("naive-index-on", n, flash_result(naive))]
        runs += [("locked-index-off", n, flash_result(locked))]
    return session(folder, runs)["comparisons"][2]["numbers"]["p50_201_ms"]


@pytest.mark.parametrize(
    ("naive_wins", "ties", "won", "verdict"),
    [
        (9, 0, (9, 1), "naive-index-on is faster"),
        (8, 0, (8, 2), "no clear difference"),
        (1, 0, (1, 9), "locked-index-off is faster"),
        (1, 1, (1, 8), "no clear difference"),
    ],
)
def test_faster_needs_nine_of_ten_rounds(tmp_path, naive_wins, ties, won, verdict):
    result = naive_and_locked(tmp_path, naive_wins, ties)
    assert tuple(result["rounds_won"].values()) == won
    assert result["verdict"] == verdict


def test_more_requests_per_second_wins():
    runs = {"on": {1: ("a", {"rps": 9})}, "off": {1: ("b", {"rps": 5})}}
    result = facts.compare(runs, "on", "off", {"requests_per_second": ("rps",)})
    assert result["numbers"]["requests_per_second"]["rounds_won"] == {"on": 1, "off": 0}
    assert result["sources"] == ["a", "b"]


def seat_list_result(reads_ms, bookings_ms, hit_rate, read_results):
    return {
        "valid": True,
        "problems": [],
        "requests_per_second": 100.0,
        "latency_ms": {
            "reads": {"p50": reads_ms, "p95": reads_ms * 2},
            "bookings": {"p50": bookings_ms, "p95": bookings_ms * 2},
        },
        "cache": {
            "hit_rate": hit_rate,
            "clears_per_second": 0.0,
            "read_results": read_results,
        },
    }


def test_seat_list_reports_the_cost_of_the_cache(tmp_path):
    runs = []
    for n in range(1, 11):
        reads = {"hit": 5, "miss": 5} | ({"error": 3} if n == 1 else {})
        runs += [("seat-list-cache-on-b5", n, seat_list_result(10.0, 40.0, 0.5, reads))]
        runs += [("seat-list-cache-off-b5", n, seat_list_result(20.0, 30.0, None, {"off": 9}))]
    result = session(tmp_path, runs)

    on, off = (result["setups"][f"seat-list-cache-{c}-b5"]["numbers"] for c in ("on", "off"))
    assert on["reads_skipping_cache_on_redis_error"]["by_round"] == [3] + [0] * 9
    assert "reads_skipping_cache_on_redis_error" not in off and "hit_rate" not in off
    assert (on["p50_bookings_ms"]["median"], on["p95_bookings_ms"]["median"]) == (40.0, 80.0)
    numbers = result["comparisons"][3]["numbers"]
    assert numbers["p50_reads_ms"]["verdict"] == "seat-list-cache-on-b5 is faster"
    for name in ("p50_bookings_ms", "p95_bookings_ms"):
        assert numbers[name]["verdict"] == "seat-list-cache-off-b5 is faster"


def test_median_min_max_and_a_rerun_in_place_of_an_invalid_run(tmp_path):
    result = session(
        tmp_path,
        [
            ("naive-index-on", 1, flash_result(999.0, valid=False)),
            ("naive-index-on", 2, flash_result(30.0)),
            ("naive-index-on", 3, None),
            ("naive-index-on", 4, flash_result(10.0)),
            ("naive-index-on", 1, flash_result(20.0)),
        ],
    )
    setup = result["setups"]["naive-index-on"]
    assert setup["rounds"] == [1, 2, 4]
    assert setup["sources"] == [str(tmp_path / f"{i}.json") for i in (4, 1, 3)]
    assert setup["numbers"]["p95_409_ms"] == {
        "median": 40.0,
        "min": 20.0,
        "max": 60.0,
        "by_round": [40.0, 60.0, 20.0],
    }
    assert [run["problems"] for run in result["session"]["invalid_runs"]] == [
        ["1 responses had status 500"],
        ["stopped without a result file"],
    ]
    assert result["session"]["runs"] == 5
    assert result["session"]["runs_started_while_busy"] == 1
    assert result["session"]["runs_not_plugged_in"] == 1


@pytest.mark.skipif(not FINAL.exists(), reason="the final session has not run yet")
def test_committed_facts_match_the_raw_files():
    assert json.loads(Path("results/facts.json").read_text()) == facts.build(FINAL)

    log = [json.loads(line) for line in (FINAL / "session.jsonl").read_text().splitlines()]
    planned = sorted((entry["setup"], entry["round"]) for entry in log if not entry["rerun"])
    assert planned == sorted((setup, n) for setup in SETUPS for n in range(1, 11))
    # Every raw file is in the log, so no run was left out.
    raw = {p.as_posix() for p in FINAL.glob("*.json")} - {"results/final/machine.json"}
    assert raw == {entry["file"] for entry in log if entry["file"]}
    results = [json.loads(Path(file).read_text()) for file in raw]
    assert {result["label"] for result in results} == {"FINAL"}
    commits = {result["settings"]["commit"] for result in results}
    assert len(commits) == 1 and not commits.pop().endswith("-dirty")
    for entry in log:
        assert entry["file"] is None or f"-{entry['setup']}-u" in entry["file"]
    assert "" not in json.loads((FINAL / "machine.json").read_text()).values()
