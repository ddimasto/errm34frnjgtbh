"""Self-contained HTML console for the Polymarket scanner (no external assets)."""
import html, json, datetime as dt

CSS = """
:root{--bg:#0b0e14;--panel:#131822;--line:#222a38;--fg:#e6edf3;--dim:#8b98ab;
--green:#3fb950;--red:#f85149;--amber:#d29922;--blue:#58a6ff;--purple:#bc8cff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 ui-sans-serif,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1500px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 10px;display:flex;align-items:center;gap:8px}
.sub{color:var(--dim);font-size:13px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:12px;margin:18px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px}
.card .k{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.card .v{font-size:22px;font-weight:650;margin-top:4px}
.verdict{background:linear-gradient(90deg,#1a1f2e,#131822);border:1px solid var(--line);
border-left:3px solid var(--amber);border-radius:10px;padding:16px 18px;margin:16px 0}
.verdict b{color:var(--amber)}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th{background:#182030;color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.05em;
text-align:left;padding:9px 10px;white-space:nowrap;cursor:pointer;user-select:none}
td{padding:9px 10px;border-top:1px solid var(--line);vertical-align:top}
tr:hover td{background:#161d2b}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.tag{display:inline-block;padding:1px 7px;border-radius:20px;font-size:11px;border:1px solid var(--line)}
.t-none{color:var(--green);border-color:#1f4429;background:#11211a}
.t-sem{color:var(--purple);border-color:#3a2d55;background:#1a1526}
.t-exh{color:var(--amber);border-color:#4a3a12;background:#211c10}
.t-risk{color:var(--red);border-color:#4a2222;background:#211313}
.pos{color:var(--green)}.neg{color:var(--red)}.dim{color:var(--dim)}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
.note{color:var(--dim);font-size:12px;margin:6px 0 0}
details{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:12px 0}
summary{cursor:pointer;font-weight:600}
details p,details li{color:#c3cdda;font-size:13px}
.legs{font-size:11px;color:var(--dim);font-variant-numeric:tabular-nums}
.pill{font-size:11px;color:var(--dim);border:1px solid var(--line);border-radius:20px;padding:2px 9px}
footer{color:var(--dim);font-size:12px;margin:34px 0 10px;border-top:1px solid var(--line);padding-top:14px}
"""

JS = """
document.querySelectorAll('table').forEach(t=>{
 t.querySelectorAll('th').forEach((th,i)=>{th.onclick=()=>{
  const tb=t.tBodies[0],rows=[...tb.rows];
  const dir=th.dataset.d==='1'?-1:1;th.dataset.d=dir===1?'1':'0';
  rows.sort((a,b)=>{const x=a.cells[i].dataset.v??a.cells[i].innerText,y=b.cells[i].dataset.v??b.cells[i].innerText;
   const nx=parseFloat(x),ny=parseFloat(y);
   return (isNaN(nx)||isNaN(ny))?dir*String(x).localeCompare(String(y)):dir*(nx-ny);});
  rows.forEach(r=>tb.appendChild(r));};});});
"""


def esc(x):
    return html.escape(str(x if x is not None else ""))


def money(x, dp=2):
    return f"${x:,.{dp}f}"


