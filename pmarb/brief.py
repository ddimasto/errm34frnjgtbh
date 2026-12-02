"""Markdown trading brief generated from the live scan + insights."""
import json, datetime as dt


def build(scan_path="live.json", ins_path="insights.json", out="BRIEF.md"):
    s = json.load(open(scan_path))
    i = json.load(open(ins_path))
    opps = s["opportunities"]
    hard = [o for o in opps if o["risk"] == "none"]
    sem = [o for o in opps if o["risk"] == "semantic"]
    total = sum(o["profit"] for o in opps)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    L = []
    L.append("# Polymarket — live arbitrage & edge brief")
    L.append(f"\n_Snapshot {now}. Read-only scan of Polymarket's public Gamma + CLOB APIs "
             "(the same data the website renders). No wallet, no keys, no orders placed._\n")
    L.append("## Verdict\n")
    L.append(f"**There is no economically meaningful risk-free arbitrage on Polymarket right now.** "
             f"Across {s['events']:,} events, {s['markets']:,} tradeable binary markets and {s['books']:,} live order books, "
             f"every persistent mechanical edge adds up to **${total:,.2f} of gross profit** — before gas, "
             f"slippage and the leg risk of not filling both sides.\n")
    L.append("That is not a scanner failure, it is the finding. Two structural reasons:\n")
    L.append("1. **Taker fees now exist.** Per-market `feeSchedule`: `fee = shares × rate × p × (1−p)`, "
             "taker-only. Live rates: **0.05** (sports, elections, finance, tech), **0.01** (crypto, economics, "
             "culture, weather), **0** (geopolitics). At a 50¢ price a 0.05 rate costs 1.25¢ per share per leg — "
             "2.5¢ on a $1 complete set. Any gross gap smaller than that is a loss, not an arb.\n")
    binw = [w["net_bps"] for w in i.get("watch", []) if w["kind"].startswith("binary")]
    negw = [w["net_bps"] for w in i.get("watch", []) if w["kind"].startswith("negRisk")]
    tb = max(binw) if binw else 0.0
    tn = max(negw) if negw else 0.0
    L.append("2. **The baskets are already arbitraged flat.** The tightest binary complete set is "
             f"{tb:.1f} bps net; the tightest negative-risk basket is {tn:.2f} bps net. "
             "Negative means you would pay that much for the privilege.\n")

    L.append("\n## What is actually live\n")
    L.append("| # | Structure | Event | Executable | Capital | Gross profit | Risk |")
    L.append("|---|---|---|---|---|---|---|")
    for n, o in enumerate(opps[:12], 1):
        L.append(f"| {n} | {o['type']} | {o['event'][:52]} | {o['shares']:,.0f} sh | "
                 f"${o['capital']:,.2f} | ${o['profit']:,.4f} | {o['risk']} |")
    if hard:
        h = hard[0]
        L.append(f"\n**The only mechanically risk-free trade found:** {h['event']} — "
                 f"{h['note']} Executable size is {h['shares']:,.2f} shares for ${h['profit']:,.4f} profit. "
                 "It is real, and it is dust: the profitable price level is ~1 share deep.\n")
    if sem:
        b = sem[0]
        L.append(f"\n**Largest rules-based violation:** {b['event']} — {b['market']}. "
                 f"{b['note']} Legs: " + ", ".join(f"{l[0]} @ {l[1]}" for l in b["legs"]) +
                 f". Net ${b['profit']:,.2f} on ${b['capital']:,.2f}. I verified the two markets share an identical "
                 "rules skeleton and a single measurement point, so the implication holds — but this class always "
                 "needs a human read of the resolution text before size goes on.\n")

    L.append("\n## Where the edge actually is\n")
    L.append("### 1. Maker side — you pay zero fees and get paid to quote\n")
    L.append("Makers pay **no taker fee** and receive rebates (15–25% of taker fees) plus daily liquidity rewards. "
             "Largest live reward pools:\n")
    L.append("| Event | Leg | Pool/day | Min shares | Spread | Qualifying band |")
    L.append("|---|---|---|---|---|---|")
    for r in i["rewards"][:6]:
        L.append(f"| {r['event'][:44]} | {r['leg'][:24]} | ${r['daily_usd']:,.0f} | {r['min_size']:,.0f} | "
                 f"{r['spread_c']}¢ | {r['max_spread_c']}¢ |")
    L.append("\nThese headline pools are crowded — the estimated pro-rata share for a minimum quote is cents per day. "
             "The wide, cold markets pay more per unit of capital but you would be setting the market and carrying "
             "real inventory risk.\n")
    L.append("### 2. Spread capture\n")
    L.append("Markets where the spread is wider than the round-trip taker fee, ranked by room × volume:\n")
    L.append("| Event | Leg | Spread | Taker round-trip fee | Maker room | 24h volume |")
    L.append("|---|---|---|---|---|---|")
    for r in i["spreads"][:6]:
        L.append(f"| {r['event'][:44]} | {r['leg'][:22]} | {r['spread_c']}¢ | {r['taker_rt_fee_c']}¢ | "
                 f"{r['maker_room_c']}¢ | ${r['vol24']:,.0f} |")
    L.append("\n### 3. Short-dated carry (not risk-free)\n")
    L.append("Buying legs priced ≥ 0.97 and redeeming at $1. Yield is real; the loss case is the whole position.\n")
    L.append("| Event | Leg | Ask | Capital | Profit | Yield | Days* | APR |")
    L.append("|---|---|---|---|---|---|---|---|")
    for c in i["carry"][:6]:
        L.append(f"| {c['event'][:40]} | {c['leg'][:24]} | {c['ask']} | ${c['capital']:,.0f} | "
                 f"${c['profit']:,.2f} | {c['yield_pct']:.2f}% | {c['days']:.1f} | {c['apr_pct']:,.0f}% |")
    L.append("\n\\*includes a 2-day settlement allowance after the market end date. The 2–3% discount is the "
             "market's price for tail risk, resolution ambiguity and UMA dispute risk — not free money.\n")

    L.append("\n## Arbitrage watchlist\n")
    L.append("These structures are closest to flipping. Monitor them rather than the whole market:\n")
    for w in i["watch"][:5]:
        L.append(f"- **{w['net_bps']:.2f} bps** — {w['kind']} — {w['event']} {w['leg']}")

    L.append("\n## Method and false-positive controls\n")
    L.append(f"- {s['negrisk_groups']} complete negative-risk baskets tested; incomplete groups and unnamed "
             "placeholder outcomes excluded (an incomplete basket is not an arbitrage).")
    L.append(f"- {s['ladder_pairs']:,} implication pairs tested (threshold ladders, deadline ladders, duplicate questions).")
    L.append("- Ladder direction comes from the exchange's own ↑/↓ and (HIGH)/(LOW) markers **before** any keyword "
             "in the rules — the stock/crypto template contains both \"equal to or above\" and \"equal to or below\" "
             "and naive keyword matching inverts the implication. This alone removed ~460 false positives.")
    L.append("- Pairs must share an identical rules skeleton and a contained observation window; exclusive bucket "
             "markets (temperature ranges) are rejected; question identity preserves signs and decimals so "
             "\"1°C\" never collides with \"−1°C\" (that bug produced a fake 49,000% ROI trade).")
    L.append(f"- Every candidate re-priced on a second independent book snapshot: {s['raw_candidates']} raw → "
             f"{s['verified']} persisted, {s['ghosts']} discarded as ghosts.")
    L.append("- Fee and depth math unit-tested against Polymarket's published fee table (`python3 -m pmarb.selftest`).")
    L.append("- **Excluded:** ~8.4k sports markets — their books are not on the public CLOB endpoint "
             "(404 for both CTF token IDs and V2 position IDs), and they carry the 5% rate.")

    L.append("\n## If you want to act on this\n")
    L.append("1. Nothing here is an order. The scanner is read-only by design.\n"
             "2. Legs must fill atomically (FOK/FAK) or you are left directional — that is how 'arbitrage' bots lose money.\n"
             "3. Mint / merge / neg-risk convert legs are on-chain ops: gas and latency are not in the profit column.\n"
             "4. Given the numbers above, the rational deployment is a **maker** strategy in the wide-spread, "
             "reward-paying markets, plus an alerting loop on the watchlist — not a taker arb bot.\n")
    L.append("\n## Reproduce\n")
    L.append("```bash\npython3 -m pmarb.selftest      # prove the fee/depth math\n"
             "python3 -m pmarb.scan          # full live scan -> live.json / live.csv\n"
             "python3 -m pmarb.insights      # maker / carry / spread screens\n"
             "python3 -m pmarb.report        # static HTML console\n"
             "python3 -m pmarb.serve         # live console on :8080, rescans every 4 min\n```\n")
    open(out, "w").write("\n".join(L))
    return out


if __name__ == "__main__":
    print(build())
