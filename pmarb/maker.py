"""Maker economics: what you actually earn posting passive quotes on Polymarket.

Implements the published Liquidity Rewards scoring rule exactly:

    S(v,s) = ((v - s) / v)^2                      v = max spread (cents), s = your distance (cents)
    Q_one  = sum(S * YES bid size) + sum(S * NO ask size)
    Q_two  = sum(S * YES ask size) + sum(S * NO bid size)
    Q_min  = max(min(Q_one,Q_two), max(Q_one,Q_two)/3)   if mid in [0.10,0.90]
             min(Q_one,Q_two)                            otherwise
    reward = (your Q_min / total Q_min) * rate_per_day, sampled 1/min, paid daily

Key structural fact this exploits: a BID on NO at price p is economically an ASK
on YES at 1-p. So you can post genuinely TWO-SIDED liquidity using two BUY
orders and nothing but cash - no inventory, no shorting, no borrow.

    buy YES @ mid-d  and  buy NO @ (1-mid)-d
    both fill  -> you hold a complete set costing 1-2d, redeemable for $1.

Competitor Q is aggregated from the whole visible book, which OVERSTATES the
denominator (min of sums >= sum of mins), so the share estimate is conservative.
"""
import json, urllib.request, urllib.parse, math
from . import feed

CLOB = feed.CLOB


def reward_markets(pages=3, page_size=100):
    out, cur = [], None
    for _ in range(pages):
        q = {"order_by": "rate_per_day", "position": "DESC", "page_size": page_size}
        if cur:
            q["next_cursor"] = cur
        d = feed._req(f"{CLOB}/rewards/markets/multi?" + urllib.parse.urlencode(q))
        out += d.get("data", [])
        cur = d.get("next_cursor")
        if not cur or cur == "LTE=":
            break
    return out


def S(v, s):
    """Quadratic position score. s in cents from the adjusted midpoint."""
    if v <= 0 or s < 0 or s > v:
        return 0.0
    return ((v - s) / v) ** 2


def adjusted_mid(book_y, book_n, min_size, v=None):
    """Raw touch midpoint + a real-depth test.

    Do NOT size-filter before taking the midpoint: a 19-share dust ask at 0.10
    sitting above a 0.05 bid and below a 0.95 wall makes a size-filtered mid of
    0.50 for a 5% event. Use the actual touch, then demand that BOTH sides can
    really trade the minimum size inside the qualifying band.
    """
    if not book_y.get("bids") or not book_y.get("asks"):
        return None, False
    bid, ask = book_y["bids"][0][0], book_y["asks"][0][0]
    mid = (bid + ask) / 2
    if v is None:
        return mid, True
    band = v / 100.0
    bd = sum(s for p, s in book_y["bids"] if mid - p <= band)
    ad = sum(s for p, s in book_y["asks"] if p - mid <= band)
    return mid, (bd >= min_size and ad >= min_size)


def q_min(q_one, q_two, mid):
    if 0.10 <= mid <= 0.90:
        return max(min(q_one, q_two), max(q_one, q_two) / 3.0)
    return min(q_one, q_two)


def book_q(book_y, book_n, mid, v, min_size):
    """Aggregate Q_one / Q_two of everything already resting in the band."""
    mid_n = 1.0 - mid
    one = two = 0.0
    for p, s in book_y.get("bids", []):
        if s >= min_size:
            one += S(v, (mid - p) * 100) * s
    for p, s in book_y.get("asks", []):
        if s >= min_size:
            two += S(v, (p - mid) * 100) * s
    for p, s in book_n.get("bids", []):
        if s >= min_size:
            two += S(v, (mid_n - p) * 100) * s
    for p, s in book_n.get("asks", []):
        if s >= min_size:
            one += S(v, (p - mid_n) * 100) * s
    return one, two


