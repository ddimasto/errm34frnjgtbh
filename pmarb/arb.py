"""Fee-aware, depth-aware arbitrage detection on live Polymarket order books.

Invariant used throughout: one YES + one NO of the same condition redeems for
exactly $1. In a negative-risk group, sum(YES_i) == $1 (mintable via split +
convert), and at most one outcome resolves YES.

Taker fee (per share, charged on the traded token's price p):
    f(p) = rate * p * (1 - p)          # rate from Gamma feeSchedule, makers pay 0
BUY  -> fee adds to collateral spend.
SELL -> fee is deducted from proceeds.
"""
from dataclasses import dataclass, field

import re

_INF = float("inf")
_UNIT = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}


def _val(txt, default_unit=""):
    mm = re.fullmatch(r"\s*\$?([\d][\d,]*\.?\d*)\s*([kmbt%]?)\s*", txt, re.I)
    if not mm:
        return None
    v = float(mm.group(1).replace(",", ""))
    u = (mm.group(2) or default_unit).lower()
    return v * _UNIT.get(u, 1)


def _interval(label):
    """Parse an outcome label into a covered interval, or None."""
    s = label.strip().lower().replace(",", "").replace("\u2013", "-").replace("\u2014", "-")
    s = s.replace("$", "").replace("\u2264", "<=").replace("\u2265", ">=")
    mm = re.fullmatch(r"(?:<|less than|below|under)\s*([\d.]+\s*[kmbt%]?)", s)
    if mm: return (-_INF, _val(mm.group(1)))
    mm = re.fullmatch(r"(?:>|greater than|above|over)\s*([\d.]+\s*[kmbt%]?)", s)
    if mm: return (_val(mm.group(1)), _INF)
    mm = re.fullmatch(r"([\d.]+\s*[kmbt%]?)\s*(?:\+|or more|or higher|or above)", s)
    if mm: return (_val(mm.group(1)), _INF)
    mm = re.fullmatch(r"(?:<=\s*)?([\d.]+\s*[kmbt%]?)\s*(?:or less|or lower|or below|-)", s)
    if mm: return (-_INF, _val(mm.group(1)))
    mm = re.fullmatch(r"([\d.]+)\s*-\s*([\d.]+)\s*([kmbt%]?)", s)
    if mm:
        u = mm.group(3)
        return (_val(mm.group(1), u), _val(mm.group(2), u))
    return None


def is_exhaustive(group):
    """True if the outcome set provably covers every possible result.

    Either an explicit 'Other' leg exists, or the labels form a contiguous
    partition from -inf to +inf (e.g. '<300M', '300-320M', ..., '400M+').
    """
    names = [(g["group"] or "").strip().lower() for g in group]
    if any(g["other_outcome"] for g in group) or any(
            n in ("other", "someone else", "another candidate", "none of the above", "any other") for n in names):
        return True
    ivs = [_interval(n) for n in names]
    if any(iv is None for iv in ivs) or len(ivs) < 2:
        return False
    ivs.sort()
    if ivs[0][0] != -_INF or ivs[-1][1] != _INF:
        return False
    for i in range(len(ivs) - 1):
        if ivs[i][1] is None or ivs[i + 1][0] is None:
            return False
        if abs(ivs[i][1] - ivs[i + 1][0]) > 1e-6:   # gap -> not exhaustive
            return False
        if ivs[i][1] == _INF:
            return False
    return True



EPS = 1e-9
MAX_LEVELS = 60          # depth levels considered per leg
MAX_Q = 500_000.0        # share cap per basket (risk / capital sanity)


# ---------------------------------------------------------------- book walking
def walk(levels, q, rate, side):
    """Fill q shares against `levels` [(price, size), ...] best-first.

    Returns (cash, filled, marginal_price) where cash is all-in:
    side='buy'  -> cash = notional + fees  (what you pay)
    side='sell' -> cash = notional - fees  (what you receive)
    """
    need, cash, filled, marg = q, 0.0, 0.0, None
    for p, s in levels[:MAX_LEVELS]:
        if need <= EPS:
            break
        take = min(need, s)
        f = rate * p * (1.0 - p) * take
        cash += take * p + f if side == "buy" else take * p - f
        need -= take
        filled += take
        marg = p
    return cash, filled, marg


def depth_breakpoints(books_levels):
    """Cumulative-depth breakpoints across legs -> candidate basket sizes."""
    pts = {0.0}
    for levels in books_levels:
        c = 0.0
        for _, s in levels[:MAX_LEVELS]:
            c += s
            pts.add(min(c, MAX_Q))
    return sorted(pts)


def basket_cost(legs, q, side):
    """All-in cash to fill q shares on EVERY leg. None if any leg is short."""
    total = 0.0
    for levels, rate in legs:
        cash, filled, _ = walk(levels, q, rate, side)
        if filled < q - 1e-6:
            return None
        total += cash
    return total


