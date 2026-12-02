"""Where the edge actually is, once mechanical arbitrage is gone.

Screens (all fee-aware and depth-aware, all read-only):
  carry   - buy the near-certain leg, hold to redemption; annualised yield
  rewards - maker liquidity-reward programs (makers pay zero taker fees)
  spread  - wide spreads vs. fee cost: room to quote profitably
  watch   - tightest complete-set / negRisk baskets (flip monitor)
"""
import json, gzip, datetime as dt

NOW = dt.datetime.now(dt.timezone.utc)
SETTLE_LAG_DAYS = 2.0          # UMA proposal + liveness after the event date


def load(path="snapshot.json.gz"):
    d = json.load(gzip.open(path, "rt"))
    d["by_id"] = {m["id"]: m for m in d["markets"]}
    return d


def _days(m, lag=True):
    try:
        e = dt.datetime.fromisoformat(m["end"].replace("Z", "+00:00"))
    except Exception:
        return None
    return max((e - NOW).total_seconds() / 86400.0, 0.2) + (SETTLE_LAG_DAYS if lag else 0.0)


def _fee(r, p):
    return r * p * (1 - p)


def carry(d, min_ask=0.97, max_days=45, min_capital=200.0, top=40):
    """Buy a favourite at the ask, redeem at $1. NOT risk-free: tail + dispute risk."""
    out = []
    for m in d["markets"]:
        days = _days(m)
        if days is None or days > max_days + SETTLE_LAG_DAYS:
            continue
        for side, tok in (("YES", m["yes"]), ("NO", m["no"])):
            b = d["books"].get(tok)
            if not b or not b["asks"]:
                continue
            a, sz = b["asks"][0]
            if not (min_ask <= a < 0.9995):
                continue
            # size limited by top level and by a $25k per-position sanity cap
            q = min(sz, 25000.0 / a)
            cost = q * (a + _fee(m["fee_rate"], a))
            if cost < min_capital:
                continue
            profit = q - cost
            y = profit / cost
            out.append({"event": m["event_title"], "leg": f"{side} {m['group']}".strip(),
                        "ask": a, "shares": q, "capital": cost, "profit": profit,
                        "yield_pct": 100 * y, "days": days, "apr_pct": 100 * y * 365 / days,
                        "fee_rate": m["fee_rate"], "vol24": m["vol24"],
                        "url": f"https://polymarket.com/event/{m['event_slug']}",
                        "question": m["question"], "risk": "resolution/tail"})
    out.sort(key=lambda x: -x["apr_pct"])
    return out[:top]


def rewards(d, top=40):
    """Markets paying daily liquidity rewards. Makers pay no taker fee."""
    out = []
    for m in d["markets"]:
        if m.get("rewards_daily", 0) <= 0:
            continue
        by, bn = d["books"].get(m["yes"]), d["books"].get(m["no"])
        if not by or not by["bids"] or not by["asks"]:
            continue
        bid, ask = by["bids"][0][0], by["asks"][0][0]
        mid = (bid + ask) / 2
        maxsp = (m.get("rewards_max_spread") or 0) / 100.0
        # existing depth already inside the qualifying spread band (competition)
        comp = sum(s for p, s in by["bids"] if mid - p <= maxsp) + \
               sum(s for p, s in by["asks"] if p - mid <= maxsp)
        minsz = m.get("rewards_min_size") or 0
        share = minsz / (comp + minsz) if comp + minsz > 0 else 0
        out.append({"event": m["event_title"], "leg": m["group"] or m["question"][:40],
                    "daily_usd": m["rewards_daily"], "min_size": minsz,
                    "max_spread_c": m.get("rewards_max_spread"), "spread_c": round((ask - bid) * 100, 3),
                    "competing_shares": comp, "est_share_pct": 100 * share,
                    "est_daily_usd": m["rewards_daily"] * share,
                    "quote_capital": minsz * mid, "fee_rate": m["fee_rate"], "vol24": m["vol24"],
                    "cold_market": (ask - bid) > 3 * maxsp if maxsp else False,
                    "mid": round(mid, 4), "bid": bid, "ask": ask,
                    "url": f"https://polymarket.com/event/{m['event_slug']}"})
    out.sort(key=lambda x: (-x["daily_usd"], x["spread_c"]))
    return out[:top]


