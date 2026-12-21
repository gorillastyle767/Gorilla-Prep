#!/usr/bin/env bash
# One scan cycle: weekly model backtest (if due), then the scanner.
# Outputs: data/dash/*.json (dashboard files), data/picks_log.csv (pick history).
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f data/model_params.json ] || [ -n "$(find data/model_params.json -mtime +6)" ] || [ "${1:-}" = "--backtest" ]; then
  python3 model.py backtest
fi
python3 scanner.py
python3 grade_parlays.py || echo "parlay grading failed (non-fatal)"
