# pmarb — Polymarket arbitrage & edge scanner

Read-only. No API keys, no wallet, no orders. Standard library only.

| module | purpose |
|---|---|
| `feed.py` | Gamma event pagination + batched CLOB order books, per-market fee schedule |
| `arb.py` | fee-aware, depth-aware detectors: binary complete set, negative-risk baskets, dominance pairs |
| `scan.py` | orchestration + independent second-snapshot verification |
| `insights.py` | maker rewards / spread capture / short-dated carry / arb watchlist |
| `report.py` | self-contained HTML console |
| `brief.py` | markdown trading brief |
| `serve.py` | live console on :8080, rescans every 4 minutes |
| `selftest.py` | unit tests proving the fee and depth math |

```bash
python3 -m pmarb.selftest
python3 -m pmarb.scan --pages 40 --verify-delay 5 --out live
python3 -m pmarb.insights
python3 -m pmarb.report
python3 -m pmarb.serve
```

### API notes learned the hard way
- Gamma `events` rejects `limit>50` with **406** and `offset>~2500` with **422**.
- `takerBaseFee: 1000` is a legacy field. The authoritative rate is `feeSchedule.rate`
  (0 / 0.01 / 0.05) with `fee = shares × rate × p × (1−p)`, taker only.
- Sports markets return **404** from `/book` for both `clobTokenIds` and `positionIds`;
  they are not on the public CLOB and are excluded.
- `POST /books` silently omits tokens it does not know — always count what came back.

## Rewards-aware planning (authoritative)

- `rewards.py` — pulls the real program config from `CLOB /rewards/markets/multi`.
  Two undocumented gotchas handled here: the pagination parameter is
  `next_cursor` (**not** `cursor`; the wrong name is silently ignored and the
  server keeps returning page 1), and the tag filter is `tag_slug` singular
  (the plural `tag_slugs` from the docs returns unrelated markets).
- `rivals.py` — the planner. Prices live books, computes exact `Q_min`, and
  reports income as a curve over the number of identical competitors instead of a
  snapshot share. Also emits poly-maker `markets.toml` / `strategy.toml`.

```bash
python3 -m pmarb.rivals --pool 80 --top 18 --budget 100 --plan-rivals 3 \
        --delta 1 --max-days 2 --halt-hours 6
```

`rplan.py` is superseded by `rivals.py` — kept only for its two-snapshot
ghost-filter pattern. Its snapshot-averaged share produced "122.8%/day", which is
what happens when you treat a momentary gap in the book as a forecast.