def table(cols, rows):
    """cols: (header, key, kind) kind in {'text','num','tag','link'}"""
    h = "".join(f"<th>{esc(c[0])}</th>" for c in cols)
    body = []
    for r in rows:
        tds = []
        for _, k, kind in cols:
            v = r.get(k)
            if kind == "num":
                if isinstance(v, (int, float)):
                    nv = v
                else:
                    import re as _re
                    m = _re.search(r"-?[\d,]+\.?\d*", str(v))
                    nv = float(m.group(0).replace(",", "")) if m else 0
                tds.append(f'<td class="num" data-v="{nv}">{v}</td>')
            elif kind == "link":
                tds.append(f'<td><a href="{esc(v)}" target="_blank" rel="noopener">open ↗</a></td>')
            elif kind == "raw":
                tds.append(f"<td>{v}</td>")
            else:
                tds.append(f"<td>{esc(v)}</td>")
        body.append("<tr>" + "".join(tds) + "</tr>")
    return f"<table><thead><tr>{h}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def render(scan, ins, status="", alerts=None, maker_rows=None):
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    opps = scan.get("opportunities", [])
    hard = [o for o in opps if o["risk"] == "none"]
    soft = [o for o in opps if o["risk"] != "none"]
    total_profit = sum(o["profit"] for o in opps)
    best_watch = ins["watch"][0]["net_bps"] if ins.get("watch") else 0

    cards = [
        ("Events scanned", f"{scan.get('events',0):,}"),
        ("Binary markets", f"{scan.get('markets',0):,}"),
        ("Order books", f"{scan.get('books',0):,}"),
        ("negRisk baskets", f"{scan.get('negrisk_groups',0):,}"),
        ("Implication pairs", f"{scan.get('ladder_pairs',0):,}"),
        ("Verified arbs", f"{len(opps)}"),
        ("Total extractable", money(total_profit)),
        ("Tightest basket", f"{best_watch:.1f} bps"),
    ]
    cardhtml = "".join(f'<div class="card"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div></div>'
                       for k, v in cards)

    if total_profit < 50:
        verdict = ("<b>No economically meaningful risk-free arbitrage is live.</b> "
                   f"Every mechanical edge found across {scan.get('markets',0):,} markets totals "
                   f"{money(total_profit)} of gross profit before gas and slippage. "
                   "The complete-set and negative-risk baskets are arbitraged to within a few basis points, "
                   "and Polymarket's taker fee (1%–5% &times; p(1&minus;p)) is larger than the residual gaps. "
                   "The tradable edge on this venue is now <b>maker-side</b> (zero fees + rebates + liquidity rewards) "
                   "and <b>short-dated carry</b>, both quantified below.")
    else:
        verdict = (f"<b>{len(opps)} verified opportunities</b> totalling {money(total_profit)} gross profit. "
                   "Check the executable size column before acting — most edges are depth-limited.")

    def orow(o):
        cls = {"none": "t-none", "semantic": "t-sem", "exhaustiveness": "t-exh"}.get(o["risk"], "t-risk")
        return {
            "type": o["type"],
            "risk": f'<span class="tag {cls}">{esc(o["risk"])}</span>',
            "event": o["event"][:58],
            "detail": o["market"][:58],
            "legs": '<div class="legs">' + " &nbsp; ".join(f"{esc(l[0])} @{l[1]}" for l in o["legs"][:8]) + "</div>",
            "shares": f'{o["shares"]:,.0f}',
            "capital": money(o["capital"]),
            "profit": f'<span class="pos">{money(o["profit"])}</span>',
            "roi": f'{o["roi_pct"]:.3f}%',
            "apr": ("—" if o.get("apr_pct") is None else f'{o["apr_pct"]:,.1f}%'),
            "min": "ok" if o.get("meets_min") else "below min",
            "url": o["url"],
            "_shares": o["shares"], "_cap": o["capital"], "_p": o["profit"], "_roi": o["roi_pct"],
            "_apr": o.get("apr_pct") or 0,
        }

    arbcols = [("Type", "type", "text"), ("Risk", "risk", "raw"), ("Event", "event", "text"),
               ("Legs", "legs", "raw"), ("Shares", "_shares", "num"), ("Capital", "_cap", "num"),
               ("Profit", "_p", "num"), ("ROI", "_roi", "num"), ("APR", "_apr", "num"),
               ("Min size", "min", "text"), ("", "url", "link")]
    arbrows = []
    for o in opps:
        r = orow(o)
        r["_shares"] = f'{o["shares"]:,.0f}'
        r["_cap"] = money(o["capital"])
        r["_p"] = money(o["profit"])
        r["_roi"] = f'{o["roi_pct"]:.3f}%'
        r["_apr"] = "—" if o.get("apr_pct") is None else f'{o["apr_pct"]:,.1f}%'
        arbrows.append(r)
    arb_html = table(arbcols, arbrows) if arbrows else '<p class="note">None in this snapshot.</p>'

    watch = [{"kind": w["kind"], "event": w["event"][:52], "leg": w["leg"][:26],
              "bps": f'{w["net_bps"]:.2f}', "fee": w["fee_rate"], "url": w["url"]} for w in ins.get("watch", [])]
    watch_html = table([("Structure", "kind", "text"), ("Event", "event", "text"), ("Leg", "leg", "text"),
                        ("Net edge (bps)", "bps", "num"), ("Fee rate", "fee", "num"), ("", "url", "link")], watch)

    rew = [{"event": r["event"][:48], "leg": r["leg"][:26], "pool": f'${r["daily_usd"]:,.0f}',
            "est": f'${r["est_daily_usd"]:,.2f}', "share": f'{r["est_share_pct"]:.2f}%',
            "min": f'{r["min_size"]:,.0f}', "spread": f'{r["spread_c"]}c', "band": f'{r["max_spread_c"]}c',
            "cold": "cold — you would set the market" if r.get("cold_market") else "competitive",
            "url": r["url"]} for r in ins.get("rewards", [])]
    rew_html = table([("Event", "event", "text"), ("Leg", "leg", "text"), ("Pool/day", "pool", "num"),
                      ("Est. $/day", "est", "num"), ("Est. share", "share", "num"),
                      ("Min shares", "min", "num"), ("Spread", "spread", "text"),
                      ("Qualifying band", "band", "text"), ("Competition", "cold", "text"), ("", "url", "link")], rew)

    spr = [{"event": s["event"][:48], "leg": s["leg"][:26], "bid": s["bid"], "ask": s["ask"],
            "sp": f'{s["spread_c"]}c', "fee": f'{s["taker_rt_fee_c"]}c', "room": f'{s["maker_room_c"]}c',
            "vol": f'${s["vol24"]:,.0f}', "rw": f'${s["rewards_daily"]:,.0f}', "url": s["url"]}
           for s in ins.get("spreads", [])]
    spr_html = table([("Event", "event", "text"), ("Leg", "leg", "text"), ("Bid", "bid", "num"),
                      ("Ask", "ask", "num"), ("Spread", "sp", "text"), ("Taker round-trip fee", "fee", "text"),
                      ("Maker room", "room", "text"), ("24h volume", "vol", "num"),
                      ("Rewards/day", "rw", "num"), ("", "url", "link")], spr)

    car = [{"event": c["event"][:48], "leg": c["leg"][:28], "ask": c["ask"],
            "cap": f'${c["capital"]:,.0f}', "profit": f'${c["profit"]:,.2f}',
            "y": f'{c["yield_pct"]:.3f}%', "d": f'{c["days"]:.1f}', "apr": f'{c["apr_pct"]:,.0f}%',
            "fee": c["fee_rate"], "url": c["url"]} for c in ins.get("carry", [])]
    car_html = table([("Event", "event", "text"), ("Leg", "leg", "text"), ("Ask", "ask", "num"),
                      ("Capital", "cap", "num"), ("Profit", "profit", "num"), ("Yield", "y", "text"),
                      ("Days*", "d", "num"), ("APR", "apr", "text"), ("Fee", "fee", "num"), ("", "url", "link")], car)

    alerts = alerts or []
    maker_rows = maker_rows or []
    al_html = ("<table><thead><tr><th>When (UTC)</th><th>Kind</th><th>Alert</th><th></th></tr></thead><tbody>"
               + "".join(f'<tr><td class="dim">{esc(a["ts"])}</td><td><span class="tag t-none">{esc(a["kind"])}</span></td>'
                         f'<td>{esc(a["msg"])}</td><td><a href="{esc(a["url"])}" target="_blank">open ↗</a></td></tr>'
                         for a in alerts[:25]) + "</tbody></table>") if alerts else \
              '<p class="note">No alerts yet. The loop fires on: a verified arb worth &ge; $5, a watchlist basket crossing to a positive net edge, or a quotable market whose conservative reward estimate clears $5/day on &le; $300 of capital.</p>'
    mk_html = table([("Market", "q", "text"), ("Pool/day", "pool", "num"), ("Min shares", "min", "num"),
                     ("Band", "v", "text"), ("Bid YES", "by", "num"), ("Bid NO", "bn", "num"),
                     ("Capital", "cap", "num"), ("Est $/day", "est", "num"), ("Share", "sh", "num"),
                     ("", "url", "link")],
                    [{"q": (r["group"] or r["question"])[:44], "pool": f'${r["pool"]:,.0f}',
                      "min": f'{r["min_size"]:,.0f}', "v": f'{r["max_spread_c"]}¢',
                      "by": r["bid_yes"], "bn": r["bid_no"], "cap": f'${r["capital"]:,.0f}',
                      "est": f'${r["est_daily"]:,.2f}', "sh": f'{r["share_pct"]:.1f}%', "url": r["url"]}
                     for r in maker_rows]) if maker_rows else '<p class="note">Loading maker screen…</p>'

    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polymarket Arbitrage Console</title><style>{CSS}</style></head><body><div class="wrap">
