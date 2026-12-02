"""Authoritative liquidity-rewards universe via CLOB /rewards/markets/multi.

Why this module exists
----------------------
Gamma's per-market reward fields are incomplete/stale for many markets. The CLOB
exposes the real program configuration at:

    GET https://clob.polymarket.com/rewards/markets/multi

PAGINATION GOTCHA (not documented): the cursor parameter is named
``next_cursor``, NOT ``cursor``. Passing ``cursor=`` is silently ignored and the
server keeps returning page 1 -- which makes the whole venue look like ~500
markets and ~$3k/day of rewards. The truth is ~98k markets / ~8.4k active /
~$114k per day. Always sanity-check that page N+1 differs from page N.

Capital model
-------------
A qualifying quote must be >= ``rewards_min_size`` shares PER ORDER and within
``rewards_max_spread`` cents of the size-cutoff-adjusted midpoint. The canonical
maker pair is BUY YES at b and BUY NO at (1-a), so the capital tied up is

    cap = min_size * (b + (1 - a)) = min_size * (1 - spread)

i.e. ``min_size`` is effectively the DOLLAR cost of one two-sided qualifying
quote. min_size=20 -> ~$20. min_size=200 -> ~$200 (unaffordable on a $100 bank).

Scoring (docs.polymarket.com/programs/liquidity-rewards, "Methodology"):
    S(v, s) = ((v - s) / v)^2 * b      v = max spread from midpoint (cents)
                                       s = distance of the order from midpoint
    Q_one / Q_two sum S * size over both books;
    Q_min = max(min(Q_one, Q_two), max(Q_one/c, Q_two/c))   c = 3.0
            when midpoint in [0.10, 0.90]; else min(Q_one, Q_two)
    -> outside [0.10, 0.90] SINGLE-SIDED LIQUIDITY SCORES ZERO.
Sampled once per minute at a random offset, up to 1440 samples/UTC day.
Minimum payout $1/day or nothing is paid.
"""

from __future__ import annotations

import base64
import datetime
import json
import time
import urllib.parse
import urllib.request
from typing import Any, Iterator

REWARDS_URL = "https://clob.polymarket.com/rewards/markets/multi"
UA = {"User-Agent": "Mozilla/5.0 (pmarb)"}
C = 3.0  # single-sided scaling factor, per docs


def _get(params: dict[str, Any], tries: int = 5) -> dict[str, Any]:
    url = REWARDS_URL + "?" + urllib.parse.urlencode(params)
    last: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except Exception as exc:  # noqa: BLE001 - network surface
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"rewards/markets/multi failed: {last}")


def iter_reward_markets(
    page_size: int = 500,
    order_by: str = "rate_per_day",
    desc: bool = True,
    max_pages: int = 400,
    **filters: Any,
) -> Iterator[dict[str, Any]]:
    """Yield every market in the rewards collection, de-duplicated.

    Extra kwargs are passed through as query filters (q, tag_slugs, event_ids,
    min_volume_24hr, max_spread, min_price, max_price, ...).
    """
    seen: set[str] = set()
    cursor: str | None = None
    prev_ids: list[str] = []
    for _ in range(max_pages):
        params: dict[str, Any] = {"page_size": page_size}
        if order_by:
            params["order_by"] = order_by
            params["position"] = "DESC" if desc else "ASC"
        if cursor:
            params["next_cursor"] = cursor
        params.update({k: v for k, v in filters.items() if v is not None})
        data = _get(params)
        rows = data.get("data") or []
        ids = [r.get("market_id", "") for r in rows]
        if ids and ids == prev_ids:
            raise RuntimeError(
                "pagination did not advance (identical page). The cursor param "
                "must be 'next_cursor'; check the API contract."
            )
        prev_ids = ids
        for row in rows:
            mid = row.get("market_id")
            if mid and mid not in seen:
                seen.add(mid)
                yield row
        nxt = data.get("next_cursor")
        if not rows or nxt in (None, "", "LTE=") or nxt == cursor:
            return
        cursor = nxt


def rate_per_day(market: dict[str, Any]) -> float:
    return sum(
        float(cfg.get("rate_per_day") or 0) for cfg in market.get("rewards_config") or []
    )


def yes_price(market: dict[str, Any]) -> float | None:
    for tok in market.get("tokens") or []:
        if str(tok.get("outcome", "")).lower() == "yes":
            p = tok.get("price")
            return float(p) if p is not None else None
    return None


