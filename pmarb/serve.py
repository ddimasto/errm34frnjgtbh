"""Live monitoring console: rescans Polymarket on a loop and serves the dashboard."""
import json, threading, time, traceback, http.server, socketserver, datetime as dt
from . import scan, insights, report, maker

STATE = {"scan": None, "ins": None, "last": None, "runs": 0, "err": None, "busy": True,
         "alerts": [], "maker": []}
INTERVAL = 240


def loop():
    while True:
        try:
            STATE["busy"] = True
            payload = scan.run(pages=40, verify_delay=5.0, out="live", quiet=True)
            ins = insights.build()
            good, traps = maker.build()
            al = []
            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            for o in payload["opportunities"]:
                if o["profit"] >= 5:
                    al.append({"ts": ts, "kind": "ARB", "msg": f"{o['type']} {o['event'][:48]} — ${o['profit']:.2f} on ${o['capital']:.0f}", "url": o["url"]})
            for w in ins["watch"]:
                if w["net_bps"] >= 0:
                    al.append({"ts": ts, "kind": "FLIP", "msg": f"{w['kind']} {w['event'][:48]} crossed to +{w['net_bps']:.2f} bps", "url": w["url"]})
            for r in good:
                if r["est_daily"] * 0.5 >= 5 and r["capital"] <= 300:
                    al.append({"ts": ts, "kind": "MAKER", "msg": f"{(r['group'] or r['question'])[:40]} — pool ${r['pool']:.0f}/day, quote {r['bid_yes']}/{r['bid_no']} for ${r['capital']:.0f}", "url": r["url"]})
            if al:
                with open("alerts.jsonl", "a") as f:
                    for a in al:
                        f.write(json.dumps(a) + "\n")
            STATE["alerts"] = (al + STATE["alerts"])[:60]
            STATE["maker"] = good[:15]
            STATE.update(scan=payload, ins=ins, last=dt.datetime.now(dt.timezone.utc).isoformat(),
                         runs=STATE["runs"] + 1, err=None)
            open("polymarket_console.html", "w").write(report.render(payload, ins, f"auto-refresh #{STATE['runs']}", STATE["alerts"], STATE["maker"]))
        except Exception as e:
            STATE["err"] = f"{e}\n{traceback.format_exc()[-800:]}"
            print(STATE["err"], flush=True)
        finally:
            STATE["busy"] = False
        time.sleep(INTERVAL)


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/data"):
            body = json.dumps({"scan": STATE["scan"], "insights": STATE["ins"],
                               "last": STATE["last"], "runs": STATE["runs"], "err": STATE["err"]}).encode()
            ctype = "application/json"
        elif self.path.startswith("/health"):
            body = b"ok"; ctype = "text/plain"
        else:
            if STATE["scan"]:
                status = f"scan #{STATE['runs']} at {STATE['last']}" + (" · rescanning…" if STATE["busy"] else "")
                body = report.render(STATE["scan"], STATE["ins"], status, STATE["alerts"], STATE["maker"]).encode()
            else:
                body = (b"<html><head><meta http-equiv='refresh' content='10'></head>"
                        b"<body style='background:#0b0e14;color:#e6edf3;font-family:sans-serif;padding:40px'>"
                        b"<h2>Scanning Polymarket...</h2><p>Fetching ~2,000 events and ~22,000 order books. "
                        b"First render takes about 90 seconds.</p></body></html>")
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("0.0.0.0", 8080), H) as httpd:
        print("console on :8080", flush=True)
        httpd.serve_forever()
