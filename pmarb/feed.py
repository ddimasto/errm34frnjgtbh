"""Live Polymarket data feed (read-only, public endpoints, stdlib only)."""
import json, time, urllib.request, urllib.error, urllib.parse
from concurrent.futures import ThreadPoolExecutor

GAMMA = "https://gamma-api.polymarket.com"
CLOB  = "https://clob.polymarket.com"
UA = {"User-Agent": "Mozilla/5.0 (research-scanner)", "Accept": "application/json"}

def _req(url, data=None, tries=4, timeout=30):
    last = None
    for i in range(tries):
        try:
            hdr = dict(UA)
            body = None
            if data is not None:
                body = json.dumps(data).encode(); hdr["Content-Type"] = "application/json"
            r = urllib.request.urlopen(urllib.request.Request(url, data=body, headers=hdr), timeout=timeout)
            return json.loads(r.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (404, 400, 410): raise
            time.sleep(0.4 * (2 ** i))
        except Exception as e:
            last = e; time.sleep(0.4 * (2 ** i))
    raise last

def get_events(pages=40, per_page=50, order="volume24hr", extra="", workers=5):
    """Paginate the active event universe by 24h volume.

    Gamma caps limit at 50 (limit>50 -> HTTP 406) and offset at ~2.5k (-> 422).
    """
    out, seen = [], set()
    def fetch(off):
        u = (f"{GAMMA}/events?closed=false&active=true&archived=false&limit={per_page}"
             f"&offset={off}&order={order}&ascending=false{extra}")
        try:
            return _req(u, tries=3)
        except urllib.error.HTTPError as e:
            if e.code in (406, 422): return []
            raise
    with ThreadPoolExecutor(workers) as ex:
        for batch in ex.map(fetch, [i * per_page for i in range(pages)]):
            for ev in batch or []:
                if ev["id"] not in seen:
                    seen.add(ev["id"]); out.append(ev)
    return out

def parse_market(m, ev):
    """Normalise a Gamma market into a trading-ready record, or None."""
    if m.get("closed") or not m.get("active") or m.get("archived"): return None
    if not m.get("acceptingOrders") or not m.get("enableOrderBook"): return None
    ver = m.get("version", "v1")
    ids = m.get("positionIds") if ver == "v2" else None
    if not ids:
        ct = m.get("clobTokenIds")
        ids = json.loads(ct) if ct else None
    if not ids or len(ids) != 2: return None
    try:
        outcomes = json.loads(m.get("outcomes") or '["Yes","No"]')
    except Exception:
        outcomes = ["Yes", "No"]
    if [o.lower() for o in outcomes] != ["yes", "no"]: return None   # binary only
    fs = m.get("feeSchedule") or {}
    rate = float(fs.get("rate") or 0.0) if m.get("feesEnabled") else 0.0
    return {
        "id": m["id"], "condition_id": m.get("conditionId"), "question": m.get("question"),
        "slug": m.get("slug"), "event_id": ev["id"], "event_slug": ev.get("slug"),
        "event_title": ev.get("title"), "group": m.get("groupItemTitle") or "",
        "yes": str(ids[0]), "no": str(ids[1]), "version": ver,
        "neg_risk": bool(m.get("negRisk")), "neg_risk_id": m.get("negRiskMarketID"),
        "fee_rate": rate, "fee_type": m.get("feeType"),
        "fee_exp": float(fs.get("exponent") or 1.0) if m.get("feesEnabled") else 1.0,
        "tick": float(m.get("orderPriceMinTickSize") or 0.001),
        "min_size": float(m.get("orderMinSize") or 5),
        "end": m.get("endDate"), "start": m.get("startDate"),
        "vol24": float(m.get("volume24hr") or 0),
        "liq": float(m.get("liquidityNum") or m.get("liquidity") or 0),
        "tags": [t.get("slug") for t in ev.get("tags", [])],
        "rules": (m.get("description") or "")[:4000],
        "other_outcome": bool(m.get("negRiskOther")),
        "rewards_daily": sum(float(r.get("rewardsDailyRate") or 0) for r in (m.get("clobRewards") or [])),
        "rewards_min_size": float(m.get("rewardsMinSize") or 0),
        "rewards_max_spread": float(m.get("rewardsMaxSpread") or 0),
        "uma_status": m.get("umaResolutionStatuses"),
        "best_bid": m.get("bestBid"), "best_ask": m.get("bestAsk"),
    }

def get_books(token_ids, batch=40, workers=8):
    """Batch-fetch full order books. Returns {token_id: book}."""
    ids = list(dict.fromkeys(token_ids))
    res = {}
    def fetch(chunk):
        try:
            return _req(f"{CLOB}/books", [{"token_id": t} for t in chunk], timeout=40)
        except Exception:
            return []
    chunks = [ids[i:i + batch] for i in range(0, len(ids), batch)]
    with ThreadPoolExecutor(workers) as ex:
        for books in ex.map(fetch, chunks):
            for b in books or []:
                res[str(b["asset_id"])] = {
                    "bids": sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids", [])), reverse=True),
                    "asks": sorted(((float(x["price"]), float(x["size"])) for x in b.get("asks", []))),
                    "ts": int(b.get("timestamp") or 0), "tick": float(b.get("tick_size") or 0.001),
                    "min": float(b.get("min_order_size") or 5),
                }
    return res

def fee_per_share(rate, p):
    """Polymarket taker fee: C x rate x p x (1-p). Makers pay 0."""
    return rate * p * (1.0 - p)
