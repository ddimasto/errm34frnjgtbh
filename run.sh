#!/usr/bin/env bash
# Chunked, resume-safe launcher for the pmarb dry-run (paper) session.
#
# Safe to invoke repeatedly: the first call starts a fresh session, every later
# call continues from {OUT}.state.json and appends to the same logs. The session
# stops itself once the CUMULATIVE elapsed time reaches TARGET_H, so a host with
# a per-job time cap (GitHub Actions: 6h) can still deliver a full 12h session.
#
# Env overrides: CHUNK_H, TARGET_H, OUT, EXTRA_ARGS
set -euo pipefail

CHUNK_H="${CHUNK_H:-5.6}"     # per-job cap; GitHub Actions kills a job at 6h
TARGET_H="${TARGET_H:-11.2}"  # cumulative session length across chunks
OUT="${OUT:-runs/dryrun}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

cd "$(dirname "$0")"
mkdir -p runs
echo "[run.sh] $(date -u +%FT%TZ) chunk=${CHUNK_H}h target=${TARGET_H}h out=${OUT}"

# shellcheck disable=SC2086
exec python3 -u -m pmarb.dryrun \
  --budget 100 --reserve 0.20 --delta 1 \
  --halt-hours 6 --min-quotable-hours 4 \
  --tick 30 --duration-hours "$CHUNK_H" --target-hours "$TARGET_H" \
  --repick-minutes 60 --summary-minutes 5 --reprice-ticks 3 \
  --tag weather --pool 60 --top 14 --max-days 2 --max-capital 24 --plan-rivals 3 \
  --resume --out "$OUT" $EXTRA_ARGS