<h1>Polymarket — Arbitrage &amp; Edge Console</h1>
<div class="sub">Snapshot {now} · read-only public API (Gamma + CLOB) · no keys, no orders placed · {esc(status)}</div>
<div class="cards">{cardhtml}</div>
<div class="verdict">{verdict}</div>

<h2>0 · Alert feed <span class="pill">watchlist alerting</span></h2>
{al_html}

<h2>0b · Quotable reward markets <span class="pill">two BUY orders = two-sided liquidity</span></h2>
<p class="note">Bid YES and bid NO at the prices shown. Both resting = a two-sided quote scored by the rewards program,
funded entirely with cash, no inventory and no shorting. If both fill you own a complete set bought below $1.
Estimates are a single-snapshot share of the daily pool, before adverse-selection losses — treat as an upper bound.</p>
{mk_html}

<h2>1 · Verified arbitrage <span class="pill">re-checked on a second book snapshot</span></h2>
<p class="note">Fee-aware and depth-aware. "Shares" is the executable size at the quoted levels, not the top-of-book illusion.
<span class="tag t-none">none</span> = mechanically risk-free ·
<span class="tag t-sem">semantic</span> = depends on a rules implication you must confirm ·
<span class="tag t-exh">exhaustiveness</span> = pays $1 only if a listed outcome wins.</p>
{arb_html}

