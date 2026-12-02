"""Targeted tests for the fixes made after the 2026-12-02 dry-run analysis.

Run:  python3 -m pmarb.test_dryrun_fixes     (from the parent directory of pmarb/)

These exercise paths a short smoke test never reaches: a one-legged market that
must be repaired with single-leg capital, and the honesty of the reward
counterfactual and the markout queue bracket.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import tempfile
import time

from . import dryrun as dr

TICK = 0.01


def _args(**over):
    """A DryRun args namespace with the production defaults."""
    base = dict(budget=100.0, reserve=0.20, delta=1.0, halt_hours=6.0,
                min_quotable_hours=4.0, tick=30.0, duration_hours=0.01,
                target_hours=None, repick_minutes=0.0, summary_minutes=1e9,
                reprice_ticks=3, tag="weather", pool=60, top=4, max_days=1.0,
                max_capital=24.0, plan_rivals=3, price_improve=False,
                allow_merge=False, out=None, state=None, resume=False,
                heartbeat=False, resolve_within_hours=None)
    base.update(over)
    return argparse.Namespace(**base)


def _runner(cash, **over):
    """Build a DryRun without touching the network (bypasses __init__)."""
    r = dr.DryRun.__new__(dr.DryRun)
    r.a = _args(**over)
    tmp = tempfile.mkdtemp(prefix="pmarb_test_")
    r.log_path = os.path.join(tmp, "t.jsonl")
    r.sum_path = os.path.join(tmp, "t.summary.json")
    r.prog_path = os.path.join(tmp, "t.progress.jsonl")
    r.rep_path = os.path.join(tmp, "t.report.md")
    r.state_path = os.path.join(tmp, "t.state.json")
    r.markets = {}
    r.cash = cash
    r.reserve = r.a.budget * r.a.reserve
    r.start = r.chunk_start = time.time()
    r.ticks = 0
    r.stopped = False
    r.resumed_from = None
    r.stop_reason = None
    r.errors = collections.Counter()
    r.forgone_merge = 0.0
    r.touch_skipped = 0
    return r


def _market(slug="test-market", pool=200.0, min_size=20.0, band=4.5):
    row = {"slug": slug, "condition_id": "0x" + "11" * 32, "pool": pool,
           "min_size": min_size, "band_c": band, "end_date": None,
           "tokens": [{"outcome": "Yes", "token_id": "1"},
                      {"outcome": "No", "token_id": "2"}],
           "event_slug": slug}
    return dr.Market(row, row)


def _book(bid, ask):
    return {"bids": [[bid, 500.0]], "asks": [[ask, 500.0]],
            "tick": TICK, "mid": (bid + ask) / 2}


def _events(path):
    if not os.path.exists(path):
        return []
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


# ── test 1: one-legged market is repaired with single-leg capital ─────────
def test_pair_repair_needs_only_one_leg():
    # mid 0.50, delta 1c -> both legs at 0.49. One leg already resting.
    # Full pair would cost 0.49*20*2 = $19.60; a single leg costs $9.80.
    # Cash is set so that ONLY the single leg is affordable.
    m = _market()
    m.yes_bid = (0.49, 20.0, time.time())   # YES leg present
    m.no_bid = None                          # NO leg filled away
    m.min_ask_n = None

    r = _runner(cash=20.0 + 9.90)            # reserve $20 + $9.90 spendable
    r.markets[m.slug] = m
    # available = cash - reserve - locked(0.49*20 = 9.80) = 29.90-20-9.80 = 0.10
    # The old code demanded a further 19.60-9.80 = 9.80 net -> blocked.
    # Correct behaviour: replacing nothing and adding the NO leg needs 9.80,
    # so give exactly enough for that and no more.
    r.cash = 20.0 + 9.80 + 9.80              # reserve + existing leg + new leg

    before = r.available
    r._maybe_quote(m, 0.50, TICK, 0.01, _book(0.49, 0.51), _book(0.49, 0.51))

    assert m.no_bid is not None, \
        f"NO leg was not restored (available before={before:.2f})"
    assert m.yes_bid is not None, "YES leg should have been left alone"
    ev = [e for e in _events(r.log_path) if e["event"] == "quote"]
    assert ev and ev[-1]["legs"] == "n", \
        f"expected a single-leg 'n' repost, got {ev[-1] if ev else None}"
    assert ev[-1]["pair_complete"] is True, "pair should be complete after repair"
    assert not [e for e in _events(r.log_path) if e["event"] == "capital_short"], \
        "capital_short must not fire when a single leg is affordable"
    return f"pair repaired with legs='n', net_capital=${ev[-1]['net_capital']:.2f}"


def test_pair_repair_blocked_when_even_one_leg_unaffordable():
    m = _market()
    m.yes_bid = (0.49, 20.0, time.time())
    m.no_bid = None
    r = _runner(cash=20.0 + 9.80)            # only the existing leg is funded
    r.markets[m.slug] = m
    r._maybe_quote(m, 0.50, TICK, 0.01, _book(0.49, 0.51), _book(0.49, 0.51))
    assert m.no_bid is None, "must NOT post a leg it cannot fund"
    ev = [e for e in _events(r.log_path) if e["event"] == "capital_short"]
    assert ev and ev[-1]["pair_was_broken"] is True
    assert m.capital_blocked is True
    return f"correctly blocked, need=${ev[-1]['need']:.2f} avail=${r.available:.2f}"


# ── test 2: patch-B counterfactual only counts real quoting time ──────────
def test_patchb_counterfactual_ignores_idle_samples():
    m = _market(pool=240.0)
    # 10 samples: only 2 with a qualifying quote. A buggy version would average
    # share_delta over all 10 and report ~5x too much.
    t0 = time.time()
    for i in range(10):
        live = i in (3, 7)
        m.samples.append({"ts": t0 + i * 30, "mid": 0.5,
                          "share": 0.10 if live else 0.0,
                          "share_delta": 0.20, "quotable": live,
                          "spread_c": 2.0, "state": "quoting" if live else "capital_blocked"})
    r = _runner(cash=100.0)
    r.markets[m.slug] = m
    s = r.stats()
    dt = r.a.tick / 86400.0
    expect_act = 240.0 * 0.10 * dt * 2
    expect_b = 240.0 * 0.20 * dt * 2          # only the 2 live samples
    # stats() округляет до 4 знаков, поэтому допуск 1e-4, а не 1e-6
    assert abs(s["est_reward_usdc_e"] - expect_act) < 1e-4, s["est_reward_usdc_e"]
    assert abs(s["est_reward_patch_b_same_coverage"] - expect_b) < 1e-4, \
        f"counterfactual {s['est_reward_patch_b_same_coverage']} != {expect_b}"
    assert abs(s["quoting_coverage_pct"] - 20.0) < 1e-9
    return (f"actual ${expect_act:.5f}, patchB ${expect_b:.5f}, coverage 20% "
            f"(buggy version would have said ${240.0*0.20*dt*10:.5f})")


# ── test 3: markout bracket separates front-of-queue from optimistic fills ─
def test_markout_queue_bracket():
    m = _market()
    m.fills = [
        {"side": "buy", "leg": "YES", "price": 0.49, "size": 20.0, "ts": time.time(),
         "mid_at_fill": 0.5, "rested_s": 10, "queue_ahead": 1.0, "markout_5m": -2.0,
         "slug": m.slug},
        {"side": "buy", "leg": "YES", "price": 0.49, "size": 20.0, "ts": time.time(),
         "mid_at_fill": 0.5, "rested_s": 10, "queue_ahead": 52.0, "markout_5m": 4.0,
         "slug": m.slug},
    ]
    r = _runner(cash=100.0)
    r.markets[m.slug] = m
    s = r.stats()
    assert s["fills"] == 2
    assert s["fills_front_of_queue"] == 1 and s["fills_behind_queue"] == 1
    # median over ALL fills is optimistic (+1.0); front-only shows the truth (-2.0)
    assert s["markout_median_c"] == 1.0, f"true median of [-2,4] must be 1.0, got {s['markout_median_c']}"
    assert s["markout_median_c_front_only"] == -2.0, s["markout_median_c_front_only"]
    return (f"all-fills median {s['markout_median_c']:+.1f}c vs "
            f"front-of-queue {s['markout_median_c_front_only']:+.1f}c")


# ── test 4: trapped merge capital is reported as a share of budget ────────
def test_trapped_merge_metric():
    m = _market()
    m.inv_y = m.inv_n = 20.0
    r = _runner(cash=100.0)
    r.markets[m.slug] = m
    s = r.stats()
    assert s["matched_pairs_unmerged"] == 20.0
    assert s["forgone_merge_usd"] == 20.0
    assert s["trapped_merge_pct_of_budget"] == 20.0
    return f"20 matched pairs = ${s['forgone_merge_usd']:.2f} = {s['trapped_merge_pct_of_budget']}% of budget"


# ── test 5: resolution preference reorders but never drops ────────────────
def test_resolution_preference_is_soft():
    r = _runner(cash=100.0, resolve_within_hours=6.0)
    rows = [{"slug": "far-30h", "hours_to_end": 30.0},
            {"slug": "near-3h", "hours_to_end": 3.0},
            {"slug": "far-12h", "hours_to_end": 12.0},
            {"slug": "near-5h", "hours_to_end": 5.0},
            {"slug": "unknown", "hours_to_end": None}]
    out = r._prefer_soonest_resolution(rows)
    assert len(out) == len(rows), "preference must never drop markets"
    assert [x["slug"] for x in out[:2]] == ["near-3h", "near-5h"]
    assert out[-1]["slug"] == "unknown", "None hours_to_end sorts last"
    # and with the flag off, order is untouched
    r2 = _runner(cash=100.0, resolve_within_hours=None)
    assert [x["slug"] for x in r2._prefer_soonest_resolution(rows)] == \
           [x["slug"] for x in rows]
    return "near-3h, near-5h first; far and unknown preserved; no-op when unset"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            detail = t()
            print(f"PASS  {t.__name__:46} {detail}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL  {t.__name__:46} {exc}")
        except Exception as exc:                                    # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__:46} {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
