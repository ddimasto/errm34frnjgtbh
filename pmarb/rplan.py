"""SUPERSEDED by pmarb.rivals -- do not use for planning.

This module estimated income from a time-averaged SNAPSHOT share. That is
methodologically wrong in a way that produces absurd numbers: run on
2026-12-02 it reported "122.8%/day on $100". Two defects:

1. Snapshot share is not forecast share. The Tokyo 18C book went from 4 to
   7 qualifying levels in 15 minutes and our share fell 68% -> 18%. Averaging
   a handful of samples over a few minutes selects for momentary gaps.
2. It ranked on pool size. The richest pool (Paris 10C, $271/day) has 16
   rival levels and yields $1/day; a poorer pool (Buenos Aires 24C, $186/day)
   with 4 rival levels yields $21-36 per session.

pmarb.rivals replaces it with an explicit competitor curve
share(N) = our_q / (our_q*(1+N) + comp_q) and plans on N=3.

Kept only for the ghost-filter / two-snapshot verification pattern.

---- original docstring ----
"""Reward-aware maker planner driven by the authoritative CLOB rewards endpoint.

Pipeline
--------
1. Pull the real program config from ``/rewards/markets/multi`` (rate_per_day,
   rewards_min_size, rewards_max_spread). Filter by ``tag_slug`` -- note the
   parameter is SINGULAR; the plural ``tag_slugs`` shown in the docs is ignored
   by the server and silently returns unrelated markets.
2. Fetch live order books for the YES/NO token pair.
3. Score with ``maker.plan`` -- exact Q_min, competition-aware share, and the
   wide-book "trap" gate.
4. Select a budget-feasible set (max one market per event) and emit
   ``poly-maker``-compatible TOML.

Capital rule: a qualifying two-sided quote (BUY YES at b, BUY NO at 1-a-d) locks
``shares * (b + no_price) = shares * (1 - 2*delta)``. With min_size=20 and
delta=1c that is ~$19.60 -- NOT ``min_size * (1 - current_spread)``, which
collapses to ~$0 on an empty 98c-wide book and makes dead markets look cheap.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys

from . import feed, maker
from .rewards import days_to_end, iter_reward_markets, rate_per_day, yes_price


