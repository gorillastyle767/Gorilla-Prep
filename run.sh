#!/usr/bin/env bash
# One scan cycle: weekly model backtest (if due), then the scanner.
# Outputs: data/dash/*.json (dashboard files), data/picks_log.csv (pick history).
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f data/model_params.json ] || [ -n "$(find data/model_params.json -mtime +6)" ] || [ "${1:-}" = "--backtest" ]; then
  python3 model.py backtest
fi
# Player box scores for halftime props: add new games every run, refit the props model daily
python3 props.py collect || echo "props collect failed (non-fatal)"
if [ ! -f data/props_params.json ] || [ -n "$(find data/props_params.json -mmin +1200)" ]; then
  python3 props.py fit > /dev/null || echo "props fit failed (non-fatal)"
fi
python3 scanner.py
python3 grade_parlays.py || echo "parlay grading failed (non-fatal)"
python3 learn.py grade || echo "props leg grading failed (non-fatal)"
