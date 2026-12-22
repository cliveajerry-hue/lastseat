import os
import subprocess
import sys


def test_pytest_refuses_a_database_not_ending_in_test():
    # Port 1 has no Postgres, so a broken guard cannot damage anything.
    env = {**os.environ, "DATABASE_URL": "postgresql+asyncpg://x:x@127.0.0.1:1/lastseat"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_health.py"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Refusing to run" in result.stdout + result.stderr
