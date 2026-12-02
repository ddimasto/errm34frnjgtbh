"""Polymarket live arbitrage scanner.

  python3 -m pmarb.scan --pages 40 --verify-delay 6

Read-only. No keys, no orders. Every candidate is re-checked against a second,
independently fetched book snapshot before it is reported as live.
"""
import argparse, csv, json, re, time, datetime as dt, collections
from . import feed
from .arb import binary_arbs, negrisk_arbs, dominance_arbs

NOW = dt.datetime.now(dt.timezone.utc)


def log(*a):
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}]", *a, flush=True)


# --------------------------------------------------------------- universe
def build_universe(pages):
    evs = feed.get_events(pages=pages)
    markets, groups_raw, skipped = [], collections.defaultdict(list), collections.Counter()
    for ev in evs:
        for m in ev.get("markets", []):
            if m.get("negRisk") and m.get("negRiskMarketID"):
                groups_raw[m["negRiskMarketID"]].append(m)
            r = feed.parse_market(m, ev)
            if r is None:
                skipped["untradeable"] += 1
                continue
            if r.get("fee_exp", 1.0) != 1.0:
                # fee curve is rate*(p(1-p))**exp; our walk assumes exp==1.
                # Never silently mis-price: exclude and report instead.
                skipped["fee_exponent!=1 (unsupported curve)"] += 1
                continue
            if "sports" in (r["tags"] or []) or "games" in (r["tags"] or []):
                skipped["sports(no public CLOB book)"] += 1
                continue
            markets.append(r)
    return evs, markets, groups_raw, skipped


def complete_groups(markets, groups_raw):
    """negRisk groups where EVERY outcome is tradeable (basket must be complete)."""
    by_id = {m["id"]: m for m in markets}
    out, incomplete = [], 0
    for gid, raw in groups_raw.items():
        ids = [m["id"] for m in raw]
        if any(m.get("closed") or m.get("archived") for m in raw):
            incomplete += 1
            continue
        if not all(i in by_id for i in ids):
            incomplete += 1
            continue
        grp = [by_id[i] for i in ids]
        titles = [(g["group"] or "").strip().lower() for g in grp]
        if any(re.fullmatch(r"(person|candidate|option|outcome|team)\s*[a-z0-9]+", t) or t == "" for t in titles):
            incomplete += 1      # augmented neg-risk placeholders: never trade
            continue
        if len(grp) >= 2:
            out.append(grp)
    return out, incomplete


# ------------------------------------------------------- ladder / implication
NUM = r"\$?([\d][\d,]*\.?\d*)\s*(k|m|b|t)?"


def _num(s):
    m = re.search(NUM, s, re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", ""))
    mult = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}.get((m.group(2) or "").lower(), 1)
    return v * mult


def _rules_key(rules):
    """Resolution text with the variable parts removed - must match across a ladder."""
    r = rules.lower()
    r = re.sub(NUM, "#", r)
    r = re.sub(r"(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(,?\s*\d{4})?", "#date", r)
    r = re.sub(r"\b(19|20)\d{2}\b", "#y", r)
    r = re.sub(r"[^a-z#]+", " ", r)
    return re.sub(r"\s+", " ", r).strip()[:600]


def _direction(m):
    """'up' | 'down' | 'by' | 'through' | None.

    Priority: the exchange's own HIGH/LOW marker (arrows in groupItemTitle or
    '(HIGH)'/'(LOW)' in the question) beats any keyword in the rules, because
    the stock/crypto template contains BOTH 'equal to or above' and 'equal to
    or below' and would otherwise be misread.
    """
    q, g, r = m["question"], (m["group"] or "").strip(), m["rules"].lower()
    qu = q.upper()
    up = g.startswith("\u2191") or "(HIGH)" in qu
    down = g.startswith("\u2193") or "(LOW)" in qu
    if up and not down:
        return "up"
    if down and not up:
        return "down"
    if "range that contains" in r or "resolve to the temperature range" in r:
        return None                                   # exclusive buckets, not a ladder
    if "equal to or beyond" in r:
        return None                                   # ambiguous without a marker
    if re.search(r"equal to or below|or below the listed|at or below|equal to or lower", r):
        return "down"
    if re.search(r"equal to or above|or above the listed|at or above|equal to or higher|reach or exceed", r):
        return "up"
    if re.search(r"\bcontinues?\b|\bremains?\b|\bstill\b|in effect", r) and re.search(r"\bthrough\b", q, re.I):
        return "through"
    if re.search(r"\bby\b", q, re.I) and re.search(r"between market creation and the specified date|by the specified date|before the specified date|first publicly released between", r):
        return "by"
    if re.search(r"\b(dip|fall|drop) to\b|\bbe below\b|\bbelow\b", q, re.I):
        return "down"
    if re.search(r"\b(reach|hit|touch)\b|\bbe above\b|\babove\b", q, re.I):
        return "up"
    return None


