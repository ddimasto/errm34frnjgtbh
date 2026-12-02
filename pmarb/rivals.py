"""Income model that survives competition, plus poly-maker config generation.

Why a rival curve instead of a snapshot
---------------------------------------
A snapshot share is not a forecast. On 2026-12-02 the "Tokyo 18C Dec 2" book had
only FOUR qualifying levels (all exactly 20 shares) inside the 4.5c band, so one
20-share order scored 68% of a $279/day pool. Fifteen minutes later the same book
had SEVEN qualifying levels and the share had fallen to 18%. An empty book next
to a rich pool fills up the moment anyone else runs the same scan.

All identical rivals quoting `min_size` at the same offset earn the same Q, so
with N of them plus whatever is already resting:

    share(N) = our_q / (our_q * (1 + N) + comp_q)

We plan on N=3 (a conservative middle case) and report the N=0..40 range.

Tick reality on weather markets (verified live): tick_size = 0.01 (1 cent),
min_order_size = 5 shares, rewards_min_size = 20 shares, band = 4.5 cents.
So delta = 1c == exactly 1 tick, and S(v=4.5, s=1.0) = ((4.5-1)/4.5)^2 = 0.605.

poly-maker's structural limitation
-----------------------------------
`strategy/quoting.py::_place_bid` contains:

    if view.best_bid is not None and price >= view.best_bid:
        price = view.best_bid      # "join the queue rather than jump it"

It therefore NEVER price-improves. On a 2-tick-wide book the touch sits 2c from
the midpoint, giving S = ((4.5-2)/4.5)^2 = 0.309 -- under a third of the score
available at the midpoint. `min_edge_ticks` cannot fix this because the clamp to
best_bid happens after it. See POLYMAKER_PATCH.md for the 3-line change.
"""

from __future__ import annotations

import datetime
import json
import sys

from . import feed, maker
from .rewards import days_to_end, iter_reward_markets, quote_capital, rate_per_day, yes_price

RIVAL_NS = (0, 1, 2, 3, 5, 10, 20, 40)


def rival_curve(pool, our_q, comp_q, ns=RIVAL_NS):
    out = {}
    for n in ns:
        denom = our_q * (1 + n) + comp_q
        out[n] = round(pool * (our_q / denom) if denom > 0 else 0.0, 2)
    return out


