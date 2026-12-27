"""Turn the raw files of the final session into facts.json. ./final.sh runs this at the end.

Every fact lists the files it comes from, one per round and in round order.
The rules are in docs/benchmark-plan.md.
"""

import json
import sys
from pathlib import Path
from statistics import median

WINS_NEEDED = 9
MAX_BUSY = 15  # the same limit as in final.sh

LATENCY_201_409 = {
    f"{q}_{status}_ms": ("latency_ms", status, q)
    for status in ("201", "409")
    for q in ("p50", "p95")
}
FLASH_SALE = {
    "double_booked_seats": ("double_booked_seats",),
    "extra_bookings": ("extra_bookings",),
    "successful_bookings": ("active_bookings",),
    **LATENCY_201_409,
}
SEAT_LIST_SPEED = {
    "p50_reads_ms": ("latency_ms", "reads", "p50"),
    "p95_reads_ms": ("latency_ms", "reads", "p95"),
    "p50_bookings_ms": ("latency_ms", "bookings", "p50"),
    "p95_bookings_ms": ("latency_ms", "bookings", "p95"),
    "requests_per_second": ("requests_per_second",),
}
REDIS_ERRORS = ("cache", "read_results", "error")
SEAT_LIST = {
    **SEAT_LIST_SPEED,
    "hit_rate": ("cache", "hit_rate"),
    "reads_skipping_cache_on_redis_error": REDIS_ERRORS,
    "clears_per_second": ("cache", "clears_per_second"),
}
COMPARISONS = [
    ("naive-index-off", "naive-index-on", LATENCY_201_409),
    ("naive-index-off", "locked-index-off", LATENCY_201_409),
    ("naive-index-on", "locked-index-off", LATENCY_201_409),
    ("seat-list-cache-on-b5", "seat-list-cache-off-b5", SEAT_LIST_SPEED),
    ("seat-list-cache-on-b1", "seat-list-cache-off-b1", SEAT_LIST_SPEED),
]


def read(result: dict, path: tuple[str, ...]) -> float | None:
    if path == REDIS_ERRORS:  # the raw files leave out a kind of read that never happened
        reads = result["cache"]["read_results"]
        return None if "off" in reads else reads.get("error", 0)
    for key in path:
        result = result[key]
    return result


def describe(rounds: dict[int, tuple[str, dict]], metrics: dict) -> dict:
    numbers = {}
    for name, path in metrics.items():
        values = [read(result, path) for _, result in rounds.values()]
        if set(values) == {None}:  # hit rate and Redis errors do not exist with the cache off
            continue
        numbers[name] = {
            "median": median(values),
            "min": min(values),
            "max": max(values),
            "by_round": values,
        }
    return {
        "rounds": list(rounds),
        "sources": [file for file, _ in rounds.values()],
        "numbers": numbers,
    }


def compare(runs: dict, a: str, b: str, metrics: dict) -> dict:
    shared = [n for n in runs.get(a, {}) if n in runs.get(b, {})]
    numbers = {}
    for name, path in metrics.items():
        wins = {a: 0, b: 0}
        for n in shared:
            value_a, value_b = read(runs[a][n][1], path), read(runs[b][n][1], path)
            if value_a == value_b:  # a tie is a win for neither
                continue
            a_wins = (value_a > value_b) == (name == "requests_per_second")
            wins[a if a_wins else b] += 1
        faster = [setup for setup, count in wins.items() if count >= WINS_NEEDED]
        numbers[name] = {
            "rounds_won": wins,
            "verdict": f"{faster[0]} is faster" if faster else "no clear difference",
        }
    return {
        "setups": [a, b],
        "sources": [runs[setup][n][0] for n in shared for setup in (a, b)],
        "numbers": numbers,
    }


def build(folder: Path) -> dict:
    log_file = folder / "session.jsonl"
    log = [json.loads(line) for line in log_file.read_text().splitlines()]
    runs: dict[str, dict[int, tuple[str, dict]]] = {}
    invalid = []
    for entry in log:
        file = entry["file"]
        result = json.loads(Path(file).read_text()) if file else None
        if result and result["valid"]:
            # A rerun fills the round of the invalid run that it repeats.
            runs.setdefault(entry["setup"], {})[entry["round"]] = (file, result)
        else:
            problems = result["problems"] if result else ["stopped without a result file"]
            invalid.append({**entry, "problems": problems})
    runs = {setup: dict(sorted(rounds.items())) for setup, rounds in runs.items()}
    return {
        "session": {
            "sources": [log_file.as_posix()],
            "runs": len(log),
            "invalid_runs": invalid,
            "runs_started_while_busy": sum(
                (entry["cpu_busy_percent"] or 0) > MAX_BUSY for entry in log
            ),
            "runs_not_plugged_in": sum(not entry["plugged_in"] for entry in log),
        },
        "setups": {
            setup: describe(rounds, SEAT_LIST if setup.startswith("seat-list") else FLASH_SALE)
            for setup, rounds in runs.items()
        },
        "comparisons": [compare(runs, *comparison) for comparison in COMPARISONS],
    }


if __name__ == "__main__":
    folder, output = map(Path, sys.argv[1:])
    output.write_text(json.dumps(build(folder), indent=2) + "\n")
    print(f"Wrote {output}")