def _window_ok(a, b):
    """A implies B only if A's observation window is contained in B's."""
    try:
        sa = dt.datetime.fromisoformat(a["start"].replace("Z", "+00:00"))
        sb = dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00"))
        ea = dt.datetime.fromisoformat(a["end"].replace("Z", "+00:00"))
        eb = dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))
    except Exception:
        return False
    return sa >= sb - dt.timedelta(seconds=1) and ea <= eb + dt.timedelta(seconds=1)


def ladder_pairs(markets):
    """Implication pairs A=>B inside one event, validated against resolution text.

    up      : higher threshold => lower threshold
    down    : lower threshold  => higher threshold
    by      : earlier deadline => later deadline
    through : later date       => earlier date
    Requires: same event, identical rules skeleton, contained observation window.
    """
    byev = collections.defaultdict(list)
    for m in markets:
        if not m["neg_risk"]:
            byev[m["event_id"]].append(m)
    pairs = []
    for eid, ms in byev.items():
        if len(ms) < 2:
            continue
        buckets = collections.defaultdict(list)
        for m in ms:
            kind = _direction(m)
            if kind is None:
                continue
            if kind in ("by", "through"):
                val = m["end"]
            else:
                val = _num(m["group"]) or _num(m["question"])
            if val is None:
                continue
            stem = re.sub(NUM, "#", m["question"], flags=re.I)
            stem = re.sub(r"(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}(,?\s*\d{4})?", "#DATE", stem, flags=re.I)
            stem = re.sub(r"\b(19|20)\d{2}\b", "#Y", stem)
            buckets[(kind, stem, _rules_key(m["rules"]))].append((val, m))
        for (kind, stem, rk), items in buckets.items():
            if len(items) < 2:
                continue
            items.sort(key=lambda x: x[0])
            if len({v for v, _ in items}) != len(items):
                continue
            for i, (vi, mi) in enumerate(items):
                for j, (vj, mj) in enumerate(items):
                    if i == j:
                        continue
                    implies = (vi > vj) if kind in ("up", "through") else (vi < vj)
                    if implies and _window_ok(mi, mj):
                        pairs.append((mi, mj, f"{kind}-ladder"))
    return pairs