def days_to_end(market: dict[str, Any], now: datetime.datetime | None = None) -> float | None:
    raw = market.get("end_date")
    if not raw:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        dt = datetime.datetime.fromisoformat(str(raw).replace(" ", "T"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (dt - now).total_seconds() / 86400.0


def quote_capital(market: dict[str, Any]) -> float | None:
    """$ of collateral a qualifying two-sided quote ties up, or None."""
    min_size = float(market.get("rewards_min_size") or 0)
    if min_size <= 0:
        return None
    spread = min(max(float(market.get("spread") or 0.0), 0.0), 0.99)
    cap = min_size * (1.0 - spread)
    return cap if cap > 0.01 else None


def score_order(spread_from_mid_cents: float, max_spread_cents: float, in_game_mult: float = 1.0) -> float:
    """S(v, s) = ((v - s)/v)^2 * b, floored at 0."""
    if max_spread_cents <= 0:
        return 0.0
    s = max(0.0, spread_from_mid_cents)
    return max(0.0, ((max_spread_cents - s) / max_spread_cents) ** 2) * in_game_mult


def q_min(
    mid: float,
    bid_dist_cents: float,
    ask_dist_cents: float,
    bid_size: float,
    ask_size: float,
    max_spread_cents: float,
    min_size: float,
    in_game_mult: float = 1.0,
) -> float:
    """Exact Q_min for a symmetric two-sided quote, per the docs methodology.

    Sizes below ``min_size`` do not qualify and contribute zero.
    """
    if max_spread_cents <= 0:
        return 0.0
    sb = bid_size if bid_size >= min_size else 0.0
    sa = ask_size if ask_size >= min_size else 0.0
    q_bid_side = score_order(bid_dist_cents, max_spread_cents, in_game_mult) * sb
    q_ask_side = score_order(ask_dist_cents, max_spread_cents, in_game_mult) * sa
    if 0.10 <= mid <= 0.90:
        return max(min(q_bid_side, q_ask_side), max(q_bid_side / C, q_ask_side / C))
    return min(q_bid_side, q_ask_side)


def enrich(market: dict[str, Any], now: datetime.datetime | None = None) -> dict[str, Any] | None:
    """Flatten a collection row into the fields the planner needs."""
    cap = quote_capital(market)
    rate = rate_per_day(market)
    if cap is None or rate <= 0:
        return None
    mid = yes_price(market)
    return {
        "market_id": market.get("market_id"),
        "condition_id": market.get("condition_id"),
        "slug": market.get("market_slug"),
        "event_slug": market.get("event_slug"),
        "question": market.get("question"),
        "rate_per_day": rate,
        "min_size": float(market.get("rewards_min_size") or 0),
        "max_spread_c": float(market.get("rewards_max_spread") or 0),
        "spread": float(market.get("spread") or 0),
        "capital": round(cap, 2),
        "roc_per_day": round(rate / cap, 5),
        "mid_yes": mid,
        "volume_24hr": float(market.get("volume_24hr") or 0),
        "competitiveness": float(market.get("market_competitiveness") or 0),
        "days_to_end": days_to_end(market, now),
        "end_date": market.get("end_date"),
        "tokens": market.get("tokens"),
    }


def collect(**filters: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in iter_reward_markets(**filters):
        e = enrich(m)
        if e:
            out.append(e)
    out.sort(key=lambda r: -r["roc_per_day"])
    return out


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Rank the real liquidity-rewards universe.")
    ap.add_argument("--max-capital", type=float, default=25.0, help="$ per two-sided quote")
    ap.add_argument("--min-days", type=float, default=0.0)
    ap.add_argument("--max-days", type=float, default=1e9)
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--json", default="reward_ranked.json")
    args = ap.parse_args()

    rows = collect()
    print(
        f"active-reward markets: {len(rows)}  "
        f"total pool ${sum(r['rate_per_day'] for r in rows):,.0f}/day"
    )
    sel = [
        r
        for r in rows
        if r["capital"] <= args.max_capital
        and r["days_to_end"] is not None
        and args.min_days <= r["days_to_end"] <= args.max_days
        and 0.10 <= (r["mid_yes"] or 0.5) <= 0.90  # single-sided scores 0 outside
    ]
    print(
        f"filtered (cap<=${args.max_capital:.0f}, {args.min_days:g}-{args.max_days:g}d, "
        f"mid in [0.10,0.90]): {len(sel)}"
    )
    hdr = f"{'$/d':>6} {'cap$':>6} {'ret/d':>7} {'minSz':>5} {'spr':>5} {'band':>5} {'midY':>6} {'days':>6} {'vol24':>8}  question"
    print(hdr)
    for r in sel[: args.top]:
        print(
            f"${r['rate_per_day']:>5.0f} ${r['capital']:>5.0f} {r['roc_per_day']*100:>6.1f}% "
            f"{r['min_size']:>5.0f} {r['spread']*100:>4.1f}c {r['max_spread_c']:>4.1f}c "
            f"{r['mid_yes']:>6.3f} {r['days_to_end']:>6.2f} ${r['volume_24hr']:>7.0f}  "
            f"{r['question'][:46]}"
        )
    with open(args.json, "w") as fh:
        json.dump(sel[:500], fh, indent=1)
    print(f"\nwrote {args.json} ({min(len(sel),500)} rows)")
