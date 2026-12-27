#!/usr/bin/env bash
# The whole final session, one run at a time. The rules are in docs/benchmark-plan.md.
# ./final.sh --trial does one short round with a throwaway label, to prove the command works.
set -euo pipefail
cd "$(dirname "$0")"

LABEL=final ROUNDS=10 FACTS=results/facts.json
if [ "${1:-}" = --trial ]; then
  LABEL=trial ROUNDS=1 FACTS=results/trial/facts.json
elif [ $# -gt 0 ]; then
  echo "Usage: ./final.sh [--trial]" >&2
  exit 2
fi
OUT=results/$LABEL
MAX_BUSY=15  # percent of the whole laptop
MAX_WAIT=120 # seconds

FLASH="--users 200 --seats 10 --workers 4 --pool-size 20"
LIST="--scenario seat-list --users 50 --seats 500 --workers 4 --pool-size 10 --strategy locked --index on"
declare -A ARGS=(
  [naive-index-off]="$FLASH --strategy naive --index off"
  [naive-index-on]="$FLASH --strategy naive --index on"
  [locked-index-off]="$FLASH --strategy locked --index off"
  [seat-list-cache-on-b5]="$LIST --cache on --booking-percent 5"
  [seat-list-cache-on-b1]="$LIST --cache on --booking-percent 1"
  [seat-list-cache-off-b5]="$LIST --cache off --booking-percent 5"
  [seat-list-cache-off-b1]="$LIST --cache off --booking-percent 1"
)

# WSL only sees its own load, so ask Windows. Prints: CPU busy percent, plugged in, battery percent.
host_state() {
  powershell.exe -NoProfile -Command "Add-Type -AssemblyName System.Windows.Forms
    \$cpu = '\\Hyper-V Hypervisor Logical Processor(_Total)\\% Total Run Time'
    \$busy = (Get-Counter \$cpu -SampleInterval 2).CounterSamples[0].CookedValue
    \$power = [System.Windows.Forms.SystemInformation]::PowerStatus
    \$plugged = (\$power.PowerLineStatus -eq 'Online').ToString().ToLower()
    '{0:0} {1} {2:0}' -f \$busy, \$plugged, (100 * \$power.BatteryLifePercent)" </dev/null | tr -d '\r'
}

write_machine() {
  local plugged battery windows
  read -r _ plugged battery < <(host_state)
  windows=$(wsl.exe --version | iconv -f UTF-16LE -t UTF-8 | tr -d '\r')
  cat >"$OUT/machine.json" <<JSON
{
  "recorded_at": "$(date -u +%FT%TZ)",
  "plugged_in": $plugged,
  "battery_percent": $battery,
  "power_plan": "$(powercfg.exe /getactivescheme | sed -n 's/.*(\(.*\)).*/\1/p')",
  "cpu": "$(lscpu | sed -n 's/^Model name: *//p')",
  "cpus_in_wsl": $(nproc),
  "windows_memory_bytes": $(powershell.exe -NoProfile -Command "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory" </dev/null | tr -d '\r'),
  "wsl_memory_kib": $(awk '/^MemTotal/ {print $2}' /proc/meminfo),
  "windows": "$(sed -n 's/^Windows version: //p' <<<"$windows")",
  "wsl": "$(sed -n 's/^WSL version: //p' <<<"$windows")",
  "linux_kernel": "$(uname -r)",
  "docker": "$(docker version --format '{{.Server.Version}}')",
  "docker_compose": "$(docker compose version --short)",
  "postgres": "$(docker compose exec -T postgres postgres --version </dev/null)",
  "redis": "$(docker compose exec -T redis redis-server --version </dev/null)",
  "postgres_image": "$(docker image inspect -f '{{.Id}}' postgres:17)",
  "redis_image": "$(docker image inspect -f '{{.Id}}' redis:7)",
  "bench_image": "$(docker image inspect -f '{{.Id}}' lastseat-bench)",
  "running_containers": "$(docker ps --format '{{.Names}}' | sort | xargs)"
}
JSON
}

order=0
failed=()
run() { # round, setup, rerun
  local start=$SECONDS waited busy plugged battery output file code=0
  while :; do
    busy='' plugged='' battery=''
    read -r busy plugged battery < <(host_state) || true
    ((${busy:-0} > MAX_BUSY && SECONDS - start < MAX_WAIT)) || break
    sleep 5
  done
  waited=$((SECONDS - start))
  order=$((order + 1))
  echo "=== run $order, round $1, $2, CPU ${busy:-unknown}% busy"
  # shellcheck disable=SC2086
  output=$(NO_BUILD=1 ./bench.sh "--$LABEL" ${ARGS[$2]} </dev/null 2>&1 | tee >(cat >&2)) || code=$?
  file=$(sed -n 's/^Saved //p' <<<"$output")
  printf '{"order": %d, "round": %d, "setup": "%s", "rerun": %s, "cpu_busy_percent": %s, "idle_check_seconds": %d, "plugged_in": %s, "battery_percent": %s, "exit_code": %d, "file": %s}\n' \
    "$order" "$1" "$2" "$3" "${busy:-null}" "$waited" "${plugged:-null}" "${battery:-null}" \
    "$code" "$([ -n "$file" ] && echo "\"$file\"" || echo null)" >>"$OUT/session.jsonl"
  # Invalid runs, and runs that stopped without a result, get one more try at the end.
  [ "$code" = 0 ] || [ "$3" = true ] || failed+=("$1 $2")
}

rounds() { # setups. Each round starts one setup later than the round before.
  local round i
  for ((round = 1; round <= ROUNDS; round++)); do
    for ((i = 0; i < $#; i++)); do
      local at=$(((i + round - 1) % $# + 1))
      run "$round" "${!at}" false
    done
  done
}

if [ "$LABEL" = final ] && [ -n "$(git status --porcelain -- . ':!results')" ]; then
  echo "Refusing to run: the final session needs a clean commit" >&2
  exit 1
fi
if [ -e "$OUT" ]; then
  echo "Refusing to run: $OUT already exists, and the session runs only once" >&2
  exit 1
fi

docker compose --profile bench build bench
docker compose stop app
docker compose up -d --wait postgres redis
mkdir -p "$OUT"
write_machine

rounds naive-index-off naive-index-on locked-index-off
rounds seat-list-cache-on-b5 seat-list-cache-on-b1 seat-list-cache-off-b5 seat-list-cache-off-b1
for again in ${failed[@]+"${failed[@]}"}; do
  # shellcheck disable=SC2086
  run $again true
done

docker compose --profile bench run --rm --no-deps --entrypoint python bench -m bench.facts "$OUT" "$FACTS"
echo "Session finished: $order runs, ${#failed[@]} invalid or without a result"
