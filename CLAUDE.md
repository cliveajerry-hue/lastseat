# Engineering rules for LastSeat

## How to run things

Run every command from WSL Ubuntu in /mnt/c/Users/clive/lastseat.

- Start the stack: `docker compose up -d --build`
- Check health: `curl -s localhost:8000/health`
- Run ruff, migrations and tests: `docker compose --profile test run --rm --build test`
- Run one benchmark: `./bench.sh --users 200 --seats 10 --workers 4 --pool-size 10 --strategy naive --index off`. Commit first, or the result is marked -dirty.
- Compare the seat list cache: `./bench.sh --scenario seat-list --users 50 --seats 500 --strategy locked --index on --booking-percent 5 --cache on`, then the same with `--cache off`
- Run the whole final session: `./final.sh`. It needs a clean commit and runs once. `./final.sh --trial` is a short test of it with a throwaway label. The rules are in docs/benchmark-plan.md.
- Stop the stack: `docker compose down`
- Wipe the database and Redis data: `docker compose down -v`
- New migration: `docker compose --profile test run --rm --build -v ./migrations:/code/migrations test alembic revision -m "message"`

Python is 3.12 everywhere. That covers the Dockerfile, CI and local tests. Dependencies are pinned in requirements.txt and requirements-dev.txt.

Code is copied into the Docker image. Never bind mount the project folder from /mnt/c for a measured run, because slow file reads could change the numbers. Postgres and Redis data live in Docker volumes.

## Git

- Every commit is authored by Clive Jerry <cliveajerry@gmail.com>
- No Claude co-author lines or AI attribution in commits

## Results

- Every number you report must come from a committed results file
- Never invent, estimate or round up a result that was not measured
- If a run has not finished, say so

## Writing

- Use plain language in all docs
- No em dashes and no semicolons in docs

## Sessions

- One phase per session. Stop when the phase is done.
- End every reply with DONE, STILL RUNNING or PAUSED, plus what the user should send back