def candidates(tag: str = "weather", max_days: float = 3.0, min_days: float = 0.0,
               max_capital: float = 24.0, now: datetime.datetime | None = None):
    """Yield reward-collection rows worth pricing, cheapest-capital first."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    out = []
    for m in iter_reward_markets(tag_slug=tag):
        if rate_per_day(m) <= 0:
            continue
        min_size = float(m.get("rewards_min_size") or 0)
        if min_size <= 0 or min_size > max_capital:
            continue
        mid = yes_price(m)
        if mid is None or not (0.05 <= mid <= 0.95):
            continue
        d = days_to_end(m, now)
        if d is None or not (min_days <= d <= max_days):
            continue
        out.append(m)
    out.sort(key=lambda x: -rate_per_day(x))
    return out


def _plan_once(markets, book_map, offset_c, size_mult):
    res = []
    for m in markets:
        ts = {str(t.get("outcome", "")).lower(): t.get("token_id") for t in m.get("tokens") or []}
        by, bn = book_map.get(ts.get("yes")), book_map.get(ts.get("no"))
        if not by or not bn:
            continue
        size = float(m.get("rewards_min_size") or 0) * size_mult
        p = maker.plan(m, by, bn, offset_c=offset_c, size=size)
        if p:
            p["market_id"] = m.get("market_id")
            p["condition_id"] = m.get("condition_id")
            p["slug"] = m.get("market_slug")
            p["token_yes"] = ts.get("yes")
            p["token_no"] = ts.get("no")
            p["tick"] = by.get("tick", 0.001)
            p["end_date"] = m.get("end_date")
            res.append(p)
    return res


def _token_ids(markets):
    return [t["token_id"] for m in markets for t in (m.get("tokens") or []) if t.get("token_id")]


def hours_to_end(plan, now=None):
    raw = plan.get("end_date")
    if not raw:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        dt = datetime.datetime.fromisoformat(str(raw).replace(" ", "T"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (dt - now).total_seconds() / 3600.0


def price_all(markets, offset_c: float = 1.0, size_mult: float = 1.0,
              samples: int = 3, sample_gap_s: float = 45.0,
              halt_hours: float = 6.0,
              now: datetime.datetime | None = None):
    """Price every market; estimate share as a DISTRIBUTION over live snapshots.

    Why distributional: the program pays on Q_normal averaged over up to 1,440
    per-minute samples of the book. On weather markets a single 200-500 share
    competitor order entering or leaving the 4.5c band moves our share by tens
    of percentage points within a minute. Measured on 2026-12-02: Munich 0C
    Dec 3 swung 0-60% share across four snapshots 40s apart. Any point estimate
    ("est $52/day") is therefore noise presented as signal. We report the median
    and the interquartile range of the observed share instead, and rank on the
    median.
    """
    import statistics
    import time

    now = now or datetime.datetime.now(datetime.timezone.utc)

    def synth(p):
        return {"question": p["question"], "market_id": p["market_id"],
                "event_slug": p.get("event_slug"),
                "rewards_max_spread": p["max_spread_c"], "rewards_min_size": p["min_size"],
                "rewards_config": [{"rate_per_day": p["pool"]}], "volume_24hr": p.get("vol24"),
                "end_date": p.get("end_date"),
                "tokens": [{"outcome": "Yes", "token_id": p["token_yes"]},
                           {"outcome": "No", "token_id": p["token_no"]}]}

    books = feed.get_books(_token_ids(markets))
    plans = _plan_once(markets, books, offset_c, size_mult)
    if not plans:
        return []
    # ghost filter: require quotable on a second independent snapshot
    books2 = feed.get_books([t for p in plans for t in (p["token_yes"], p["token_no"]) if t])
    alive = {q["question"]: q for q in _plan_once([synth(p) for p in plans], books2, offset_c, size_mult)
             if q.get("quotable") and not q.get("trap")}
    plans = [p for p in plans if alive.get(p["question"])]
    for p in plans:
        p.update({k: alive[p["question"]][k] for k in
                  ("mid", "bid_yes", "bid_no", "your_q", "comp_q", "share_pct",
                   "est_daily", "capital", "quotable", "trap", "spread_c",
                   "pays_out", "strict_mid")})
    if not plans:
        return []

    obs = {p["market_id"]: [p["share_pct"]] for p in plans}
    by_id = {p["market_id"]: p for p in plans}
    mids = {p["market_id"]: [p["mid"]] for p in plans}
    for _ in range(max(0, samples - 2)):
        time.sleep(sample_gap_s)
        bk = feed.get_books([t for p in plans for t in (p["token_yes"], p["token_no"]) if t])
        for q in _plan_once([synth(p) for p in plans], bk, offset_c, size_mult):
            if q.get("quotable") and q.get("market_id") in obs:
                obs[q["market_id"]].append(q["share_pct"])
                mids[q["market_id"]].append(q["mid"])

    out = []
    for p in plans:
        o = sorted(obs[p["market_id"]])
        m = mids[p["market_id"]]
        med = statistics.median(o)
        p["samples"] = len(o)
        p["share_samples"] = [round(x, 2) for x in o]
        p["share_pct_inst"] = p["share_pct"]
        p["share_pct"] = round(med, 2)
        p["share_p25"] = round(o[max(0, len(o) // 4)], 2)
        p["share_p75"] = round(o[min(len(o) - 1, 3 * len(o) // 4)], 2)
        p["share_spread_pct"] = round(o[-1] - o[0], 2)
        p["mid_drift_c"] = round((max(m) - min(m)) * 100, 2)
        p["est_daily"] = round(p["pool"] * med / 100.0, 2)
        p["est_daily_p25"] = round(p["pool"] * p["share_p25"] / 100.0, 2)
        p["est_daily_p75"] = round(p["pool"] * p["share_p75"] / 100.0, 2)
        hrs = hours_to_end(p, now)
        p["hours_to_end"] = None if hrs is None else round(hrs, 2)
        qh = None if hrs is None else max(0.0, hrs - halt_hours)
        p["quotable_hours"] = None if qh is None else round(qh, 2)
        p["day_weight"] = None if qh is None else round(min(1.0, qh / 24.0), 4)
        w = p["day_weight"] or 0.0
        p["est_session"] = round(p["est_daily"] * w, 2)
        p["est_session_lo"] = round(p["est_daily_p25"] * w, 2)
        p["est_session_hi"] = round(p["est_daily_p75"] * w, 2)
        p["pays_out"] = p["est_session"] >= 1.0
        if qh is not None and qh <= 0:
            continue  # unquotable under the halt rule
        out.append(p)
    return out


def select(plans, budget: float, reserve_pct: float = 0.22, max_per_event: int = 1,
           min_est_daily: float = 1.0):
    """Greedy pick by est_daily per $ of locked capital, one market per event."""
    spendable = budget * (1.0 - reserve_pct)
    plans = [p for p in plans if p.get("quotable") and not p.get("trap")
             and p.get("pays_out") and (p.get("est_session") or 0) >= min_est_daily]
    plans.sort(key=lambda p: -((p.get("est_session") or 0) / p["capital"] if p["capital"] else 0))
    chosen, used, per_event = [], 0.0, {}
    for p in plans:
        ev = p.get("event_slug") or p["question"]
        if per_event.get(ev, 0) >= max_per_event:
            continue
        if used + p["capital"] > spendable:
            continue
        # skip books where the observed share is indistinguishable from noise
        if p.get("share_pct", 0) <= 0 or p.get("share_p75", 0) <= 0:
            continue
        chosen.append(p)
        used += p["capital"]
        per_event[ev] = per_event.get(ev, 0) + 1
    return chosen, used, spendable


def polymaker_toml(chosen, slug_profile: str = "wx-mm", delta_ticks: int = 1,
                   halt_before_hours: float = 6.0, q_max_mult: float = 1.0):
    """Emit poly-maker markets.toml + strategy.toml fragments for the picks."""
    mk = ["# Trade list generated by pmarb.rplan -- regenerate, do not hand-edit.",
          "# Each entry costs ~min_size x (1 - 2*delta) of collateral."]
    for p in chosen:
        mk += ["", "[[markets]]",
               f'slug    = "{p["slug"]}"',
               f'profile = "{slug_profile}"',
               "enabled = true",
               f'# {p["question"]}  |  pool ${p["pool"]:.0f}/d  est ${p["est_daily"]:.2f}/d '
               f'({p["share_pct"]:.1f}% share)  cap ${p["capital"]:.2f}  band {p["max_spread_c"]:.1f}c']
    st = f"""# Weather MM profile derived from pmarb.rplan.