def survey(tag="weather", max_days=2.0, max_capital=24.0, offset_c=1.0, top=12,
           halt_hours=6.0, plan_rivals=3, pool=60, min_quotable_hours=2.0):
    """Price `pool` candidates and return the best `top` BY PLANNED INCOME.

    Selection-bias trap this avoids: ranking candidates by pool size and then
    truncating returns exactly the wrong markets. The richest pools are the most
    contested -- measured 2026-12-02, Paris 10C ($271/day, 16 rival levels)
    yields $1/day while Buenos Aires 24C ($186/day, 4 rival levels) yields
    $21-36/session. We must price the books first and rank on the income we would
    actually earn, not on the headline pool.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    cands = []
    for m in iter_reward_markets(tag_slug=tag):
        if rate_per_day(m) <= 0:
            continue
        cap = quote_capital(m)
        if cap is None or cap > max_capital:
            continue
        mid = yes_price(m)
        if mid is None or not (0.10 <= mid <= 0.90):  # single-sided scores 0 outside
            continue
        d = days_to_end(m, now)
        if d is None or not (0 <= d <= max_days):
            continue
        cands.append(m)
    cands.sort(key=rate_per_day, reverse=True)
    cands = cands[:pool]

    tok = [t["token_id"] for m in cands for t in (m.get("tokens") or []) if t.get("token_id")]
    books = feed.get_books(tok)
    rows = []
    for m in cands:
        ts = {str(t.get("outcome", "")).lower(): t["token_id"] for t in m.get("tokens") or []}
        by, bn = books.get(ts.get("yes")), books.get(ts.get("no"))
        if not by or not bn:
            continue
        ms = float(m.get("rewards_min_size") or 0)
        v = float(m.get("rewards_max_spread") or 0)
        mid, strict = maker.adjusted_mid(by, bn, ms, v)
        if mid is None or not strict:
            continue
        if not by["asks"] or not by["bids"]:
            continue
        sp = (by["asks"][0][0] - by["bids"][0][0]) * 100
        if sp > v:                      # wide book: midpoint is an artifact, skip
            continue
        pool = rate_per_day(m)
        o1, o2 = maker.book_q(by, bn, mid, v, ms)
        comp_q = maker.q_min(o1, o2, mid)
        s = maker.S(v, offset_c)
        our_q = maker.q_min(s * ms, s * ms, mid)
        tick = by.get("tick") or 0.01
        hrs = None
        if m.get("end_date"):
            e = datetime.datetime.fromisoformat(str(m["end_date"]).replace(" ", "T"))
            if e.tzinfo is None:
                e = e.replace(tzinfo=datetime.timezone.utc)
            hrs = (e - now).total_seconds() / 3600.0
        qh = max(0.0, (hrs or 0.0) - halt_hours)
        if qh < min_quotable_hours:
            continue   # not enough quotable time left to be worth a slot
        weight = min(1.0, qh / 24.0)
        curve = rival_curve(pool, our_q, comp_q)

        # largest single qualifying level's contribution as a share of all
        # qualifying Q on the YES book -- a concentration diagnostic
        def _q(p_, sz, midx):
            return maker.S(v, abs(p_ - midx) * 100) * sz if sz >= ms and abs(p_ - midx) * 100 <= v else 0.0

        yes_q = [_q(p_, sz, mid) for p_, sz in by["bids"] + by["asks"]]
        dom_share = round(100.0 * max(yes_q, default=0.0) / max(sum(yes_q), 1e-9), 1)

        rows.append({
            "question": m["question"], "slug": m["market_slug"], "condition_id": m["condition_id"],
            "event_slug": m.get("event_slug"), "event_id": m.get("event_id"),
            "pool": pool, "min_size": ms, "band_c": v, "mid": round(mid, 4),
            "spread_c": round(sp, 2), "tick": tick,
            "capital": round(ms * (1 - 2 * offset_c / 100.0), 2),
            "our_q": round(our_q, 2), "comp_q": round(comp_q, 2),
            "snapshot_share_pct": round(100 * our_q / (our_q + comp_q), 2),
            "hours_to_end": round(hrs, 2) if hrs else None,
            "quotable_hours": round(qh, 2), "day_weight": round(weight, 4),
            "gross_by_rivals": curve,
            "session_by_rivals": {k: round(x * weight, 2) for k, x in curve.items()},
            "qualifying_levels": sum(
                1 for p_, sz in by["bids"] + by["asks"] + bn["bids"] + bn["asks"]
                if sz >= ms and abs(((mid - p_) if p_ < mid else (p_ - mid)) * 100) <= v),
            # The level COUNT is a weak proxy for competition: scoring is Q-weighted
            # (Q = S(v,s) * size), so one whale resting just inside the band can
            # dominate. Measured on Paris 10C Dec 3 at 01:12Z: 16 qualifying levels,
            # but a single 76,232-share ask 4c from mid contributed q=941 of 2,642
            # total, and share came out 1.55% -- not the 1/(16+1)=5.9% that a
            # level-count model implies.
            "comp_q_one": round(o1, 1), "comp_q_two": round(o2, 1),
            "dominant_q_share_pct": dom_share,
            "volume_24hr": float(m.get("volume_24hr") or 0),
            "end_date": m.get("end_date"), "tokens": m.get("tokens"),
            "tick_size": tick, "min_order_size": float(by.get("min") or 5),
            # what poly-maker's join-the-touch rule would actually score
            "touch_dist_c": round((mid - by["bids"][0][0]) * 100, 2),
            "S_at_touch": round(maker.S(v, (mid - by["bids"][0][0]) * 100), 4),
            "S_at_target": round(s, 4),
        })
    # rank on what we would actually earn with `plan_rivals` competitors present,
    # per dollar of locked capital -- not on the headline pool
    for r in rows:
        r["plan_session"] = _at(r["session_by_rivals"], plan_rivals)
        r["plan_roc"] = round(r["plan_session"] / r["capital"], 5) if r["capital"] else 0.0
    rows.sort(key=lambda r: -r["plan_roc"])
    return rows[:top]


def _at(d, n):
    """Read a rival-curve entry; JSON round-trips turn int keys into strings."""
    return float(d.get(n, d.get(str(n), 0.0)))


def pick(rows, budget=100.0, reserve_pct=0.22, plan_rivals=3, min_session=1.0,
         max_per_event=1):
    """Greedy budget-feasible selection ranked on session income per $ locked.

    `max_per_event` matters more than it looks. "Highest temperature in Munich be
    -1C" and "...be 0C" are buckets of ONE negRisk event: quoting both doubles
    exposure to a single weather outcome and, since the buckets are mutually
    exclusive, at most one leg can ever pay. Diversification across events is the
    only real risk control available at this bank size.
    """
    spendable = budget * (1.0 - reserve_pct)
    scored = []
    for r in rows:
        sess = _at(r["session_by_rivals"], plan_rivals)
        if sess < min_session or r["quotable_hours"] <= 0:
            continue
        scored.append((sess / r["capital"], sess, r))
    scored.sort(key=lambda x: -x[0])
    chosen, used, per_event = [], 0.0, {}
    for _, sess, r in scored:
        ev = r.get("event_slug") or r.get("event_id") or r["slug"].rsplit("-", 2)[0]
        if per_event.get(ev, 0) >= max_per_event:
            continue
        if used + r["capital"] > spendable:
            continue
        chosen.append({**r, "plan_session": sess})  # sess recomputed for the chosen N
        used += r["capital"]
        per_event[ev] = per_event.get(ev, 0) + 1
    return chosen, used, spendable


def polymaker_files(chosen, delta_c=1.0, halt_hours=6.0, plan_rivals=3):
    ticks = max(1, int(round(delta_c / 1.0)))  # weather tick == 1 cent (verified live)
    head = [
        "# GENERATED by pmarb.rivals -- regenerate before EVERY session; these markets",
        "# resolve within hours and the slugs are date-stamped.",
        "# Each entry locks ~min_size x (1 - 2*delta) of collateral while both legs rest.",
        "# Rewards pay out in USDC.e (0x2791Bca1...), not pUSD: budget a swap to redeploy.",
        "#",
        "# generated_utc below is a real key so `--check` can report file age.",
        "# schema = polymaker MarketEntry (config.py): slug | condition_id | profile | enabled",
        "#          + any extra key is applied as a per-market profile override.",
        "# A top-level key is ignored by Config.load (it only reads [markets]), so the",
        "# version stamp below is inert but survives to tell you how stale the file is.",
        'schema_version = "pmarb.rivals/2"',
        f'generated_utc  = "{datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}"',
    ]
    lines = list(head)
    for c in chosen:
        g, sv = c["gross_by_rivals"], c["session_by_rivals"]
        g = {int(k): v for k, v in g.items()}
        sv = {int(k): v for k, v in sv.items()}
        lines += [
            "", "[[markets]]",
            f'slug         = "{c["slug"]}"',
            f'condition_id = "{c["condition_id"]}"',
            'profile      = "wx-mm"',
            "enabled      = true",
            f'# {c["question"]}',
            f'#   pool ${c["pool"]:.0f}/d | band {c["band_c"]:.1f}c | min_size {c["min_size"]:.0f} sh'
            f' | tick {c["tick"]:g} | capital ${c["capital"]:.2f}',
            f'#   {c["qualifying_levels"]} rival levels in band, snapshot share {c["snapshot_share_pct"]:.1f}%',
            f'#   quotable window {c["quotable_hours"]:.1f}h (halt {halt_hours:g}h before resolution)',
            f'#   PLAN ${c["plan_session"]:.2f} assuming {plan_rivals} rivals arrive;'
            f' range ${sv.get(10, 0):.2f} (10 rivals) .. ${sv.get(0, 0):.2f} (none)',
            f'#   gross $/day at N=0/1/3/10: {g[0]:.0f}/{g[1]:.0f}/{g[3]:.0f}/{g[10]:.0f}',
        ]
    markets_toml = "\n".join(lines) + "\n"

    strategy_toml = f"""# Weather market-making profile for a ~$100 bank. Generated by pmarb.rivals.