def _qkey(q):
    """Question identity that does NOT collapse '1C' with '-1C' or '3.5' with '35'."""
    q = q.lower().replace("\u00b0", " deg ")
    q = re.sub(r"[^a-z0-9.\-]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def duplicate_pairs(markets):
    """Identical question AND identical rules in two conditions -> price arb."""
    norm = collections.defaultdict(list)
    for m in markets:
        norm[(_qkey(m["question"]), _rules_key(m["rules"]))].append(m)
    pairs = []
    for k, ms in norm.items():
        if len(ms) < 2 or len({m["condition_id"] for m in ms}) < 2:
            continue
        for a in ms:
            for b in ms:
                if a["condition_id"] != b["condition_id"] and _window_ok(a, b) and _window_ok(b, a):
                    pairs.append((a, b, "duplicate-question"))
    return pairs


# ------------------------------------------------------------------ pipeline
def detect(markets, groups, books):
    opps = []
    for m in markets:
        opps += binary_arbs(m, books)
    for g in groups:
        opps += negrisk_arbs(g, books)
    lp = ladder_pairs(markets)
    dp = duplicate_pairs(markets)
    opps += dominance_arbs(lp + dp, books)
    return opps, len(lp), len(dp)


def enrich(o):
    o["roi_pct"] = 100.0 * o["profit"] / o["capital"] if o["capital"] > 0 else 0.0
    days = None
    if o.get("end"):
        try:
            e = dt.datetime.fromisoformat(o["end"].replace("Z", "+00:00"))
            days = max((e - NOW).total_seconds() / 86400.0, 0.25)
        except Exception:
            pass
    o["days"] = days
    o["apr_pct"] = (o["roi_pct"] * 365.0 / days) if days else None
    o["edge_bps"] = 10000.0 * o["profit"] / o["capital"] if o["capital"] > 0 else 0.0
    return o


def run(pages=40, verify_delay=5.0, out="live", quiet=False):
    class A: pass
    a = A(); a.pages = pages; a.verify_delay = verify_delay; a.out = out
    t0 = time.time()
    log("fetching event universe...")
    evs, markets, groups_raw, skipped = build_universe(a.pages)
    log(f"{len(evs)} events | {len(markets)} tradeable non-sports binary markets | skipped {dict(skipped)}")

    groups, incomplete = complete_groups(markets, groups_raw)
    log(f"{len(groups)} complete negRisk groups ({incomplete} incomplete/placeholder excluded)")

    tokens = [t for m in markets for t in (m["yes"], m["no"])]
    log(f"fetching {len(tokens)} order books...")
    books = feed.get_books(tokens)
    log(f"{len(books)} books returned in {time.time()-t0:.1f}s")

    # cache a trimmed snapshot for offline analysis / audit
    import gzip
    trim = {t: {"bids": b["bids"][:15], "asks": b["asks"][:15], "ts": b["ts"]} for t, b in books.items()}
    with gzip.open("snapshot.json.gz", "wt") as f:
        json.dump({"markets": markets, "groups": [[m["id"] for m in g] for g in groups],
                   "books": trim, "ts": time.time()}, f)
    opps, nlp, ndp = detect(markets, groups, books)
    log(f"pass 1: {len(opps)} raw candidates ({nlp} ladder pairs, {ndp} duplicate pairs tested)")

    # ---- independent re-verification: a real bot never fires on one snapshot
    verified, dropped = [], 0
    if opps:
        time.sleep(a.verify_delay)
        vt = list({t for o in opps for t in o["tokens"]})
        log(f"re-fetching {len(vt)} books to verify persistence...")
        books2 = feed.get_books(vt)
        vmarkets = {m["id"]: m for m in markets}
        for o in opps:
            toks = set(o["tokens"])
            ms2 = [m for m in markets if m["yes"] in toks]
            if o["type"].startswith("NEGRISK"):
                g2 = [[m for m in g if m["yes"] in toks] for g in groups if any(m["yes"] in toks for m in g)]
                g2 = [g for g in g2 if len(g) == o["n_legs"]]
                again = negrisk_arbs(g2[0], books2) if g2 else []
            elif o["type"] == "DOMINANCE":
                again = dominance_arbs([p for p in (ladder_pairs(ms2) + duplicate_pairs(ms2))], books2)
                # fall back: recompute on the full pair set restricted to these tokens
                if not again:
                    again = dominance_arbs([p for p in (ladder_pairs(markets) + duplicate_pairs(markets))
                                            if p[0]["yes"] in toks and p[1]["yes"] in toks], books2)
            else:
                again = binary_arbs(ms2[0], books2) if ms2 else []
            match = [x for x in again if x["type"] == o["type"] and x["market"] == o["market"]]
            if match:
                m2 = max(match, key=lambda x: x["profit"])
                o["profit_verified"] = m2["profit"]
                o["shares_verified"] = m2["shares"]
                o["capital_verified"] = m2["capital"]
                o["persisted"] = True
                o["profit"] = min(o["profit"], m2["profit"])      # conservative
                o["shares"] = min(o["shares"], m2["shares"])
                o["capital"] = max(o["capital"], m2["capital"])
                verified.append(enrich(o))
            else:
                dropped += 1
    log(f"pass 2: {len(verified)} persisted, {dropped} vanished (ghost/stale quotes)")

    verified.sort(key=lambda x: -(x["profit"] if x["risk"] == "none" else x["profit"] * 0.5))
    payload = {"generated_utc": NOW.isoformat(), "runtime_s": round(time.time() - t0, 1),
               "events": len(evs), "markets": len(markets), "books": len(books),
               "negrisk_groups": len(groups), "ladder_pairs": nlp, "duplicate_pairs": ndp,
               "raw_candidates": len(opps), "verified": len(verified), "ghosts": dropped,
               "opportunities": verified}
    json.dump(payload, open(f"{a.out}.json", "w"), indent=1)
    with open(f"{a.out}.csv", "w", newline="") as f:
        cols = ["type", "risk", "event", "market", "shares", "capital", "profit", "roi_pct", "apr_pct",
                "days", "fee_rate", "meets_min", "url", "note"]
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for o in verified:
            w.writerow(o)
    log(f"wrote {a.out}.json / {a.out}.csv")

    if not quiet:
      print("\n" + "=" * 100)
      for o in verified[:25]:
        print(f"{o['type']:20s} {o['risk']:14s} profit ${o['profit']:>9,.2f} on ${o['capital']:>11,.2f} "
              f"({o['roi_pct']:.3f}%) APR {o['apr_pct'] if o['apr_pct'] is None else round(o['apr_pct'],1)} "
              f"| {o['event'][:44]}")
      if not verified:
        print("no persistent arbitrage found in this snapshot")
    return payload


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=40)
    ap.add_argument("--verify-delay", type=float, default=6.0)
    ap.add_argument("--out", default="live")
    a = ap.parse_args()
    run(a.pages, a.verify_delay, a.out)


if __name__ == "__main__":
    main()
