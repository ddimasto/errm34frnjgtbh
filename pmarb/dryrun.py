"""Dry-run paper-trading harness for the weather reward-farming strategy.

Why this exists
---------------
poly-maker itself cannot run in every environment (it needs Python >=3.12 plus
py-clob-client-v2 / web3 / websockets / uvloop). This module reproduces the SAME
decision logic using only the standard library, so a 12-hour session can be
observed and logged with no wallet, no keys, and no orders ever sent.

It is a simulator, not a backtest and not a live bot. Everything below is a
modelled assumption, and each one is listed here because the log is only
interpretable if you know them.

Strategy reproduced (identical to config/strategy.toml profile `wx-mm`)
----------------------------------------------------------------------
* post-only two-sided quote: BUY YES at `mid - delta`, BUY NO at `(1-mid) - delta`
* size == rewards_min_size (20 shares on weather), never split into layers
  (rewards score per ORDER, so 2x10 would score zero)
* never cross: a bid is only posted strictly below the best ask
* sticky repricing: an order is only replaced when the target moves by
  `--reprice-ticks` ticks or more, or the market becomes unquotable
* stop quoting `--halt-hours` before resolution
* one market per event; capital capped by --budget with a reserve

Fill model (documented approximation)
-------------------------------------
There is no trades feed here, only order-book snapshots every --tick seconds.
A resting BUY at price P is treated as filled when, at any sample after it was
posted, the best ask on that token is <= P (i.e. the touch crossed through our
price). A resting SELL at P fills when the best bid is >= P.

This is optimistic in one direction and pessimistic in the other:
  * optimistic -- real queue position matters. If we are behind a large resting
    bid, the true fill probability is lower than "ask touched our price".
  * pessimistic -- it cannot fill between samples, so fast crossings inside a
    tick interval are missed.
Both biases are recorded rather than hidden: every fill logs `queue_behind_sh`,
the shares resting above our bid at post time, so you can discount fills that
had a deep queue in front of them.

Reward model
------------
Per the program methodology the payout is
    pool * (our Q_epoch / sum of all makers' Q_epoch)
and Q_epoch is a sum of per-minute normalized scores over up to 1,440 samples.
Approximating the sampling by our own --tick cadence, expected reward is
    pool * time_average(our_share)
where our_share = our_q / (our_q + comp_q) at each sample and both Q values use
the exact docs formula (S(v,s) = ((v-s)/v)^2, Q_min with the /3 single-sided
rule and the [0.10, 0.90] midpoint gate). This is the same estimator as
pmarb.rivals, applied over time instead of at one instant.

Settlement
----------
When a market stops returning a book, Gamma is queried for outcomePrices and any
inventory is settled at 0 or 1. Merging a matched YES+NO pair back to $1 is OFF
by default because poly-maker does not implement merging for signature_type=3
deposit wallets; the forgone amount is reported separately so the cost of that
missing feature is visible.
"""

from __future__ import annotations

import argparse
import collections
import statistics
import datetime
import json
import os
import signal
import sys
import time
import urllib.parse
import urllib.request

from . import feed, maker, rivals

GAMMA = "https://gamma-api.polymarket.com"
UTC = datetime.timezone.utc


def _now():
    return datetime.datetime.now(UTC)


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _log(path, obj):
    obj = {"ts": _iso(time.time()), **obj}
    with open(path, "a") as fh:
        fh.write(json.dumps(obj, default=str) + "\n")


class Market:
    """Per-market dry-run state."""

    __slots__ = ("meta", "slug", "cid", "tok_y", "tok_n", "pool", "min_size", "band",
                 "end_dt", "yes_bid", "no_bid", "yes_ask", "no_ask", "inv_y", "inv_n",
                 "cost_y", "cost_n", "fills", "samples", "state", "settled_at",
                 "settle_price", "min_ask_y", "min_ask_n", "max_bid_y", "max_bid_n",
                 "queue_behind_y", "queue_behind_n", "last_reprice_mid", "event", "settle_cd",
                 "capital_blocked")

    def __init__(self, meta, row):
        self.meta = row
        self.slug = row["slug"]
        self.cid = row["condition_id"]
        toks = {str(t.get("outcome", "")).lower(): t.get("token_id") for t in row.get("tokens") or []}
        self.tok_y, self.tok_n = toks.get("yes"), toks.get("no")
        self.pool = float(row["rate_per_day"]) if "rate_per_day" in row else float(row.get("pool") or 0)
        self.min_size = float(row.get("min_size") or row.get("rewards_min_size") or 20)
        self.band = 4.5   # rewards_max_spread fallback (weather = 4.5 cents)
        for _k in ("band_c", "max_spread_c", "rewards_max_spread"):
            if row.get(_k) is not None:
                self.band = float(row[_k])
                break
        self.event = row.get("event_slug") or self.slug.rsplit("-", 2)[0]
        self.end_dt = None
        for key in ("end_date", "end"):
            raw = row.get(key)
            if raw:
                try:
                    dt = datetime.datetime.fromisoformat(str(raw).replace(" ", "T"))
                    self.end_dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
                    break
                except ValueError:
                    pass
        self.yes_bid = self.no_bid = self.yes_ask = self.no_ask = None
        self.inv_y = self.inv_n = 0.0
        self.cost_y = self.cost_n = 0.0
        self.fills = []
        self.samples = []
        self.state = "idle"
        self.settled_at = None
        self.settle_price = None
        self.min_ask_y = self.min_ask_n = None
        self.max_bid_y = self.max_bid_n = None
        self.queue_behind_y = self.queue_behind_n = 0.0
        self.last_reprice_mid = None
        self.settle_cd = 0.0
        self.capital_blocked = False

    def hours_to_end(self):
        if not self.end_dt:
            return None
        return (self.end_dt - _now()).total_seconds() / 3600.0