def plan(mkt, book_y, book_n, offset_c=1.0, size=None):
    """Price a two-sided BUY-only quote and estimate its daily reward."""
    v = float(mkt.get("rewards_max_spread") or 0)
    min_size = float(mkt.get("rewards_min_size") or 0)
    rate = sum(float(c.get("rate_per_day") or 0) for c in (mkt.get("rewards_config") or []))
    if v <= 0 or rate <= 0:
        return None
    mid, strict = adjusted_mid(book_y, book_n, min_size, v)
    if mid is None or not (0.02 < mid < 0.98):
        return None
    n = float(size if size else min_size)
    if n < min_size:
        return None
    d = offset_c / 100.0
    py = round(mid - d, 3)
    pn = round((1 - mid) - d, 3)
    if py <= 0 or pn <= 0:
        return None
    sy = (mid - py) * 100
    sn = ((1 - mid) - pn) * 100
    you_one = S(v, sy) * n          # YES bid
    you_two = S(v, sn) * n          # NO bid  == YES ask
    you = q_min(you_one, you_two, mid)
    o1, o2 = book_q(book_y, book_n, mid, v, min_size)
    comp = q_min(o1, o2, mid)
    share = you / (comp + you) if comp + you > 0 else 0.0
    capital = n * (py + pn)
    p = {
        "question": mkt.get("question"), "event_slug": mkt.get("event_slug"),
        "group": mkt.get("group_item_title") or "", "url": f"https://polymarket.com/event/{mkt.get('event_slug')}",
        "pool": rate, "min_size": min_size, "max_spread_c": v, "mid": round(mid, 4),
        "strict_mid": strict, "bid_yes": py, "bid_no": pn, "shares": n,
        "capital": capital, "locked_profit_if_both_fill": n * (1 - py - pn),
        "your_q": you, "comp_q": comp, "share_pct": 100 * share,
        "est_daily": rate * share, "est_monthly": 30 * rate * share,
        "apr_on_capital": (365 * rate * share / capital * 100) if capital > 0 else 0,
        "one_day_change": mkt.get("one_day_price_change"),
        "vol24": float(mkt.get("volume_24hr") or 0),
        "end_date": mkt.get("end_date"),
        "spread_c": round((book_y["asks"][0][0] - book_y["bids"][0][0]) * 100, 2)
                    if book_y.get("asks") and book_y.get("bids") else None,
        "pays_out": rate * share >= 1.0,
        "two_sided_required": not (0.10 <= mid <= 0.90),
    }
    # --- market-quality gate -------------------------------------------------
    # A midpoint derived from a wide book is not a consensus, it is an artifact.
    # Quoting inside it means being the only real price and getting picked off.
    sp = p["spread_c"]
    p["quotable"] = (sp is not None and sp <= v and p["strict_mid"]
                     and 0.05 <= mid <= 0.95)
    p["trap"] = (sp is None) or (sp > v) or (not p["strict_mid"])
    p["edge_vs_spread"] = (offset_c / sp) if sp else None
    return p


def size_for_target(mkt, book_y, book_n, offset_c, target_daily):
    """Smallest share count that clears a daily payout target (>= $1 minimum)."""
    lo = float(mkt.get("rewards_min_size") or 0)
    base = plan(mkt, book_y, book_n, offset_c, lo)
    if not base:
        return None
    if base["est_daily"] >= target_daily:
        return base
    hi = lo
    for _ in range(40):
        hi *= 2
        p = plan(mkt, book_y, book_n, offset_c, hi)
        if p and p["est_daily"] >= target_daily:
            break
        if hi > 5e6:
            return None
    else:
        return None
    a, b = lo, hi
    for _ in range(40):
        m = (a + b) / 2
        p = plan(mkt, book_y, book_n, offset_c, m)
        if p and p["est_daily"] >= target_daily:
            b = m
        else:
            a = m
    return plan(mkt, book_y, book_n, offset_c, b)


