#!/usr/bin/env bash
# Every run of the inversion benchmark on this machine: three runs at the headline worker
# count, then one run at each other worker count of the sweep. Each run writes its own folder
# under results/<cpu>/. A pause between runs lets a laptop cool down, so each run starts from
# the same temperature.
#
# Usage:   ./run_all.sh <python> <headline workers> <sweep workers...>
# Example: ./run_all.sh ~/venvs/benchmark/bin/python 12 1 2 4 8 16
set -euo pipefail

PY=$1
HEADLINE=$2
shift 2
HERE=$(cd "$(dirname "$0")" && pwd)
PAUSE=60          # seconds between runs

# The headline count, three times: the page shows the median run and the spread
for i in 1 2 3; do
    "$PY" -u "$HERE/run.py" --n-cpu "$HEADLINE"
    sleep "$PAUSE"
done

# The sweep; the headline count is already covered by the three runs above
for n in "$@"; do
    if [ "$n" != "$HEADLINE" ]; then
        "$PY" -u "$HERE/run.py" --n-cpu "$n"
        sleep "$PAUSE"
    fi
done
