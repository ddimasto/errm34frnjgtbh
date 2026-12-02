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

# Выводы dry-run 2026-12-02 (см. ANALYSIS_DRYRUN_20261202.md):
#  TOP=14 распылял капитал. Spendable $80, одна двусторонняя пара ~$19.60,
#  значит одновременно можно держать 4.08 пары. При TOP=14 в среднем только
#  3.14 рынка реально котировались, а 52-69% времени в состоянии "quoting"
#  наград не приносили. Топ-4 дали бы +41% к наградам при том же риске.
TOP="${TOP:-4}"
#  MAX_DAYS=2 -> ни один рынок не разрешился за 5.6 ч (settled: []), и риск
#  удержания инвентаря до экспирации остался неизмеренным. Берём ближайшие.
MAX_DAYS="${MAX_DAYS:-1}"
MAX_CAPITAL="${MAX_CAPITAL:-24}"
DELTA="${DELTA:-1}"
#  Прогон 2026-12-02 дал settled: [] во всех окнах -- риск удержания инвентаря
#  до экспирации остался неизмеренным. Мягкое предпочтение рынкам, которые
#  разрешатся внутри окна (рынки не отбрасываются, только переупорядочиваются).
RESOLVE_WITHIN_H="${RESOLVE_WITHIN_H:-6}"

cd "$(dirname "$0")"
mkdir -p runs
echo "[run.sh] $(date -u +%FT%TZ) chunk=${CHUNK_H}h target=${TARGET_H}h out=${OUT}"

# shellcheck disable=SC2086
exec python3 -u -m pmarb.dryrun \
  --budget 100 --reserve 0.20 \
  --halt-hours 6 --min-quotable-hours 4 \
  --tick 30 --duration-hours "$CHUNK_H" --target-hours "$TARGET_H" \
  --repick-minutes 60 --summary-minutes 5 --reprice-ticks 3 \
  --tag weather --pool 60 --top "$TOP" --max-days "$MAX_DAYS" \
  --max-capital "$MAX_CAPITAL" --delta "$DELTA" --plan-rivals 3 \
  --resolve-within-hours "$RESOLVE_WITHIN_H" \
  --resume --out "$OUT" $EXTRA_ARGS
