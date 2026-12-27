#!/usr/bin/env bash
# One benchmark run. Example: ./bench.sh --users 200 --seats 10 --workers 4 --pool-size 10 --index off
set -euo pipefail
cd "$(dirname "$0")"
COMMIT=$(git rev-parse HEAD)
# New files count as dirty too. Result files do not, so several runs can follow one commit.
[ -z "$(git status --porcelain -- . ':!results')" ] || COMMIT+=-dirty
export COMMIT
# final.sh builds once and sets NO_BUILD, so all its runs use the same image.
BUILD=--build
[ -z "${NO_BUILD:-}" ] || BUILD=
exec docker compose --profile bench run --rm $BUILD bench "$@"