def optimise_basket(legs, payout, side, min_notional=5.0, min_shares=5.0):
    """Max-profit basket size. profit(q) = payout*q - cost(q) is concave.

    Evaluates every depth breakpoint (cost is piecewise linear in q), so the
    optimum is exact, not a heuristic slice of the top of book.
    """
    best = None
    for q in depth_breakpoints([l for l, _ in legs]):
        if q <= 0:
            continue
        cash = basket_cost(legs, q, side)
        if cash is None:
            continue
        profit = payout * q - cash if side == "buy" else cash - payout * q
        if profit <= 0:
            continue
        # per-leg order minimums (USDC notional and share count)
        ok = True
        for levels, rate in legs:
            c, f, _ = walk(levels, q, rate, side)
            notional = c
            if notional < min_notional - 1e-6 or q < min_shares - 1e-6:
                ok = False
                break
        cand = {"shares": q, "cash": cash, "profit": profit,
                "capital": cash if side == "buy" else payout * q,
                "meets_min": ok}
        if best is None or profit > best["profit"] + 1e-9:
            best = cand
    return best


# ------------------------------------------------------------------- detectors
def binary_arbs(m, books):
    """Complete-set arbitrage inside one binary market (both directions)."""
    out = []
    by, bn = books.get(m["yes"]), books.get(m["no"])
    if not by or not bn:
        return out
    r = m["fee_rate"]
    url = f"https://polymarket.com/event/{m['event_slug']}"

    # A) buy YES + buy NO for < $1 -> redeem/merge for exactly $1. Risk-free.
    if by["asks"] and bn["asks"]:
        legs = [(by["asks"], r), (bn["asks"], r)]
        best = optimise_basket(legs, 1.0, "buy", m["min_size"])
        if best:
            out.append(_mk(m, "BINARY_BUY_BOTH", best, 1.0, url,
                           [("+YES", by["asks"][0][0]), ("+NO", bn["asks"][0][0])],
                           risk="none", note="Buy both legs, merge/redeem for $1.00."))
    # B) mint YES+NO for $1, sell both for > $1. Risk-free, needs splitPosition.
    if by["bids"] and bn["bids"]:
        legs = [(by["bids"], r), (bn["bids"], r)]
        best = optimise_basket(legs, 1.0, "sell", m["min_size"])
        if best:
            out.append(_mk(m, "BINARY_MINT_SELL", best, 1.0, url,
                           [("-YES", by["bids"][0][0]), ("-NO", bn["bids"][0][0])],
                           risk="none", note="Split $1 into YES+NO, sell both legs."))
    # C) same-token crossed book (stale/aggressive quote) - instant round trip.
    for tok, b in (("YES", by), ("NO", bn)):
        if b["asks"] and b["bids"] and b["asks"][0][0] < b["bids"][0][0] - EPS:
            legs = [(b["asks"], r)]
            q = min(b["asks"][0][1], b["bids"][0][1], MAX_Q)
            buy, _, _ = walk(b["asks"], q, r, "buy")
            sell, _, _ = walk(b["bids"], q, r, "sell")
            if sell - buy > 0:
                out.append({"type": "SELF_CROSS", "market": m["question"], "group": m["group"],
                            "event": m["event_title"], "url": url, "shares": q,
                            "capital": buy, "profit": sell - buy, "meets_min": True,
                            "risk": "execution", "note": f"{tok} book crossed: ask {b['asks'][0][0]} < bid {b['bids'][0][0]}",
                            "legs": [], "fee_rate": r, "end": m["end"], "vol24": m["vol24"],
                            "tokens": [m["yes"] if tok == "YES" else m["no"]]})
    return out