<h2>2 · Arbitrage watchlist — how tight the market is</h2>
<p class="note">Net edge after taker fees on the tightest complete sets and negative-risk baskets. Negative = no arbitrage.
These are the structures to monitor: they are the first to flip when a book dislocates.</p>
{watch_html}

<h2>3 · Maker liquidity rewards <span class="pill">makers pay zero taker fee</span></h2>
<p class="note">Estimated pro-rata share of the daily reward pool if you post the minimum qualifying size inside the
spread band. This is an <b>upper-bound estimate</b>, not a promise: the real program scores two-sided depth, and
"cold" markets pay well precisely because quoting them means taking real inventory risk.</p>
{rew_html}

<h2>4 · Spread capture room</h2>
<p class="note">Markets where the quoted spread exceeds the round-trip taker fee — i.e. there is room for a maker to
quote inside and still be paid. Ranked by room × volume.</p>
{spr_html}

<h2>5 · Short-dated carry <span class="tag t-risk">not risk-free</span></h2>
<p class="note">Buy a leg priced ≥ 0.97 and redeem at $1. *Days includes a 2-day settlement allowance after the market end date.
This is a real yield, but the loss case is a 100% loss of the position: tail events, UMA disputes and resolution
ambiguity are exactly what the 2–3% discount is paying you for. Size accordingly.</p>
{car_html}

<details><summary>Methodology, fee model and what was excluded</summary>
<p><b>Fee model.</b> Per-market <code>feeSchedule</code> from Gamma: fee = shares × rate × p × (1−p), taker only, makers zero.
Rates seen live: 0.05 (sports, elections, finance, tech), 0.01 (crypto, economics, culture, weather), 0 (geopolitics).
Every edge on this page is computed net of that fee, on the actual executable depth.</p>
<p><b>Structures tested.</b> (1) Binary complete set: buy YES+NO below $1, or mint for $1 and sell both above $1.
(2) Negative-risk baskets over a <i>complete</i> outcome group: short all YES (mint via split+convert, sell every leg — ends flat),
long all NO (redeems ≥ n−1), long all YES (needs a provably exhaustive outcome set).
(3) Implication/dominance pairs: threshold ladders, deadline ladders and duplicate questions, where A resolving YES forces B to resolve YES.</p>
<p><b>False-positive controls.</b> Ladder direction is taken from the exchange's own ↑/↓ and (HIGH)/(LOW) markers before any
keyword in the rules, because the stock/crypto rules template contains both "equal to or above" and "equal to or below".
Pairs must share an identical rules skeleton and a contained observation window (a market created later cannot imply one created earlier).
Exclusive bucket markets (e.g. temperature ranges) are rejected. Question identity preserves signs and decimals so "1°C" never
collides with "−1°C". Every candidate is re-fetched and re-priced on a second independent snapshot; vanished quotes are discarded as ghosts.
The arbitrage math itself is covered by unit tests against the published fee table.</p>
<p><b>Excluded.</b> Sports markets (~8.4k) — their books are not served by the public CLOB endpoint (404 on both CTF token IDs and
V2 position IDs), and they carry the 5% fee rate. Closed, archived, non-accepting and non-binary markets. Negative-risk groups with any
missing, closed or unnamed placeholder outcome — an incomplete basket is not an arbitrage.</p>
<p><b>Execution reality.</b> Nothing here is an order. Legs must fill atomically or you are left with directional risk;
Polymarket's CLOB offers FOK/FAK for that. Mint/merge/convert legs are on-chain operations with latency and gas.
Profit figures are gross of gas, and assume you are the taker on every leg.</p>
</details>

<footer>Generated by the local scanner in <code>pmarb/</code>. Data: gamma-api.polymarket.com and clob.polymarket.com, public read-only endpoints.
This is analysis, not investment advice, and not an offer to trade.</footer>
</div><script>{JS}</script></body></html>"""


def build_files(scan_path="live.json", ins_path="insights.json", out="polymarket_console.html"):
    scan = json.load(open(scan_path))
    ins = json.load(open(ins_path))
    h = render(scan, ins)
    open(out, "w").write(h)
    return out


if __name__ == "__main__":
    print(build_files())