def spreads(d, top=40):
    """Wide spread relative to the round-trip taker fee: quoting room."""
    out = []
    for m in d["markets"]:
        if m["vol24"] < 20000:
            continue
        b = d["books"].get(m["yes"])
        if not b or not b["bids"] or not b["asks"]:
            continue
        bid, ask = b["bids"][0][0], b["asks"][0][0]
        mid = (bid + ask) / 2
        if not (0.05 < mid < 0.95):
            continue
        sp = ask - bid
        rt_fee = 2 * _fee(m["fee_rate"], mid)
        if sp <= rt_fee:
            continue
        out.append({"event": m["event_title"], "leg": m["group"] or m["question"][:40],
                    "bid": bid, "ask": ask, "spread_c": round(sp * 100, 3),
                    "taker_rt_fee_c": round(rt_fee * 100, 3),
                    "maker_room_c": round((sp - rt_fee) * 100, 3),
                    "vol24": m["vol24"], "fee_rate": m["fee_rate"],
                    "rewards_daily": m.get("rewards_daily", 0),
                    "url": f"https://polymarket.com/event/{m['event_slug']}"})
    out.sort(key=lambda x: -(x["maker_room_c"] * min(x["vol24"], 5e6)))
    return out[:top]


def watch(d, top=25):
    """Tightest baskets: how close the market is to a real arbitrage."""
    out = []
    for m in d["markets"]:
        by, bn = d["books"].get(m["yes"]), d["books"].get(m["no"])
        if not by or not bn or not by["asks"] or not bn["asks"]:
            continue
        ay, an = by["asks"][0][0], bn["asks"][0][0]
        r = m["fee_rate"]
        net = 1 - (ay + _fee(r, ay)) - (an + _fee(r, an))
        out.append({"kind": "binary complete set", "event": m["event_title"],
                    "leg": m["group"], "net_bps": 10000 * net, "fee_rate": r,
                    "url": f"https://polymarket.com/event/{m['event_slug']}"})
    for gids in d["groups"]:
        g = [d["by_id"][i] for i in gids]
        bs = [d["books"].get(m["yes"]) for m in g]
        if any(not b or not b["bids"] for b in bs):
            continue
        net = sum(b["bids"][0][0] - _fee(m["fee_rate"], b["bids"][0][0]) for b, m in zip(bs, g)) - 1
        out.append({"kind": f"negRisk short-YES ({len(g)} legs)", "event": g[0]["event_title"],
                    "leg": "", "net_bps": 10000 * net, "fee_rate": max(m["fee_rate"] for m in g),
                    "url": f"https://polymarket.com/event/{g[0]['event_slug']}"})
    out.sort(key=lambda x: -x["net_bps"])
    return out[:top]


def build():
    d = load()
    res = {"carry": carry(d), "rewards": rewards(d), "spreads": spreads(d), "watch": watch(d)}
    json.dump(res, open("insights.json", "w"), indent=1)
    return res


if __name__ == "__main__":
    r = build()
    for k, v in r.items():
        print(f"\n===== {k.upper()} ({len(v)}) =====")
        for x in v[:8]:
            if k == "carry":
                print(f"  APR {x['apr_pct']:7.1f}%  {x['yield_pct']:.3f}% in {x['days']:.1f}d  ask {x['ask']}  ${x['capital']:>9,.0f} -> ${x['profit']:>7,.2f}  fee {x['fee_rate']}  {x['event'][:38]} | {x['leg'][:22]}")
            elif k == "rewards":
                print(f"  ${x['daily_usd']:>6,.0f}/day pool  est ${x['est_daily_usd']:>7,.2f}/day  min {x['min_size']:>6,.0f} sh  spread {x['spread_c']}c (max {x['max_spread_c']}c)  {x['event'][:36]} | {x['leg'][:20]}")
            elif k == "spreads":
                print(f"  room {x['maker_room_c']:>6.2f}c  spread {x['spread_c']:>6.2f}c  vol24 ${x['vol24']:>10,.0f}  {x['event'][:38]} | {x['leg'][:22]}")
            else:
                print(f"  {x['net_bps']:>8.2f} bps  {x['kind']:26s} {x['event'][:44]} {x['leg'][:18]}")
