"""Plain-English maker plan with live numbers -> MAKER_PLAN.md"""
import json


def build():
    mk = json.load(open("maker_plan.json"))
    good, traps = mk["quotable"], mk["traps"]
    tc = json.load(open("taker_cost.json"))
    ports = {b: json.load(open(f"portfolio_{b}.json")) for b in (300, 1000, 3000)}
    L = []
    A = L.append

    A("# Maker strategy + watchlist alerting — what it is and how you earn\n")
    A("## 1. The one-sentence version\n")
    A("Right now you are a **taker**: you click a price and cross the spread. "
      "A **maker** posts a price and waits to be hit. On Polymarket the taker pays a fee and the maker pays "
      "**nothing** — and the maker gets paid extra for leaving useful orders on the book. "
      "\"Maker strategy\" just means: stop paying to trade, and get paid to be the price other people trade against.\n")

    A("## 2. The three income streams — and which you actually qualify for\n")
    A("| Stream | What it is | Open to a small account? |")
    A("|---|---|---|")
    A("| **Spread capture** | Buy at your bid, sell at your ask, keep the difference | Yes, immediately |")
    A("| **Liquidity rewards** | Daily cash pool per market, split by how much useful size you rest near the midpoint | **Yes — no volume requirement** |")
    A("| **Maker rebates** | A cut of the taker fees your fills generate | **No — needs $200,000 of 30-day maker volume** |")
    A("\nCorrection to what I said earlier: I quoted 15–25% rebates as if they were available to you. They are not. "
      "The rebate tier starts at $200k of 30-day maker-weighted volume, and fee-free (geopolitics) markets earn "
      "no rebate volume at all. **Liquidity rewards are the program that is actually open to you.**\n")

    A("## 3. The guaranteed win: stop crossing the spread\n")
    A("This needs no bot, no strategy and no risk beyond the trade you were going to do anyway. "
      "Same position, same size — posted as a resting limit order instead of a market order. "
      "Live prices, per **$1,000** deployed:\n")
    A("| Market | Price | Fee rate | Taker fee you stop paying | Spread you stop paying | Total saved |")
    A("|---|---|---|---|---|---|")
    for r in tc:
        A(f"| {r['market']} | {r['price']:.3f} | {r['rate']:.2f} | ${r['fee']:.2f} | ${r['spread']:.2f} | **${r['total']:.2f}** |")
    A("\nOn Marine Le Pen at 45.5¢ the taker fee alone is **2.7% of your stake**. Posting instead of taking is "
      "the single highest-certainty improvement available to you. The cost is that a resting order might not fill — "
      "you trade certainty of execution for price. Use post-only so you never accidentally take.\n")

    A("## 4. The capital-safe trick: two BUY orders = a two-sided quote\n")
    A("Normally market making means holding inventory to sell. You don't have to. On Polymarket:\n")
    A("> **A bid on NO at price p is economically an ask on YES at 1−p.**\n")
    A("So post **bid YES at 0.40** and **bid NO at 0.58**. Both are buy orders, funded with cash. "
      "The rewards program sees a genuine two-sided quote (it counts YES bids and NO bids on opposite sides of its score). "
      "You never short, never borrow, never need inventory.\n")
    A("- If **both** fill: you paid 0.98 for a YES+NO pair that redeems for exactly $1.00 → locked 2%.\n")
    A("- If **only one** fills: you own a directional position. *This is the actual risk.*\n")
    A("- While both rest: you accrue rewards every minute they qualify.\n")

    A("## 5. How the reward is actually calculated\n")
    A("Published scoring rule, which the calculator in `pmarb/maker.py` implements exactly:\n")
    A("```\nS(v,s) = ((v - s) / v)^2        v = max qualifying spread (cents), s = your distance from mid (cents)\n"
      "Q_one  = Σ S·(YES bid size) + Σ S·(NO ask size)\n"
      "Q_two  = Σ S·(YES ask size) + Σ S·(NO bid size)\n"
      "Q_min  = max(min(Q_one,Q_two), max(Q_one,Q_two)/3)   if mid in [0.10,0.90]\n"
      "         min(Q_one,Q_two)                            otherwise\n"
      "payout = your Q_min / everyone's Q_min  ×  rate_per_day\n```\n")
    A("Practical consequences: being **twice as close to the midpoint scores ~4× better** (it's quadratic); "
      "size counts linearly; one-sided quotes still score but at **one third**; outside a 0.10–0.90 midpoint "
      "one-sided scores **zero**; the book is sampled once a minute, 1,440 times a day; and "
      "**anything under $1/day is not paid at all**.\n")

    A("## 6. The trap — why the biggest pools are bait\n")
    A(f"The screen rejected **{len(traps)} markets** that looked like the best opportunities on raw pool size. Two real examples:\n")
    A("- *Ilhan Omar arrested by June 30, 2027* — **$200/day** pool. Real book: **5¢ bid / 94¢ ask**. "
      "The \"midpoint\" of 48¢ is an artifact of an 89¢ spread. Quote there and you buy a ~5% event for 47¢. "
      "The pool is large because nobody sane quotes it.\n")
    A("- *Vox holds Ministry of Justice* — **$100/day** pool. Book: 5¢ bid, a **19-share dust ask at 10¢**, then a wall at 95¢. "
      "Filtering by the 20-share minimum deletes the dust ask and produces a fake 50¢ fair value for a 5% event.\n")
    A("**Rule: never quote a market whose real spread is wider than its qualifying band.** "
      "A midpoint is only a consensus when there is genuine two-sided size behind it. "
      "The gate in the calculator requires spread ≤ band *and* minimum-size depth on both sides inside the band.\n")

    A("## 7. What actually survives the gate — live now\n")
    A(f"**{len(good)} quotable markets.** Top by estimated daily reward at the minimum qualifying size:\n")
    A("| Market | Pool/day | Min shares | Band | Bid YES | Bid NO | Capital | Est. share | Est. $/day |")
    A("|---|---|---|---|---|---|---|---|---|")
    for r in good[:12]:
        A(f"| {(r['group'] or r['question'])[:38]} | ${r['pool']:,.0f} | {r['min_size']:,.0f} | {r['max_spread_c']}¢ | "
          f"{r['bid_yes']} | {r['bid_no']} | ${r['capital']:,.0f} | {r['share_pct']:.1f}% | ${r['est_daily']:,.2f} |")
    A("\n### Starter portfolios (greedy: reward per dollar, max 2 markets per event)\n")
    A("| Budget | Markets | Capital used | Raw estimate | Planning estimate (50% haircut) |")
    A("|---|---|---|---|---|")
    for b, p in ports.items():
        A(f"| ${b:,} | {len(p['legs'])} | ${p['capital_used']:,.0f} | ${p['est_daily_raw']:,.2f}/day | "
          f"**${p['est_daily_planning']:,.2f}/day** |")
    A("\n**Read those numbers correctly.** They are the *reward side only*, computed from one snapshot. "
      "They assume your quote stays qualifying all day and that competition does not change. "
      "They do **not** subtract the loss side — adverse selection, one-sided fills, inventory carried to resolution. "
      "I can compute the reward side exactly from the book; **nobody can compute the loss side from a snapshot.** "
      "The list is dominated by weather markets, which is precisely where the pools are fat because temperature "
      "forecasts move hourly and stale quotes get picked off. Treat the planning column as a ceiling to be "
      "discounted by your own fill experience, not as income.\n")

    A("## 8. Watchlist alerting — the other half\n")
    A("Arbitrage here is not a standing opportunity, it is an **event**: a book dislocates for a few seconds and "
      "someone takes it. You cannot watch 21,000 books, so you watch the ~25 structures closest to flipping and "
      "get pinged when one crosses. From the last scan the tightest basket was **−1.33 bps** from being free money "
      "(Fed Decision in December). That is the one worth an alert, not the other 21,000.\n")
    A("The running console now fires three alert types, logged to `alerts.jsonl` and shown at the top of the dashboard:\n")
    A("- **ARB** — a verified, re-checked arbitrage worth ≥ $5.\n")
    A("- **FLIP** — a watchlist basket crosses from negative to positive net edge after fees.\n")
    A("- **MAKER** — a quotable market whose conservative reward estimate clears $5/day on ≤ $300 of capital.\n")

    A("## 9. What I'd actually do, in order\n")
    A("1. **Today, no code:** switch every order you place to a post-only resting limit order. "
      "That is a certain saving of 0.1–2.7% per trade depending on category. Nothing else on this page has that certainty.\n")
    A("2. **This week, small:** pick 3–5 markets from the quotable table with a $20–50 minimum. "
      "Post the two bids. Watch what actually fills and what you actually get paid at midnight UTC. "
      "Two weeks of real payout data beats any estimate I can produce.\n")
    A("3. **Only then, automate:** the reward share decays the moment the midpoint moves away from your quote, "
      "so real rewards farming is a cancel/replace loop, not a set-and-forget. That is a bot, and it needs "
      "inventory limits and a kill switch before it needs speed.\n")
    A("4. **Keep the alerting running** regardless — it costs nothing and it is the only way you will ever catch "
      "a genuine arbitrage on this venue.\n")
    A("\n---\n_Nothing here is an order or investment advice. The scanner is read-only: no keys, no wallet, no trades. "
      "Reward estimates are single-snapshot upper bounds before trading losses._")
    open("MAKER_PLAN.md", "w").write("\n".join(L))
    return "MAKER_PLAN.md"


if __name__ == "__main__":
    print(build())