def build(offset_c=1.0, pages=3, target=3.0, out="maker_plan.json"):
    mk = reward_markets(pages=pages)
    toks = []
    for m in mk:
        for t in m.get("tokens", []):
            toks.append(str(t.get("token_id")))
    books = feed.get_books(toks)
    rows = []
    for m in mk:
        ts = m.get("tokens", [])
        if len(ts) != 2:
            continue
        y = next((str(t["token_id"]) for t in ts if str(t.get("outcome", "")).lower() == "yes"), str(ts[0]["token_id"]))
        n = next((str(t["token_id"]) for t in ts if str(t.get("outcome", "")).lower() == "no"), str(ts[1]["token_id"]))
        by, bn = books.get(y), books.get(n)
        if not by or not bn:
            continue
        p = plan(m, by, bn, offset_c)
        if p:
            p["sized_for_target"] = size_for_target(m, by, bn, offset_c, target)
            rows.append(p)
    rows.sort(key=lambda r: -r["est_daily"])
    good = [r for r in rows if r["quotable"]]
    traps = [r for r in rows if r["trap"]]
    json.dump({"offset_c": offset_c, "target_daily": target,
               "quotable": good, "traps": traps, "all": rows}, open(out, "w"), indent=1)
    return good, traps


def shortlist(budget=100.0, max_days=2.0, max_cap=26.0, reserve_pct=0.2, max_per_event=1):
    """Живой список рынков под маленький бюджет: короткие, дешёвые, реально платящие.

    Фильтры: котable (спред <= band и настоящая глубина с двух сторон),
    срок <= max_days, капитал на котировку <= max_cap, оценка >= $1/день
    (порог выплаты), резерв reserve_pct.
    """
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    rows = build()
    good, _ = rows
    out = []
    for r in good:
        if r["capital"] > max_cap or r["est_daily"] < 1.0:
            continue
        ed = r.get("end_date")
        days = None
        if ed:
            try:
                days = (dt.datetime.fromisoformat(str(ed).replace("Z", "+00:00")) - now).total_seconds() / 86400
            except Exception:
                days = None
        if days is None or days > max_days or days < 0.25:
            continue
        r["days"] = round(days, 2)
        out.append(r)
    out.sort(key=lambda r: -r["est_daily"] / max(r["capital"], 1))
    picked, used, per_ev = [], 0.0, {}
    cap_budget = budget * (1 - reserve_pct)
    for r in out:
        ev = r["event_slug"]
        if per_ev.get(ev, 0) >= max_per_event or used + r["capital"] > cap_budget:
            continue
        picked.append(r); used += r["capital"]; per_ev[ev] = per_ev.get(ev, 0) + 1
    res = {"budget": budget, "capital_used": round(used, 2), "reserve": round(budget - used, 2),
           "est_daily_snapshot": round(sum(r["est_daily"] for r in picked), 2), "picked": picked}
    json.dump(res, open("shortlist.json", "w"), indent=1)
    return res


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=float, default=100.0)
    ap.add_argument("--max-days", type=float, default=2.0)
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()
    if a.all:
        g, t = build()
        print(f"QUOTABLE {len(g)}  TRAPS {len(t)}")
        for r in g[:20]:
            print(f"{(r['group'] or r['question'])[:34]:36s} pool ${r['pool']:>5.0f} cap ${r['capital']:>6.0f} "
                  f"quote {r['bid_yes']}/{r['bid_no']} est ${r['est_daily']:>6.2f} share {r['share_pct']:.2f}%")
    else:
        r = shortlist(a.budget, a.max_days)
        print(f"Бюджет ${r['budget']:.0f} | размещено ${r['capital_used']:.0f} | резерв ${r['reserve']:.0f} | "
              f"оценка по снимку ${r['est_daily_snapshot']:.2f}/день")
        for x in r["picked"]:
            print(f"  {(x['group'] or x['question'])[:18]:20s} {x['question'][:52]:54s} "
                  f"{x['bid_yes']}/{x['bid_no']}  cap ${x['capital']:.0f}  est ${x['est_daily']:.2f}  "
                  f"{x['days']}д  pool ${x['pool']:.0f}")
            print(f"      {x['url']}")
