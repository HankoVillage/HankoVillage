#!/usr/bin/env bash
# Paper A: time added by protocol P to one withdrawal, in the TEST environment only.
#
#   cd ~/hankovillage-sua && deploy/measure_withdrawal.sh            # 1,000 pairs
#   MEASURE_PAIRS=50 deploy/measure_withdrawal.sh                     # a short try first
#
# Uses the running test database and the hanko-test-* buckets (see backend/scripts/measure_withdrawal.py).
set -uo pipefail
[ "$(basename "$PWD")" = "hankovillage-sua" ] || { echo "STOP: run it in ~/hankovillage-sua (test environment only)"; exit 1; }
docker compose run --rm --no-deps -T --user "$(id -u):$(id -g)" -e PYTHONUNBUFFERED=1 -e MEASURE_PAIRS="${MEASURE_PAIRS:-1000}" \
  api python -m scripts.measure_withdrawal 2>&1 | grep -E '^(measure|with P|before P|added by P|answers|STOP|Traceback)|Error'
exit "${PIPESTATUS[0]}"