# Verified live on weather markets: tick_size = 0.01 (1 cent), min_order_size = 5 sh,
# rewards_min_size = 20 sh, rewards_max_spread = 4.5 cents.
# delta_min_ticks = {ticks} -> half-spread {ticks} cent(s); the engine clamps the half-spread to
# rewards_max_spread, so S(v=4.5, s={delta_c:.1f}) = ((4.5-{delta_c:.1f})/4.5)^2 = {(1 - delta_c / 4.5) ** 2:.3f}.
[profiles.wx-mm]
micro_levels        = 3
flow_ewma_halflife_s = 120
gamma               = 0.6
delta_min_ticks     = {ticks}
c_vol               = 1.5
c_tox               = 3.0
vol_short_halflife_s = 10
vol_long_halflife_s  = 900
# == rewards_min_size. Below it the order scores ZERO; above it you buy share at
# the price of more inventory risk, which on a $100 bank is the wrong trade.
base_size_usdc      = 20.0
q_max_usdc          = 20.0    # net directional cap == exactly one quote; no levering
q_soft_frac         = 0.6
layers              = 1       # scoring is PER ORDER: splitting 20sh into 2x10 scores 0
reward_size_mult    = 1.0
layer_step_ticks    = 2
# Sticky on purpose. Repricing resets order age and forfeits queue position, and on
# taker-delay markets an order only starts scoring after resting for the delay.
reprice_ticks       = 3
resize_frac         = 0.6
# Start conservative. With stock poly-maker this is inert (the join-the-touch clamp
# in _place_bid wins). After applying POLYMAKER_PATCH.md, 1 keeps you a tick below
# fair value; 0 would let you sit AT fair value and roughly triple S on a 2-tick
# book, but you become the first bid hit when the forecast moves. Measure markout
# first, then decide.
min_edge_ticks      = 1
event_cooloff_s     = 30
event_jump_ticks    = 5
event_sweep_mult    = 3.0
event_sweep_frac    = 0.8
# FIX for poly-maker issue #34 (open, unfixed since 2026-07-24). FlowEstimator.z is
# signed_ewma / abs_ewma, which is bounded to [-1, 1] by the triangle inequality, so
# every shipped default (1.5 / 1.8 / 2.6) makes the TRENDING branch dead code and the
# bot quotes FULL SIZE into sustained one-sided flow. 0.7 is reachable.
trend_flow_z        = 0.7
trend_vol_ratio     = 5.0
# Weather resolves hard and the exit book disappears. Halt while depth still exists.
end_date_taper_days = 1
reduce_only_hours   = {halt_hours + 6:g}
halt_before_hours   = {halt_hours:g}
exit_urgency_s      = 600
merge_min_size      = 20.0
"""
    return markets_toml, strategy_toml


# NOTE: POLYMAKER_PATCH.md used to be generated from a constant in this module.
# That made the runbook cite a file the documented command then overwrote -- a
# circular reference. The patch doc is now a curated artifact shipped in the
# bundle and is NOT written by this module.


def check_markets(markets_toml="config/markets.toml", strategy_toml="config/strategy.toml",
                  halt_hours=6.0):
    """Validate a generated markets.toml against live Gamma before you run the bot.

    pmarb and poly-maker are two separate codebases joined only by the markets.toml
    format, and poly-maker has been unmaintained since 2026-07-09 -- a parser change
    there would break this silently. This closes the loop: it re-resolves every slug
    against the live API and fails loudly on anything stale, closed, or unquotable.

    Returns (ok, problems, checked).
    """
    import tomllib
    import urllib.parse
    import urllib.request

    GAMMA = "https://gamma-api.polymarket.com"
    problems: list[str] = []
    try:
        with open(markets_toml, "rb") as fh:
            doc = tomllib.load(fh)
    except FileNotFoundError:
        return False, [f"{markets_toml}: not found"], []
    except tomllib.TOMLDecodeError as exc:
        return False, [f"{markets_toml}: invalid TOML: {exc}"], []

    if not doc.get("schema_version"):
        problems.append(f"{markets_toml}: no schema_version stamp -- cannot tell how stale it is")
    entries = doc.get("markets") or []
    if not entries:
        problems.append(f"{markets_toml}: zero [[markets]] entries")

    profiles = set()
    try:
        with open(strategy_toml, "rb") as fh:
            profiles = set((tomllib.load(fh).get("profiles") or {}).keys())
    except (FileNotFoundError, tomllib.TOMLDecodeError) as exc:
        problems.append(f"{strategy_toml}: unreadable ({exc}) -- Config.profile_for raises KeyError")

    now = datetime.datetime.now(datetime.timezone.utc)
    checked = []
    for i, e in enumerate(entries):
        slug = e.get("slug")
        if not slug and not e.get("condition_id"):
            problems.append(f"entry {i}: needs slug or condition_id (MarketEntry._need_identifier)")
            continue
        prof = e.get("profile")
        if profiles and prof not in profiles:
            problems.append(f"entry {i} ({slug}): profile {prof!r} not in {strategy_toml} "
                            f"-- Config.profile_for() raises KeyError")
        if not e.get("enabled", True):
            continue
        url = GAMMA + "/markets?" + urllib.parse.urlencode({"slug": slug})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                rows = json.loads(r.read())
        except Exception as exc:  # noqa: BLE001
            problems.append(f"entry {i} ({slug}): Gamma lookup failed: {exc}")
            continue
        if not rows:
            problems.append(f"entry {i}: slug {slug!r} does not resolve -- already delisted?")
            continue
        m = rows[0]
        end = m.get("endDate") or m.get("end_date")
        hrs = None
        if end:
            try:
                dt = datetime.datetime.fromisoformat(str(end).replace("Z", "+00:00").replace(" ", "T"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                hrs = (dt - now).total_seconds() / 3600.0
            except ValueError:
                pass
        if not m.get("active", True):
            problems.append(f"{slug}: active=false")
        if m.get("closed"):
            problems.append(f"{slug}: closed=true -- market already resolved")
        if m.get("acceptingOrders") is False:
            problems.append(f"{slug}: acceptingOrders=false -- orders will be rejected")
        if hrs is not None and hrs <= 0:
            problems.append(f"{slug}: end_date passed {abs(hrs):.1f}h ago")
        elif hrs is not None and (hrs - halt_hours) <= 0:
            problems.append(f"{slug}: only {hrs:.1f}h to resolution, inside the {halt_hours:g}h "
                            f"halt window -- the bot will not quote it at all")
        checked.append({"slug": slug, "question": m.get("question"), "hours_to_end": hrs,
                        "active": m.get("active"), "closed": m.get("closed"),
                        "acceptingOrders": m.get("acceptingOrders"),
                        "liquidityNum": m.get("liquidityNum"),
                        "generated_utc": doc.get("generated_utc")})
    return not problems, problems, checked


def main():
    import argparse

    ap = argparse.ArgumentParser(description="Competition-aware reward planner.")
    ap.add_argument("--tag", default="weather")
    ap.add_argument("--top", type=int, default=12, help="markets to report/consider")
    ap.add_argument("--pool", type=int, default=60,
                    help="candidates to price with live books before ranking")
    ap.add_argument("--delta", type=float, default=1.0, help="half-spread in cents")
    ap.add_argument("--max-days", type=float, default=2.0)
    ap.add_argument("--max-capital", type=float, default=24.0)
    ap.add_argument("--halt-hours", type=float, default=6.0)
    ap.add_argument("--budget", type=float, default=0.0,
                    help="if >0, select a feasible set and emit poly-maker TOML")
    ap.add_argument("--plan-rivals", type=int, default=3)
    ap.add_argument("--min-quotable-hours", type=float, default=2.0,
                    help="skip markets with less quotable time left after the halt window")
    ap.add_argument("--reserve", type=float, default=0.22,
                    help="fraction of budget held back. 0.20 is what fits 4 quotes of "
                         "$19.60 into $100 ($78.40 deployed, $21.60 reserve)")
    ap.add_argument("--out", default="rival_model.json")
    ap.add_argument("--check", default=None, metavar="MARKETS_TOML",
                    help="validate an existing markets.toml against live Gamma and exit")
    ap.add_argument("--strategy-toml", default="config/strategy.toml")
    a = ap.parse_args()

    if a.check:
        ok, problems, checked = check_markets(a.check, a.strategy_toml, a.halt_hours)
        stamp = checked[0].get("generated_utc") if checked else None
        print(f"checked {len(checked)} entries from {a.check}"
              + (f" (generated {stamp})" if stamp else " (NO generation timestamp)"))
        for c in checked:
            print(f"  {str(c['slug'])[:56]:58} hours_to_end="
                  f"{c['hours_to_end'] if c['hours_to_end'] is None else round(c['hours_to_end'],1)} "
                  f"active={c['active']} closed={c['closed']} accepting={c['acceptingOrders']} "
                  f"liq={c['liquidityNum']}")
        if problems:
            print("\nPROBLEMS:")
            for pr in problems:
                print("  !", pr)
            print("\nNOT SAFE TO RUN -- regenerate the list first.")
            return 1
        print("\nOK: every entry resolves, is open, and is outside the halt window.")
        return 0

    rows = survey(a.tag, a.max_days, a.max_capital, a.delta, a.top, a.halt_hours,
                  a.plan_rivals, a.pool, a.min_quotable_hours)
    print(f"ranked by planned income per $ locked (assuming {a.plan_rivals} rivals), "
          f"NOT by pool size\n")
    print(f"{'pool$/d':>7} {'lvl':>3} {'comp_q':>8} {'dom%':>5} {'snap%':>6} {'cap$':>6} "
          f"{'qH':>5} {'S@touch':>7} | gross $/day at N identical rivals ->")
    print(f"{'':>7} {'':>3} {'':>8} {'':>5} {'':>6} {'':>6} {'':>5} {'':>7} | "
          + " ".join(f"N={n:<4}" for n in RIVAL_NS))
    for r in rows:
        g = {int(k): v for k, v in r["gross_by_rivals"].items()}
        print(f"${r['pool']:>6.0f} {r['qualifying_levels']:>3} {r['comp_q']:>8.1f} "
              f"{r['dominant_q_share_pct']:>4.0f}% {r['snapshot_share_pct']:>5.1f}% "
              f"${r['capital']:>5.2f} {r['quotable_hours']:>5.1f} {r['S_at_touch']:>7.3f} | "
              + " ".join(f"${g[n]:<5.0f}" for n in RIVAL_NS))
        print(f"{'':>7} {r['question'][:66]}")
    stamp = {
        "generated_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "reproduce": "python3 -m pmarb.rivals " + " ".join(
            f"--{k.replace('_','-')} {v}" for k, v in sorted(vars(a).items())
            if k not in ("out",) and v is not None),
        "params": {k: v for k, v in vars(a).items()},
        "endpoints": ["https://clob.polymarket.com/rewards/markets/multi?tag_slug=weather",
                      "https://clob.polymarket.com/books"],
        "staleness": "snapshot only: measured share moved 68% -> 18% on one book in 15 min",
        "rows": rows,
    }
    json.dump(stamp, open(a.out, "w"), indent=1)
    print(f"\nwrote {a.out}")

    if a.budget > 0:
        chosen, used, spendable = pick(rows, a.budget, reserve_pct=a.reserve,
                                       plan_rivals=a.plan_rivals)
        tot = sum(c["plan_session"] for c in chosen)
        best = sum(_at(c["session_by_rivals"], 0) for c in chosen)
        worst = sum(_at(c["session_by_rivals"], 10) for c in chosen)
        print(f"\n=== ${a.budget:.0f} budget: {len(chosen)} markets, ${used:.2f} of "
              f"${spendable:.2f} spendable (reserve ${a.budget - spendable:.2f}) ===")
        for c in chosen:
            print(f"  {c['question'][:50]:52} cap ${c['capital']:>5.2f} "
                  f"{c['qualifying_levels']:>2} rival levels  qH {c['quotable_hours']:>5.1f}  "
                  f"session ${c['plan_session']:>5.2f} "
                  f"(range {_at(c['session_by_rivals'], 10):.2f}.."
                  f"{_at(c['session_by_rivals'], 0):.2f})")
        print(f"  GROSS for the window @ {a.plan_rivals} rivals : ${tot:.2f}")
        print(f"  GROSS if nobody else shows up (upper bound): ${best:.2f}")
        print(f"  GROSS with 10 rivals (lower bound)         : ${worst:.2f}")
        print(f"  MAX inventory loss if every quote fills one-sided and resolves"
              f" against you: ${used:.2f}")
        mt, st = polymaker_files(chosen, a.delta, a.halt_hours, a.plan_rivals)
        open("markets.toml", "w").write(mt)
        open("strategy_fragment.toml", "w").write(st)
        # NOTE: POLYMAKER_PATCH.md is a CURATED artifact, not generated. Regenerating
        # it here made the runbook cite a file that the documented command overwrote.
        json.dump({"budget": a.budget, "capital_used": used, "reserve": a.budget - spendable,
                   "plan_rivals": a.plan_rivals, "chosen": chosen,
                   "est_session_plan": tot, "est_session_upper": best, "est_session_lower": worst,
                   "max_inventory_loss": used},
                  open("plan_budget.json", "w"), indent=1)
        print("  wrote markets.toml, strategy_fragment.toml, plan_budget.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