class DryRun:
    def __init__(self, args):
        self.a = args
        self.markets: dict[str, Market] = {}
        self.cash = args.budget
        self.reserve = args.budget * args.reserve
        self.start = time.time()          # session origin (survives resume)
        self.chunk_start = time.time()    # this invocation's deadline anchor
        self.ticks = 0
        self.stopped = False
        self.resumed_from = None
        self.stop_reason = None
        self.errors = collections.Counter()
        self.log_path = f"{args.out}.jsonl"
        self.sum_path = f"{args.out}.summary.json"
        self.prog_path = f"{args.out}.progress.jsonl"
        self.rep_path = f"{args.out}.report.md"
        self.state_path = args.state or f"{args.out}.state.json"
        resumed = False
        if args.resume and os.path.exists(self.state_path):
            resumed = self._restore()
        if not resumed:
            for pth in (self.log_path, self.sum_path, self.rep_path, self.prog_path):
                if os.path.exists(pth):
                    os.remove(pth)
        self.forgone_merge = getattr(self, "forgone_merge", 0.0)
        if not resumed:
            self._pick_initial()

    # ── market selection ────────────────────────────────────────────────
    touch_skipped = 0

    STATE_SCHEMA = 3

    def checkpoint(self):
        """Atomic, restorable snapshot. Free hosts restart; this makes that cheap."""
        st = {"schema": self.STATE_SCHEMA, "start": self.start, "ticks": self.ticks,
              "cash": self.cash, "forgone_merge": self.forgone_merge,
              "touch_skipped": self.touch_skipped, "errors": dict(self.errors),
              "as_of": _iso(time.time()),
              "args": {k: v for k, v in vars(self.a).items()
                       if isinstance(v, (int, float, str, bool, type(None)))},
              "markets": [self._dump_market(m) for m in self.markets.values()]}
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(st, fh)
        os.replace(tmp, self.state_path)

    def _dump_market(self, m):
        d = {}
        for k in m.__slots__:
            v = getattr(m, k)
            if k == "end_dt":
                v = v.isoformat() if v else None
            elif k == "samples":
                v = v[-4000:]          # cap: ~2 days at 30s ticks
            d[k] = v
        return d

    def _restore(self):
        try:
            with open(self.state_path) as fh:
                st = json.load(fh)
        except (OSError, ValueError) as exc:
            _log(self.log_path, {"event": "resume_failed", "err": str(exc)})
            return False
        if st.get("schema") != self.STATE_SCHEMA:
            _log(self.log_path, {"event": "resume_failed",
                                 "err": f"schema {st.get('schema')} != {self.STATE_SCHEMA}"})
            return False
        self.start = st["start"]
        self.ticks = st["ticks"]
        self.cash = st["cash"]
        self.forgone_merge = st.get("forgone_merge", 0.0)
        self.touch_skipped = st.get("touch_skipped", 0)
        self.errors = st.get("errors") or self.errors
        self.resumed_from = st.get("as_of")
        self.markets = {}
        for d in st.get("markets") or []:
            meta = d.get("meta") or {}
            m = Market(meta, meta)
            for k, v in d.items():
                if k == "meta" or not hasattr(m, k):
                    continue
                if k == "end_dt" and v:
                    try:
                        v = datetime.datetime.fromisoformat(v)
                    except ValueError:
                        v = None
                setattr(m, k, v)
            # Resting orders are stale after a restart: on a real venue they would
            # have been cancelled with the session. Drop them, keep the inventory.
            m.yes_bid = m.no_bid = m.yes_ask = m.no_ask = None
            m.min_ask_y = m.min_ask_n = m.max_bid_y = m.max_bid_n = None
            self.markets[m.slug] = m
        _log(self.log_path, {"event": "resumed", "from": self.resumed_from,
                             "ticks": self.ticks, "cash": round(self.cash, 2),
                             "markets": len(self.markets)})
        return True

    def _pick_initial(self):
        rows = rivals.survey(self.a.tag, self.a.max_days, self.a.max_capital, self.a.delta,
                             self.a.top, self.a.halt_hours, self.a.plan_rivals, self.a.pool,
                             self.a.min_quotable_hours)
        chosen, used, spendable = rivals.pick(rows, self.a.budget, self.a.reserve,
                                             self.a.plan_rivals)
        n_slots = int(spendable / (self.a.max_capital or 1)) or len(chosen)
        chosen = self._prefer_soonest_resolution(chosen)
        for row in chosen[:n_slots]:
            self._add(row)
        _log(self.log_path, {"event": "session_start", "budget": self.a.budget,
                            "reserve": self.reserve, "spendable": spendable,
                            "markets": [m.slug for m in self.markets.values()],
                            "delta_c": self.a.delta, "halt_hours": self.a.halt_hours,
                            "tick_s": self.a.tick, "duration_h": self.a.duration_hours,
                            "price_improve": self.a.price_improve,
                            "allow_merge": self.a.allow_merge,
                            "assumptions": "see pmarb/dryrun.py module docstring"})

    def _prefer_soonest_resolution(self, rows):
        """Reorder so markets resolving INSIDE the session come first.

        Soft preference, never a hard filter: dropping everything beyond the
        horizon can leave zero markets. Rationale: the 2026-12-02 run recorded
        ``settled: []`` in all three windows, so the dominant risk of this
        strategy -- holding inventory to resolution -- was never exercised.
        """
        if not self.a.resolve_within_hours:
            return rows
        h = self.a.resolve_within_hours
        near = [r for r in rows if (r.get("hours_to_end") or 1e9) <= h]
        far = [r for r in rows if (r.get("hours_to_end") or 1e9) > h]
        near.sort(key=lambda r: r.get("hours_to_end") or 1e9)
        far.sort(key=lambda r: r.get("hours_to_end") or 1e9)
        _log(self.log_path, {"event": "resolution_preference", "within_hours": h,
                             "near": len(near), "far": len(far),
                             "near_hours_to_end": [round(r.get("hours_to_end") or -1, 2)
                                                   for r in near[:8]]})
        return near + far

    def _add(self, row):
        if row["slug"] in self.markets:
            return False
        m = Market(row, row)
        if not (m.tok_y and m.tok_n):
            return False
        self.markets[m.slug] = m
        return True

    def _repick(self):
        """Replace halted/resolved markets, one per event, within the budget."""
        used_events = {m.event for m in self.markets.values() if m.state in ("quoting", "holding", "idle")}
        free = self.cash - self.reserve
        if free < self.a.max_capital:
            return
        rows = rivals.survey(self.a.tag, self.a.max_days, self.a.max_capital, self.a.delta,
                             self.a.top * 2, self.a.halt_hours, self.a.plan_rivals,
                             self.a.pool, max(self.a.min_quotable_hours, 4.0))
        rows = self._prefer_soonest_resolution(rows)
        added = []
        for r in rows:
            if free < self.a.max_capital:
                break
            if r["slug"] in self.markets or r.get("event_slug") in used_events:
                continue
            if self._add(r):
                used_events.add(r.get("event_slug"))
                free -= self.a.max_capital
                added.append(r["slug"])
        if added:
            _log(self.log_path, {"event": "repick", "added": added})

    # ── capital ─────────────────────────────────────────────────────────
    @property
    def locked(self):
        """Collateral tied up in resting BUY orders."""
        tot = 0.0
        for m in self.markets.values():
            if m.yes_bid:
                tot += m.yes_bid[0] * m.yes_bid[1]
            if m.no_bid:
                tot += m.no_bid[0] * m.no_bid[1]
        return tot

    @property
    def inventory_cost(self):
        return sum(m.cost_y + m.cost_n for m in self.markets.values())

    @property
    def available(self):
        return max(0.0, self.cash - self.reserve - self.locked)

    # ── settlement ──────────────────────────────────────────────────────
    def _settle(self, m):
        try:
            url = GAMMA + "/markets?" + urllib.parse.urlencode({"slug": m.slug})
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                rows = json.loads(r.read())
        except Exception as exc:  # noqa: BLE001
            _log(self.log_path, {"event": "settle_lookup_failed", "slug": m.slug, "err": str(exc)})
            return
        if not rows:
            return
        g = rows[0]
        if not g.get("closed"):
            return
        try:
            prices = json.loads(g.get("outcomePrices") or "[]")
            yes = float(prices[0]) if prices else None
        except (ValueError, TypeError, IndexError):
            yes = None
        if yes is None:
            return
        m.state = "settled"
        m.settled_at = _iso(time.time())
        m.settle_price = yes
        pnl = m.inv_y * yes + m.inv_n * (1.0 - yes)
        proceeds = pnl
        self.cash += proceeds
        _log(self.log_path, {"event": "settled", "slug": m.slug, "yes_price": yes,
                            "inv_yes": m.inv_y, "inv_no": m.inv_n,
                            "cost_basis": round(m.cost_y + m.cost_n, 4),
                            "proceeds": round(proceeds, 4),
                            "pnl": round(proceeds - (m.cost_y + m.cost_n), 4)})
        m.inv_y = m.inv_n = 0.0
        m.cost_y = m.cost_n = 0.0
        m.yes_bid = m.no_bid = m.yes_ask = m.no_ask = None

    # ── one tick ────────────────────────────────────────────────────────
    def tick(self):
        self.ticks += 1
        tok = [t for m in self.markets.values() for t in (m.tok_y, m.tok_n) if t]
        books = feed.get_books(tok)
        for m in list(self.markets.values()):
            by, bn = books.get(m.tok_y), books.get(m.tok_n)
            if not by or not bn or not by.get("bids") or not by.get("asks"):
                # An empty/unfetchable book is normal overnight. Only ask Gamma
                # whether the market actually closed, and at most every 10 min.
                if m.state != "settled" and time.time() - m.settle_cd > 600:
                    m.settle_cd = time.time()
                    self._settle(m)
                continue
            self._step_market(m, by, bn)
        if self.a.repick_minutes and self.ticks % max(1, int(self.a.repick_minutes * 60 / self.a.tick)) == 0:
            self._repick()
        if self.ticks % max(1, int(self.a.summary_minutes * 60 / self.a.tick)) == 0:
            self.write_summary()

    def _step_market(self, m, by, bn):
        tick = by.get("tick") or 0.01
        d = self.a.delta / 100.0
        bid_y, ask_y = by["bids"][0][0], by["asks"][0][0]
        bid_n, ask_n = bn["bids"][0][0], bn["asks"][0][0]
        mid = (bid_y + ask_y) / 2.0
        spread_c = (ask_y - bid_y) * 100.0
        hte = m.hours_to_end()
        halted = hte is not None and hte <= self.a.halt_hours
        strict = maker.adjusted_mid(by, bn, m.min_size, m.band)[1] if m.band else True
        quotable = (spread_c <= m.band and strict and 0.05 <= mid <= 0.95 and not halted
                    and m.state != "settled")

        # track extremes since posting, for the fill model
        m.min_ask_y = ask_y if m.min_ask_y is None else min(m.min_ask_y, ask_y)
        m.min_ask_n = ask_n if m.min_ask_n is None else min(m.min_ask_n, ask_n)
        m.max_bid_y = bid_y if m.max_bid_y is None else max(m.max_bid_y, bid_y)
        m.max_bid_n = bid_n if m.max_bid_n is None else max(m.max_bid_n, bid_n)

        # ── fills on resting BUY legs ──
        for leg in ("y", "n"):
            order = m.yes_bid if leg == "y" else m.no_bid
            if not order:
                continue
            px, sz, posted = order[0], order[1], order[2]
            best_ask = m.min_ask_y if leg == "y" else m.min_ask_n
            ahead = m.queue_behind_y if leg == "y" else m.queue_behind_n
            if best_ask is None:
                continue
            if best_ask < px - 1e-9:
                # The ask traded strictly through our price: we cannot have been
                # skipped, so this is a real fill regardless of queue position.
                self._fill(m, leg, px, sz, posted, mid, "buy")
            elif best_ask <= px + 1e-9 and ahead < sz:
                # The ask only touched our price. Credit it only when we were at
                # or near the front of the queue; otherwise it is not our fill.
                self._fill(m, leg, px, sz, posted, mid, "buy")
            elif best_ask <= px + 1e-9:
                self.touch_skipped += 1
                _log(self.log_path, {"event": "touch_no_fill", "slug": m.slug, "leg": leg,
                                     "bid": px, "best_ask": best_ask,
                                     "queue_ahead": round(ahead, 1), "size": sz})

        # ── fills on resting SELL exits ──
        for leg in ("y", "n"):
            order = m.yes_ask if leg == "y" else m.no_ask
            if not order:
                continue
            px, sz, posted = order[0], order[1], order[2]
            if (m.max_bid_y if leg == "y" else m.max_bid_n) >= px - 1e-9:
                self._fill(m, leg, px, sz, posted, mid, "sell")

        # ── merge (OFF by default: poly-maker does not implement it for sig_type=3) ──
        pairs = min(m.inv_y, m.inv_n)
        if pairs > 0:
            if self.a.allow_merge:
                self.cash += pairs * 1.0
                m.inv_y -= pairs
                m.inv_n -= pairs
                m.cost_y = m.cost_n = 0.0
                _log(self.log_path, {"event": "merge", "slug": m.slug, "pairs": pairs})
            else:
                self.forgone_merge += 0.0  # tracked at report time instead

        # ── quoting decisions ──
        if halted or m.state == "settled":
            if m.yes_bid or m.no_bid:
                _log(self.log_path, {"event": "halt_cancel", "slug": m.slug,
                                     "reason": "halt_window" if halted else "settled",
                                     "hours_to_end": round(hte, 2) if hte else None})
                m.yes_bid = m.no_bid = None
            m.state = "holding" if (m.inv_y or m.inv_n) else "halted"
            self._maybe_exit(m, mid, tick, by, bn)
        elif quotable:
            self._maybe_quote(m, mid, tick, d, by, bn)
            # Состояние должно описывать факт, а не намерение: награда начисляется
            # только при ОБЕих ногах нужного размера.
            if m.yes_bid and m.no_bid:
                m.state = "quoting"
            elif m.yes_bid or m.no_bid:
                m.state = "one_leg"          # пара разорвана исполнением -> доля 0
            else:
                m.state = ("capital_blocked" if m.capital_blocked else "no_quote")
        else:
            if m.yes_bid or m.no_bid:
                _log(self.log_path, {"event": "unquotable_cancel", "slug": m.slug,
                                     "spread_c": round(spread_c, 2), "band": m.band,
                                     "strict_depth": strict, "mid": round(mid, 4)})
                m.yes_bid = m.no_bid = None
            m.state = "holding" if (m.inv_y or m.inv_n) else "unquotable"
            self._maybe_exit(m, mid, tick, by, bn)

        # ── reward sample ──
        share, sh_delta = self._reward_sample(m, by, bn, mid)
        m.samples.append({"ts": time.time(), "mid": round(mid, 4), "share": share,
                          "share_delta": sh_delta, "quotable": quotable,
                          "spread_c": round(spread_c, 2), "state": m.state})
        self._markouts(m, mid)

        _log(self.log_path, {
            "event": "tick", "slug": m.slug, "mid": round(mid, 4),
            "spread_c": round(spread_c, 2), "band_c": m.band, "quotable": quotable,
            "halted": halted, "hours_to_end": round(hte, 2) if hte else None,
            "state": m.state,
            "bid_yes": m.yes_bid[0] if m.yes_bid else None,
            "bid_no": m.no_bid[0] if m.no_bid else None,
            "ask_yes": m.yes_ask[0] if m.yes_ask else None,
            "ask_no": m.no_ask[0] if m.no_ask else None,
            "inv_yes": m.inv_y, "inv_no": m.inv_n,
            "cost_basis": round(m.cost_y + m.cost_n, 4),
            "share_pct": round(100 * share, 3) if share is not None else None,
            "share_at_delta_pct": round(100 * sh_delta, 3),
            "pool": m.pool, "cash": round(self.cash, 2),
            "locked": round(self.locked, 2), "available": round(self.available, 2),
        })

    def _reward_sample(self, m, by, bn, mid):
        """(actual share, counterfactual share if we rested at mid-delta).

        The second value prices PATCH B: stock poly-maker joins the touch and
        never improves, which costs score because S falls off as ((v-s)/v)^2.
        Reporting both over a long run turns that from an argument into a
        measurement.
        """
        sz = m.min_size
        o1, o2 = maker.book_q(by, bn, mid, m.band, sz)
        comp = maker.q_min(o1, o2, mid)

        def share(s_y, s_n):
            our = maker.q_min(maker.S(m.band, s_y) * sz, maker.S(m.band, s_n) * sz, mid)
            tot = our + comp
            return (our / tot) if tot > 0 else 0.0

        d = self.a.delta
        sh_delta = share(d, d) if m.band and d <= m.band else 0.0
        if not (m.yes_bid and m.no_bid):
            return 0.0, sh_delta
        if m.yes_bid[1] < sz or m.no_bid[1] < sz:
            return 0.0, sh_delta
        return share(abs(mid - m.yes_bid[0]) * 100.0,
                     abs((1 - mid) - m.no_bid[0]) * 100.0), sh_delta

    def _maybe_quote(self, m, mid, tick, d, by, bn):
        """Post or reprice the two-sided BUY quote, ONE LEG AT A TIME.

        Restoring a broken pair must cost one leg, not the whole pair. The
        earlier version always required ``target_y*size + target_n*size``, so
        once a fill removed a leg the market usually could not afford to come
        back and sat one-legged -- earning zero rewards, because Q_min needs
        BOTH sides -- for 52-69% of the time it was labelled "quoting"
        (measured in the 2026-12-02 GitHub Actions run).
        """
        target_y = mid - d
        target_n = (1 - mid) - d
        if not self.a.price_improve:
            # stock poly-maker: join the touch, never improve price (PATCH B absent)
            if by["bids"] and target_y >= by["bids"][0][0]:
                target_y = by["bids"][0][0]
            if bn["bids"] and target_n >= bn["bids"][0][0]:
                target_n = bn["bids"][0][0]
        # never cross
        if target_y >= by["asks"][0][0]:
            target_y = by["asks"][0][0] - tick
        if target_n >= bn["asks"][0][0]:
            target_n = bn["asks"][0][0] - tick
        target_y = round(max(tick, round(target_y / tick) * tick), 4)
        target_n = round(max(tick, round(target_n / tick) * tick), 4)

        size = m.min_size
        drift = self.a.reprice_ticks * tick
        # A MISSING leg always needs reposting (no drift test): that is what makes
        # pair repair immediate instead of waiting for the price to move 3 ticks.
        need_y = m.yes_bid is None or abs(m.yes_bid[0] - target_y) >= drift
        need_n = m.no_bid is None or abs(m.no_bid[0] - target_n) >= drift
        if not (need_y or need_n):
            return

        # FIFO: everyone resting at or above our price was there first.
        q_y = sum(sz for px, sz in by["bids"] if px >= target_y - 1e-9)
        q_n = sum(sz for px, sz in bn["bids"] if px >= target_n - 1e-9)

        def net_cost(legs):
            """New collateral minus collateral freed by the legs we replace.

            ``available`` already subtracts the currently locked legs, so the
            affordability test is ``new - released <= available``.
            """
            new = (target_y * size if "y" in legs else 0.0) + \
                  (target_n * size if "n" in legs else 0.0)
            rel = (m.yes_bid[0] * m.yes_bid[1] if ("y" in legs and m.yes_bid) else 0.0) + \
                  (m.no_bid[0] * m.no_bid[1] if ("n" in legs and m.no_bid) else 0.0)
            return new - rel

        # Try the fullest plan first, then fall back to a single leg. Restoring a
        # missing leg outranks repricing a stale one: only a complete pair scores.
        plans = []
        if need_y and need_n:
            plans.append(("yn", ("y", "n")))
        if need_y:
            plans.append(("y", ("y",)))
        if need_n:
            plans.append(("n", ("n",)))

        for legs_name, legs in plans:
            cost = net_cost(legs)
            if cost > self.available + 1e-9:
                continue
            prev = (m.yes_bid[0] if m.yes_bid else None,
                    m.no_bid[0] if m.no_bid else None)
            if "y" in legs:
                m.yes_bid = (target_y, size, time.time())
                m.min_ask_y = None
                m.queue_behind_y = q_y
            if "n" in legs:
                m.no_bid = (target_n, size, time.time())
                m.min_ask_n = None
                m.queue_behind_n = q_n
            m.capital_blocked = False
            _log(self.log_path, {"event": "quote", "slug": m.slug, "legs": legs_name,
                                 "bid_yes": m.yes_bid[0] if m.yes_bid else None,
                                 "bid_no": m.no_bid[0] if m.no_bid else None,
                                 "size": size, "net_capital": round(cost, 2),
                                 "prev": prev,
                                 "queue_ahead_yes": round(q_y, 1),
                                 "queue_ahead_no": round(q_n, 1),
                                 "pair_complete": bool(m.yes_bid and m.no_bid),
                                 "price_improve": self.a.price_improve})
            return

        m.capital_blocked = True
        _log(self.log_path, {"event": "capital_short", "slug": m.slug,
                             "need": round(net_cost(plans[0][1]), 2),
                             "available": round(self.available, 2),
                             "one_leg": bool(m.yes_bid) != bool(m.no_bid),
                             "pair_was_broken": not (m.yes_bid and m.no_bid)})

    def _maybe_exit(self, m, mid, tick, by, bn):
        """Post maker SELL exits for inventory (never cross down through the bid)."""
        for leg, inv, book in (("y", m.inv_y, by), ("n", m.inv_n, bn)):
            if inv < m.min_size:
                continue
            fv = mid if leg == "y" else 1 - mid
            target = fv + self.a.delta / 100.0
            if book["bids"]:
                target = max(target, book["bids"][0][0] + tick)
                target = min(target, book["bids"][0][0] + 3 * tick)
            target = round(target / tick) * tick
            order = m.yes_ask if leg == "y" else m.no_ask
            if order and abs(order[0] - target) < self.a.reprice_ticks * tick:
                continue
            size = int(inv * 100) / 100.0
            if leg == "y":
                m.yes_ask = (target, size, time.time())
            else:
                m.no_ask = (target, size, time.time())
            m.max_bid_y = m.max_bid_n = None
            _log(self.log_path, {"event": "exit_quote", "slug": m.slug, "leg": leg,
                                 "price": target, "size": size})

    def _fill(self, m, leg, px, sz, posted, mid, side):
        now = time.time()
        if side == "buy":
            if leg == "y":
                m.inv_y += sz
                m.cost_y += px * sz
                m.yes_bid = None
            else:
                m.inv_n += sz
                m.cost_n += px * sz
                m.no_bid = None
            # the buy consumes collateral: `locked` drops when the resting order is
            # removed, so cash must drop by the same amount or the budget is double-counted
            self.cash -= px * sz
        else:
            proceeds = px * sz
            self.cash += proceeds
            if leg == "y":
                m.inv_y = max(0.0, m.inv_y - sz)
                m.cost_y = 0.0 if m.inv_y <= 0 else m.cost_y * (m.inv_y / (m.inv_y + sz))
                m.yes_ask = None
            else:
                m.inv_n = max(0.0, m.inv_n - sz)
                m.cost_n = 0.0 if m.inv_n <= 0 else m.cost_n * (m.inv_n / (m.inv_n + sz))
                m.no_ask = None
        rec = {"side": side, "leg": "YES" if leg == "y" else "NO", "price": px, "size": sz,
               "ts": now, "mid_at_fill": round(mid, 4), "rested_s": round(now - posted, 1),
               "queue_ahead": round(m.queue_behind_y if leg == "y" else m.queue_behind_n, 1),
               "markout_5m": None, "slug": m.slug}
        m.fills.append(rec)
        _log(self.log_path, {"event": "fill", **rec})

    def _markouts(self, m, mid):
        for f in m.fills:
            if f["markout_5m"] is not None or time.time() - f["ts"] < 300:
                continue
            move = mid - f["mid_at_fill"]
            # we BOUGHT: a rise is favorable. We SOLD: a fall is favorable.
            signed = move if f["side"] == "buy" else -move
            f["markout_5m"] = round(signed * 100.0, 3)  # in cents
            _log(self.log_path, {"event": "markout", "slug": m.slug, "side": f["side"],
                                 "leg": f["leg"], "price": f["price"],
                                 "markout_c": f["markout_5m"],
                                 "queue_ahead": f["queue_ahead"]})

    # ── reporting ───────────────────────────────────────────────────────
    def stats(self):
        fills = [f for m in self.markets.values() for f in m.fills]
        mos = [f["markout_5m"] for f in fills if f["markout_5m"] is not None]
        mos.sort()
        # True median. The previous mos[len(mos)//2] took the UPPER of the two
        # middle values for an even count, which is anti-conservative for the
        # RUNBOOK stop gate ("median markout worse than -0.5c"): on
        # [-4, -0.6, -0.5, 0] it reported -0.5 (gate passes) instead of the real
        # median -0.55 (gate should trip). Safety thresholds must not flatter.
        med = statistics.median(mos) if mos else None

        # Bracket the markout by queue position. A fill credited while more
        # shares sat ahead of us than our own size is model optimism, not a
        # trade we would have received. Reporting both bounds keeps the
        # adverse-selection verdict honest (2026-12-02 run: stock had a median
        # queue of 52 sh against a 20 sh order, patchb had 1 sh).
        def _front(f):
            qa, sz = f.get("queue_ahead"), f.get("size")
            return qa is not None and sz is not None and qa <= sz
        front = [f for f in fills if _front(f)]
        mos_f = sorted(f["markout_5m"] for f in front if f.get("markout_5m") is not None)

        # Quoting coverage: fraction of samples with a qualifying two-sided quote.
        # This -- not the "quoting" state label -- is what earns rewards.
        n_samp = n_live = 0
        buckets = {}
        for m in self.markets.values():
            for sm in m.samples:
                n_samp += 1
                live = (sm["share"] or 0.0) > 0
                n_live += 1 if live else 0
                k = round(sm["ts"] / max(1.0, self.a.tick))
                b = buckets.setdefault(k, [0, 0])
                b[0] += 1 if live else 0
                b[1] += 1 if sm.get("state") == "quoting" else 0
        avg_live = sum(b[0] for b in buckets.values()) / len(buckets) if buckets else 0.0
        avg_state = sum(b[1] for b in buckets.values()) / len(buckets) if buckets else 0.0
        reward = 0.0
        for m in self.markets.values():
            q = [s["share"] for s in m.samples if s["share"] is not None]
            if q:
                covered = len(q) * self.a.tick / 86400.0
                reward += m.pool * (sum(q) / len(q)) * covered
        # Counterfactual: what PATCH B (rest at mid-delta) would have earned over
        # the SAME time coverage. Only samples where we actually had a qualifying
        # two-sided quote count -- averaging share_delta over every sample (as an
        # earlier version did) implicitly assumes we quote 24/7 with unlimited
        # capital and inflates the number 6-24x. That bug was caught by the
        # 2026-12-02 GitHub Actions run.
        reward_b = 0.0
        dt = self.a.tick / 86400.0
        for m in self.markets.values():
            for sm in m.samples:
                if (sm["share"] or 0.0) > 0:
                    reward_b += m.pool * (sm.get("share_delta") or 0.0) * dt
        inv_val = 0.0
        for m in self.markets.values():
            px = m.settle_price if m.settle_price is not None else (m.samples[-1]["mid"] if m.samples else 0.5)
            inv_val += m.inv_y * px + m.inv_n * (1 - px)
        pairs = sum(min(m.inv_y, m.inv_n) for m in self.markets.values())
        equity = self.cash + inv_val
        return {
            "elapsed_h": round((time.time() - self.start) / 3600.0, 3),
            "chunk_elapsed_h": round((time.time() - self.chunk_start) / 3600.0, 3),
            "resumed_from": self.resumed_from,
            "ticks": self.ticks,
            "markets_tracked": len(self.markets),
            "cash": round(self.cash, 2),
            "locked_in_quotes": round(self.locked, 2),
            "inventory_cost_basis": round(self.inventory_cost, 2),
            "inventory_mark_value": round(inv_val, 2),
            "equity": round(equity, 2),
            "pnl_vs_budget": round(equity - self.a.budget, 2),
            "est_reward_usdc_e": round(reward, 4),
            "est_reward_patch_b_same_coverage": round(reward_b, 4),
            "fills": len(fills),
            "fills_buy": sum(1 for f in fills if f["side"] == "buy"),
            "fills_sell": sum(1 for f in fills if f["side"] == "sell"),
            "touch_no_fill_skips": self.touch_skipped,
            "markouts_observed": len(mos),
            "markout_median_c": med,
            "markout_mean_c": round(sum(mos) / len(mos), 3) if mos else None,
            "markout_min_c": mos[0] if mos else None,
            "fills_front_of_queue": len(front),
            "fills_behind_queue": len(fills) - len(front),
            "markout_median_c_front_only": statistics.median(mos_f) if mos_f else None,
            "markout_mean_c_front_only": round(sum(mos_f) / len(mos_f), 3) if mos_f else None,
            "quoting_coverage_pct": round(100.0 * n_live / n_samp, 2) if n_samp else 0.0,
            "avg_markets_earning": round(avg_live, 2),
            "avg_markets_state_quoting": round(avg_state, 2),
            "matched_pairs_unmerged": pairs,
            "forgone_merge_usd": round(pairs * 1.0, 2) if not self.a.allow_merge else 0.0,
            "trapped_merge_pct_of_budget": round(100.0 * pairs / self.a.budget, 2)
                                          if not self.a.allow_merge else 0.0,
            "net_result_usd": round((equity - self.a.budget) + reward, 4),
            "settled": [m.slug for m in self.markets.values() if m.state == "settled"],
            "settled_count": sum(1 for m in self.markets.values() if m.state == "settled"),
        }

    def write_summary(self):
        s = self.stats()
        s["as_of"] = _iso(time.time())
        with open(self.sum_path, "w") as fh:
            json.dump(s, fh, indent=1)
        # Append-only trajectory: survives a hard kill, unlike the files above.
        keys = ("elapsed_h", "ticks", "markets_tracked", "cash", "locked_in_quotes",
                "inventory_mark_value", "equity", "pnl_vs_budget", "net_result_usd",
                "quoting_coverage_pct", "avg_markets_earning", "settled_count",
                "fills_front_of_queue", "markout_median_c_front_only",
                "est_reward_usdc_e",
                "est_reward_patch_b_same_coverage", "fills", "fills_buy", "fills_sell",
                "markouts_observed", "markout_median_c", "touch_no_fill_skips",
                "matched_pairs_unmerged", "forgone_merge_usd")
        _log(self.prog_path, {k: s.get(k) for k in keys} | {"as_of": s["as_of"],
                                                            "errors": dict(self.errors)})
        self.write_report(s)
        if self.a.heartbeat:
            print(f"[dryrun] t={s['elapsed_h']:.2f}h ticks={s['ticks']} "
                  f"mkts={s['markets_tracked']} cash={s['cash']:.2f} "
                  f"locked={s['locked_in_quotes']:.2f} equity={s['equity']:.2f} "
                  f"fills={s['fills']} rew=${s['est_reward_usdc_e']:.4f} "
                  f"(patchB ${s['est_reward_patch_b_same_coverage']:.4f}) "
                  f"mo_med={s['markout_median_c']} skips={s['touch_no_fill_skips']} "
                  f"cov={s['quoting_coverage_pct']:.0f}% earn={s['avg_markets_earning']:.1f}"
                  f"/{s['avg_markets_state_quoting']:.1f} "
                  f"net=${s['net_result_usd']:.2f} settled={s['settled_count']} "
                  f"err={sum(self.errors.values())}", flush=True)
        try:
            self.checkpoint()
        except Exception as exc:                                    # noqa: BLE001
            _log(self.log_path, {"event": "checkpoint_failed", "err": str(exc)[:200]})
        return s

    def write_report(self, s=None):
        s = s or self.stats()
        L = [f"# Dry-run report — {_iso(time.time())}", "",
             f"Elapsed **{s['elapsed_h']} h**, {s['ticks']} ticks, "
             f"{s['markets_tracked']} markets tracked.", "",
             "| метрика | значение |", "| - | - |"]
        for k, v in s.items():
            if k in ("as_of",):
                continue
            L.append(f"| `{k}` | {v} |")
        # ── автовердикт по числовым порогам RUNBOOK_RU.md §9 ──
        L += ["", "## Вердикт по порогам RUNBOOK", ""]
        V = []
        fills, med = s["fills"], s["markout_median_c"]
        if fills < 30:
            V.append(("⚪", f"markout-гейт **не оценивается**: {fills} исполнений при пороге ≥30. "
                           "Любой вывод о неблагоприятном отборе из этого прогона недействителен."))
        elif med is not None and med < -0.5:
            V.append(("🔴", f"СТОП: медиана markout {med:+.2f}¢ хуже порога −0.5¢ при {fills} исполнениях."))
        else:
            V.append(("🟢", f"markout-гейт пройден: медиана {med:+.2f}¢ при {fills} исполнениях."))
        if s["fills_front_of_queue"]:
            V.append(("ℹ️", f"Скобка по очереди: {s['fills_front_of_queue']} исполнений в фронте "
                            f"(медиана {s['markout_median_c_front_only']:+.2f}¢), "
                            f"{s['fills_behind_queue']} — за очередью больше нашего размера, "
                            "модель засчитала их оптимистично."))
        cov = s["quoting_coverage_pct"]
        if cov < 60:
            V.append(("🔴", f"Покрытие котировкой **{cov:.0f}%** (<60%): капитал или конфигурация "
                            "не дают стоять в рынке. Награды пропорциональны покрытию — "
                            f"фактически работают {s['avg_markets_earning']:.1f} рынка из "
                            f"{s['avg_markets_state_quoting']:.1f} заявленных."))
        else:
            V.append(("🟢", f"Покрытие котировкой {cov:.0f}%."))
        if s["settled_count"] == 0:
            V.append(("🔴", "Ни один рынок не разрешился (`settled_count = 0`): риск удержания "
                            "инвентаря до экспирации **не измерен**. Это главный риск стратегии. "
                            "Нужен `--resolve-within-hours` и более длинное окно."))
        else:
            V.append(("🟢", f"Расчётов рынка: {s['settled_count']}."))
        tr = s["trapped_merge_pct_of_budget"]
        if tr > 15:
            V.append(("🔴", f"Замерзло в несхлопнутых парах {tr:.0f}% бюджета: poly-maker не делает "
                            "merge для `signature_type=3`."))
        elif tr > 0:
            V.append(("🟡", f"Замерзло в несхлопнутых парах {tr:.0f}% бюджета (${s['forgone_merge_usd']:.2f})."))
        net = s["net_result_usd"]
        V.append((("🟢" if net > 0 else "🔴"),
                  f"Итог (награды + торговый P&L): **${net:+.2f}** за {s['elapsed_h']:.2f} ч на "
                  f"${self.a.budget:.0f}. Торговый P&L "
                  f"{'нереализованный' if s['settled_count'] == 0 else 'частично реализован'}."))
        for icon, txt in V:
            L.append(f"- {icon} {txt}")

        L += ["", "## Параметры запуска", "",
              f"- budget `${self.a.budget}`, reserve `{self.a.reserve}` → spendable "
              f"`${self.a.budget * (1 - self.a.reserve):.2f}`",
              f"- delta `{self.a.delta}`¢ (= {self.a.delta / 100 / 0.01:g} тика на погодных рынках)",
              f"- halt_before_hours `{self.a.halt_hours}`, min_quotable_hours `{self.a.min_quotable_hours}`",
              f"- tick `{self.a.tick}s`, repick каждые `{self.a.repick_minutes}` мин",
              f"- price_improve (PATCH B) = **{self.a.price_improve}**, allow_merge = **{self.a.allow_merge}**", "",
              "## Рынки", "",
              "| slug | state | inv YES/NO | cost | fills | samples | avg share | share@δ | pool |",
              "| - | - | - | - | - | - | - | - | - |"]
        for m in self.markets.values():
            sh = [x["share"] for x in m.samples if x["share"] is not None]
            shd = [x.get("share_delta") or 0.0 for x in m.samples]
            avg = (sum(sh) / len(sh)) if sh else 0.0
            avgd = (sum(shd) / len(shd)) if shd else 0.0
            L.append(f"| {m.slug[:46]} | {m.state} | {m.inv_y:.0f}/{m.inv_n:.0f} | "
                     f"${m.cost_y + m.cost_n:.2f} | {len(m.fills)} | {len(m.samples)} | "
                     f"{100 * avg:.2f}% | {100 * avgd:.2f}% | ${m.pool:.0f}/d |")
        L += ["", "## Как читать этот отчёт", "",
              "- `est_reward_usdc_e` — **модельная** награда: `pool × средневзвешенная по времени доля`,"
              " scaled на покрытую часть суток. Не фактическое начисление.",
              "- `markout_median_c` — главный сигнал. Устойчиво отрицательный означает, что"
              " информированные тейкеры снимают тебя, и награда этого не покрывает"
              " (критерий остановки №3 в RUNBOOK_RU.md: медиана < −0.5¢ при ≥30 исполнениях).",
              "- `forgone_merge_usd` — сколько потеряно из-за того, что merge для"
              " signature_type=3 в poly-maker не реализован.",
              "- `queue_ahead` в каждом fill — сколько акций стояло выше твоего бида."
              " Исполнения с большой очередью впереди модель считает оптимистично.",
              "- P&L здесь **торговый** (как `daily_loss_kill` в poly-maker): награды в"
              " `equity` не входят, они в `est_reward_usdc_e` отдельно.", ""]
        with open(self.rep_path, "w") as fh:
            fh.write("\n".join(L))

    # ── loop ────────────────────────────────────────────────────────────
    def run(self):
        def handler(signum, frame):
            self.stopped = True
            _log(self.log_path, {"event": "signal", "signum": signum})
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
        deadline = self.chunk_start + self.a.duration_hours * 3600.0
        target = (self.start + self.a.target_hours * 3600.0) if self.a.target_hours else None
        _log(self.log_path, {"event": "loop_start", "deadline": _iso(deadline),
                             "target": _iso(target) if target else None,
                             "session_elapsed_h": round((time.time() - self.start) / 3600.0, 3)})
        while not self.stopped and time.time() < deadline:
            if target and time.time() >= target:
                self.stop_reason = "target_reached"
                break
            t0 = time.time()
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - keep the session alive
                _log(self.log_path, {"event": "tick_error", "err": f"{type(exc).__name__}: {exc}"})
            nap = max(1.0, self.a.tick - (time.time() - t0))
            for _ in range(int(nap * 4)):
                if self.stopped:
                    break
                time.sleep(0.25)
        s = self.write_summary()
        reason = self.stop_reason or ("signal" if self.stopped else "chunk_duration")
        _log(self.log_path, {"event": "session_end", "reason": reason,
                             **{k: v for k, v in s.items() if k != "as_of"}})
        return s