# delta_min_ticks={delta_ticks} -> half-spread {delta_ticks} tick(s); the reward band is
# enforced by the engine (clamped to rewards_max_spread) so this is the floor.
# halt_before_hours={halt_before_hours:g} -> stop quoting well before resolution: weather
# markets gap violently in the final hours and the exit book disappears.
[profiles.{slug_profile}]
micro_levels        = 3
flow_ewma_halflife_s = 120
gamma               = 0.6
delta_min_ticks     = {delta_ticks}
c_vol               = 1.5
c_tox               = 3.0
vol_short_halflife_s = 10
vol_long_halflife_s  = 900
base_size_usdc      = 20.0    # == rewards_min_size for these markets; do not lower
q_max_usdc          = {20.0 * q_max_mult:.1f}     # net directional cap == one quote; no levering on $100
q_soft_frac         = 0.6
layers              = 1       # one order per side: rewards score PER ORDER
reward_size_mult    = 1.0     # exactly the min; a bigger order buys share, not rate
layer_step_ticks    = 2
reprice_ticks       = 3       # sticky: churn resets order age and loses queue position
resize_frac         = 0.6
min_edge_ticks      = 1
event_cooloff_s     = 30
event_jump_ticks    = 5
event_sweep_mult    = 3.0
event_sweep_frac    = 0.8
# NOTE: trend_flow_z is DEAD in every shipped poly-maker profile. FlowEstimator.z
# is signed_ewma/abs_ewma, mathematically bounded to [-1, 1], and the defaults
# are 1.8 / 2.6 -- unreachable (issue #34, open, unfixed). Set it below 1.0 or
# the bot quotes FULL SIZE into sustained one-sided flow.
trend_flow_z        = 0.7
trend_vol_ratio     = 5.0
end_date_taper_days = 1
reduce_only_hours   = 12
halt_before_hours   = {halt_before_hours:g}
exit_urgency_s      = 600
merge_min_size      = 20.0
"""
    return "\n".join(mk) + "\n", st


def main():
    ap = argparse.ArgumentParser(description="Plan a reward-farming maker session.")
    ap.add_argument("--tag", default="weather")
    ap.add_argument("--budget", type=float, default=100.0)
    ap.add_argument("--delta", type=float, default=1.0, help="half-spread in cents")
    ap.add_argument("--max-days", type=float, default=2.0)
    ap.add_argument("--min-days", type=float, default=0.0)
    ap.add_argument("--max-capital", type=float, default=24.0)
    ap.add_argument("--halt-hours", type=float, default=6.0,
                    help="stop quoting this long before resolution (poly-maker halt_before_hours)")
    ap.add_argument("--samples", type=int, default=3, help="live snapshots to average share over")
    ap.add_argument("--gap", type=float, default=45.0, help="seconds between snapshots")
    ap.add_argument("--top-candidates", type=int, default=40,
                    help="price only the N richest pools (keeps sampling cheap)")
    ap.add_argument("--out", default="rplan.json")
    args = ap.parse_args()

    now = datetime.datetime.now(datetime.timezone.utc)
    cands = candidates(args.tag, args.max_days, args.min_days, args.max_capital, now)
    print(f"[{args.tag}] candidates with active rewards: {len(cands)}")
    if args.top_candidates and len(cands) > args.top_candidates:
        cands = cands[: args.top_candidates]
        print(f"  narrowed to the {len(cands)} richest pools for sampling")
    if not cands:
        print("nothing to price")
        return 1
    plans = price_all(cands, offset_c=args.delta, samples=args.samples,
                      sample_gap_s=args.gap, halt_hours=args.halt_hours, now=now)
    print(f"priced + ghost-filtered + quotable outside the {args.halt_hours:g}h halt window: {len(plans)}")
    pay = [p for p in plans if p.get("pays_out")]
    print(f"  of those, median prorated est. >= $1 payout minimum: {len(pay)}")
    chosen, used, spendable = select(plans, args.budget)
    print(f"\nselected {len(chosen)} markets, ${used:.2f} of ${spendable:.2f} spendable "
          f"(reserve ${args.budget - spendable:.2f})")
    lo = sum(p.get("est_session_lo") or 0 for p in chosen)
    md = sum(p.get("est_session") or 0 for p in chosen)
    hi = sum(p.get("est_session_hi") or 0 for p in chosen)
    print(f"  GROSS reward for the session, p25 / median / p75: ${lo:.2f} / ${md:.2f} / ${hi:.2f}")
    print(f"  (before adverse selection on fills -- this is NOT net P&L)")
    print(f"{'':2}{'market':46} {'bid Y/N':>13} {'cap$':>6} {'share med':>9} {'p25-75':>13} {'qHrs':>6} {'est$':>13}")
    for p in chosen:
        print(f"  {p['question'][:44]:46} {p['bid_yes']:.3f}/{p['bid_no']:.3f} "
              f"${p['capital']:>5.2f} {p['share_pct']:>8.1f}% "
              f"{p['share_p25']:>5.1f}-{p['share_p75']:<6.1f} {p['quotable_hours']:>6.1f} "
              f"{p['est_session_lo']:>4.2f}/{p['est_session']:<4.2f}/{p['est_session_hi']:<4.2f}")
    mt, st = polymaker_toml(chosen, delta_ticks=max(1, int(round(args.delta))),
                            halt_before_hours=args.halt_hours)
    open("markets.toml", "w").write(mt)
    open("strategy_fragment.toml", "w").write(st)
    json.dump({"generated_utc": now.isoformat(), "budget": args.budget, "delta_c": args.delta,
               "tag": args.tag, "halt_hours": args.halt_hours, "samples": args.samples,
               "chosen": chosen, "all_priced": plans,
               "est_session_lo": lo, "est_session_median": md, "est_session_hi": hi,
               "capital_used": used},
              open(args.out, "w"), indent=1)
    print(f"\nwrote {args.out}, markets.toml, strategy_fragment.toml")
    return 0


if __name__ == "__main__":
    sys.exit(main())