def negrisk_arbs(group, books):
    """Baskets over a complete negative-risk group (mutually exclusive outcomes).

    group: list of market dicts sharing negRiskMarketID, ALL outcomes present.
    """
    out = []
    n = len(group)
    if n < 2:
        return out
    if any(g["yes"] not in books or g["no"] not in books for g in group):
        return out
    url = f"https://polymarket.com/event/{group[0]['event_slug']}"
    label = group[0]["event_title"]
    rates = [g["fee_rate"] for g in group]

    # A) SHORT the YES basket: mint all n YES for exactly $1 (split + convert),
    #    sell every leg. Flat afterwards -> exhaustive-ness irrelevant. Risk-free.
    if all(books[g["yes"]]["bids"] for g in group):
        legs = [(books[g["yes"]]["bids"], r) for g, r in zip(group, rates)]
        best = optimise_basket(legs, 1.0, "sell", min(g["min_size"] for g in group))
        if best:
            out.append(_mk_group(group, "NEGRISK_SHORT_YES", best, 1.0, url, label,
                                 [("-YES " + g["group"], books[g["yes"]]["bids"][0][0]) for g in group],
                                 risk="none",
                                 note=f"Mint all {n} YES for $1 (split+convert), sell each leg. Ends flat."))
    # B) LONG the NO basket: buy NO on every outcome. Payout >= n-1 always
    #    (exactly one YES wins -> n-1 NOs pay; if none wins, n pay). Risk-free.
    if all(books[g["no"]]["asks"] for g in group):
        legs = [(books[g["no"]]["asks"], r) for g, r in zip(group, rates)]
        best = optimise_basket(legs, float(n - 1), "buy", min(g["min_size"] for g in group))
        if best:
            out.append(_mk_group(group, "NEGRISK_LONG_NO", best, float(n - 1), url, label,
                                 [("+NO " + g["group"], books[g["no"]]["asks"][0][0]) for g in group],
                                 risk="none",
                                 note=f"Buy NO on all {n} outcomes; redeems >= ${n-1}. Convert to recycle capital."))
    # C) LONG the YES basket: pays exactly $1 ONLY if the outcome set is
    #    exhaustive (explicit "Other" leg). Otherwise an unnamed winner pays 0.
    if all(books[g["yes"]]["asks"] for g in group):
        has_other = is_exhaustive(group)
        legs = [(books[g["yes"]]["asks"], r) for g, r in zip(group, rates)]
        best = optimise_basket(legs, 1.0, "buy", min(g["min_size"] for g in group))
        if best:
            out.append(_mk_group(group, "NEGRISK_LONG_YES", best, 1.0, url, label,
                                 [("+YES " + g["group"], books[g["yes"]]["asks"][0][0]) for g in group],
                                 risk="none" if has_other else "exhaustiveness",
                                 note=("Buy every YES; outcome set provably exhaustive (Other leg or contiguous buckets)."
                                       if has_other else
                                       "Buy every YES; PAYS $1 ONLY IF a listed outcome wins - no explicit Other leg.")))
    return out


def _mk(m, typ, best, payout, url, legs, risk, note):
    return {"type": typ, "market": m["question"], "group": m["group"], "event": m["event_title"],
            "url": url, "shares": best["shares"], "capital": best["capital"],
            "profit": best["profit"], "meets_min": best["meets_min"], "risk": risk,
            "note": note, "legs": legs, "fee_rate": m["fee_rate"], "end": m["end"],
            "vol24": m["vol24"], "tokens": [m["yes"], m["no"]], "n_legs": 2}


def _mk_group(group, typ, best, payout, url, label, legs, risk, note):
    return {"type": typ, "market": label, "group": f"{len(group)} outcomes", "event": label,
            "url": url, "shares": best["shares"], "capital": best["capital"],
            "profit": best["profit"], "meets_min": best["meets_min"], "risk": risk,
            "note": note, "legs": legs, "fee_rate": max(g["fee_rate"] for g in group),
            "end": max(g["end"] or "" for g in group), "vol24": sum(g["vol24"] for g in group),
            "tokens": [t for g in group for t in (g["yes"], g["no"])], "n_legs": len(group)}


# --------------------------------------------------- logical / dominance pairs
def dominance_arbs(pairs, books):
    """A implies B  =>  YES_A <= YES_B.  Sell A rich, buy B cheap.

    Execution: buy YES_B at ask; split $1 into YES_A+NO_A and sell YES_A at bid.
    Cash out = ask_B + 1 - bid_A (+fees). Payoff >= $1 in every state because
    A=1 forces B=1. Pure dominance arbitrage, but the implication itself is a
    *semantic* claim about the rules -> always flagged for human verification.
    """
    out = []
    for a, b, relation in pairs:
        ba, bb = books.get(a["yes"]), books.get(b["yes"])
        if not ba or not bb or not ba["bids"] or not bb["asks"]:
            continue
        ra, rb = a["fee_rate"], b["fee_rate"]
        bid_a = ba["bids"][0][0]
        ask_b = bb["asks"][0][0]
        gross = bid_a - ask_b
        if gross <= EPS:
            continue
        q = min(ba["bids"][0][1], bb["asks"][0][1], MAX_Q)
        sell_a, _, _ = walk(ba["bids"], q, ra, "sell")
        buy_b, _, _ = walk(bb["asks"], q, rb, "buy")
        profit = sell_a - buy_b
        if profit <= 0:
            continue
        out.append({"type": "DOMINANCE", "market": f"{a['group'] or a['question']}  ->  {b['group'] or b['question']}",
                    "group": relation, "event": a["event_title"],
                    "url": f"https://polymarket.com/event/{a['event_slug']}",
                    "shares": q, "capital": buy_b + q - sell_a, "profit": profit,
                    "meets_min": q >= 5 and buy_b >= 5,
                    "risk": "semantic", "note": f"If '{a['group'] or a['question']}' resolves YES then '{b['group'] or b['question']}' must resolve YES. Verify rules.",
                    "legs": [("-YES " + (a["group"] or "A"), bid_a), ("+YES " + (b["group"] or "B"), ask_b)],
                    "fee_rate": max(ra, rb), "end": max(a["end"] or "", b["end"] or ""),
                    "vol24": a["vol24"] + b["vol24"], "tokens": [a["yes"], b["yes"]], "n_legs": 2,
                    "rules_a": a["rules"][:600], "rules_b": b["rules"][:600]})
    return out