def main():
    ap = argparse.ArgumentParser(description="Stdlib dry-run harness (no keys, no orders).")
    ap.add_argument("--budget", type=float, default=100.0)
    ap.add_argument("--reserve", type=float, default=0.20)
    ap.add_argument("--delta", type=float, default=1.0, help="half-spread in cents")
    ap.add_argument("--halt-hours", type=float, default=6.0)
    ap.add_argument("--min-quotable-hours", type=float, default=4.0)
    ap.add_argument("--tick", type=float, default=30.0, help="seconds between samples")
    ap.add_argument("--duration-hours", type=float, default=12.0)
    ap.add_argument("--repick-minutes", type=float, default=60.0)
    ap.add_argument("--summary-minutes", type=float, default=5.0)
    ap.add_argument("--reprice-ticks", type=int, default=3)
    ap.add_argument("--tag", default="weather")
    ap.add_argument("--pool", type=int, default=60)
    ap.add_argument("--top", type=int, default=14)
    ap.add_argument("--max-days", type=float, default=2.0)
    ap.add_argument("--max-capital", type=float, default=24.0)
    ap.add_argument("--plan-rivals", type=int, default=3)
    ap.add_argument("--price-improve", action="store_true",
                    help="apply PATCH B semantics (bid up to fair value instead of joining the touch)")
    ap.add_argument("--allow-merge", action="store_true",
                    help="let matched YES+NO pairs collapse to $1 (poly-maker CANNOT do this for sig_type=3)")
    ap.add_argument("--resolve-within-hours", type=float, default=None,
                    help="prefer markets resolving within this many hours so the "
                         "session actually exercises settlement (the 2026-12-02 run "
                         "recorded zero settlements, leaving inventory-to-expiry "
                         "risk unmeasured). Soft preference: never drops markets.")
    ap.add_argument("--out", default="dryrun")
    ap.add_argument("--state", default=None,
                    help="checkpoint path (default: {out}.state.json)")
    ap.add_argument("--target-hours", type=float, default=None,
                    help="stop once the CUMULATIVE session (across resumes) reaches "
                         "this many hours. Lets a host with a per-job time cap "
                         "(e.g. GitHub Actions: 6h) deliver a longer session in chunks.")
    ap.add_argument("--heartbeat", action="store_true", default=True,
                    help="print a one-line progress summary to stdout on every "
                         "summary write (useful in CI live logs)")
    ap.add_argument("--no-heartbeat", dest="heartbeat", action="store_false")
    ap.add_argument("--resume", action="store_true",
                    help="continue from the checkpoint instead of starting fresh; "
                         "appends to the existing logs")
    a = ap.parse_args()
    DryRun(a).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
