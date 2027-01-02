#!/usr/bin/env python3
"""Local dashboard: Paper tab + Live Read-Only tab. Run: python3 dashboard.py"""
import html, json, os, threading, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from desk import run_replay
from live import live_report

def paper_html() -> str:
    r = run_replay(); cards = ""
    for name, d in r["ledgers"].items():
        s = d["summary"]
        rows = "".join(f"<tr><td>{html.escape(str(t.get('ts','')))}</td><td>{html.escape(t['action'])}</td>"
                       f"<td>{html.escape(t['token'])}</td><td>{t.get('pnl_usd','')}</td></tr>" for t in d["trades"])
        cards += (f"<section><h2>{html.escape(name)} (separate virtual ledger)</h2>"
                  f"<p>Start ${s['start_usd']} · Equity ${s['equity_usd']} · Hypothetical P&amp;L ${s['hypothetical_pnl_usd']} · "
                  f"Closed {s['closed_trades']} (W{s['wins']}/L{s['losses']}) · Max drawdown {s['max_drawdown_pct']}%</p>"
                  f"<table><tr><th>Time</th><th>Action</th><th>Token</th><th>P&amp;L $</th></tr>{rows}</table></section>")
    log_rows = ""
    for row in r["log"]:
        if "rejected" in row:
            log_rows += f"<tr><td>{row['ts']}</td><td>{html.escape(row['token'])}</td><td colspan=3>REJECTED: {html.escape(', '.join(row['rejected']))}</td></tr>"
        else:
            a = row["assessments"]
            cells = "".join(f"<td>{html.escape(a['model'])} {a['score']} ({html.escape(a['mode'])})</td>" for a in a)
            log_rows += (f"<tr><td>{row['ts']}</td><td>{html.escape(row['token'])}</td>{cells}"
                         f"<td>{'agree' if row['models_agree'] else 'DISAGREE'}</td></tr>")
    return (paper_live_html()+f"<p class=warn><strong>PAPER ONLY.</strong> $100 virtual per model. No wallet, no real orders.</p>"
            f"{cards}<h2>Research log</h2><table><tr><th>Time</th><th>Token</th><th>Models</th>"
            f"<th>Agreement</th></tr>{log_rows}</table>")

from desk import ANALYST_NAME, REVIEWER_NAME, SLOT_NAME
AI_MODELS = (SLOT_NAME, ANALYST_NAME, REVIEWER_NAME)

def _last_ai_decision(st: dict, name: str) -> dict | None:
    """Normalized last_ai_decisions, with fallback to older ai_autonomous
    rounds already persisted on Render so reasoning shows immediately."""
    rec = (st.get("last_ai_decisions") or {}).get(name)
    if isinstance(rec, dict) and rec.get("decisions"):
        return rec
    legacy = (st.get("ai_autonomous") or {}).get(name) or {}
    decisions = legacy.get("decisions") or {}
    if not decisions or not all(
            isinstance(d, dict)
            and str(d.get("mode", "")).startswith("AI autonomous (")
            and " via OpenRouter free" in str(d.get("mode", ""))
            for d in decisions.values()):
        return None
    symbols, rows, counts = st.get("symbols") or {}, [], {"buy": 0, "sell": 0, "hold": 0}
    for mint, d in decisions.items():
        action = d.get("action") if d.get("action") in counts else "hold"
        counts[action] += 1
        reasons = d.get("reasons") or []
        rows.append({"mint": mint, "symbol": symbols.get(mint, mint[:8]),
                     "action": action,
                     "reasoning": reasons[0] if reasons else "AI gave no reasoning",
                     "confidence": d.get("confidence"),
                     "size_pct_of_cash": d.get("size_pct_of_cash"),
                     "sell_pct_of_position": d.get("sell_pct_of_position"),
                     "risks": d.get("missing_or_risk") or [],
                     "execution": d.get("execution")})
    first = next(iter(decisions.values()))
    return {"model": name, "model_id": first.get("model_id"),
            "timestamp": legacy.get("last_round_at"),
            "summary": " · ".join(f"{a} {counts[a]}" for a in counts),
            "decisions": rows}

def _last_ai_failure(st: dict, name: str) -> dict | None:
    """Sanitized last AI failure: stored record, else derived from a
    persisted legacy round whose mode says the call failed/was unavailable
    (so the reason shows immediately, before the next round runs)."""
    rec = (st.get("ai_last_failures") or {}).get(name)
    if isinstance(rec, dict) and rec.get("detail"):
        return rec
    legacy = (st.get("ai_autonomous") or {}).get(name) or {}
    decisions = legacy.get("decisions") or {}
    for d in decisions.values():
        if not isinstance(d, dict):
            continue
        mode = str(d.get("mode", ""))
        if "OpenRouter failed" in mode or mode.startswith("AI unavailable"):
            reasons = d.get("reasons") or []
            return {"model": name, "model_id": d.get("model_id"),
                    "timestamp": legacy.get("last_round_at"),
                    "key_slot": None, "error_type": None,
                    "http_status": None,
                    "detail": (reasons[0] if reasons else mode),
                    "cooldown_until": None}
    return None

def _failure_html(fail: dict) -> str:
    bits = [str(fail.get("timestamp") or "time unknown")]
    if fail.get("model_id"):
        bits.append(str(fail["model_id"]))
    if fail.get("key_slot"):
        bits.append(str(fail["key_slot"]))
    if fail.get("error_type"):
        bits.append(str(fail["error_type"])
                    + (f" {fail['http_status']}" if fail.get("http_status") else ""))
    if fail.get("cooldown_until"):
        bits.append(f"cooldown until {fail['cooldown_until']}")
    return (f"<p class=warn>Last AI attempt failed — "
            f"{html.escape(' · '.join(bits))}: "
            f"{html.escape(str(fail.get('detail') or ''))} "
            "The request counter counts attempts, so it rises even when "
            "a round fails and no position is taken.</p>")

def ai_model_names(st: dict) -> tuple:
    fb = st.get("reviewer_fallback") or {}
    return (SLOT_NAME, ANALYST_NAME, fb.get("name") or REVIEWER_NAME)

def last_ai_decisions_html(st: dict) -> str:
    out = "<h2>Last AI decisions</h2>"
    for name in ai_model_names(st):
        rec = _last_ai_decision(st, name)
        fail = _last_ai_failure(st, name)
        out += f"<section><h3>{html.escape(name)}</h3>"
        if fail and (not rec or str(fail.get("timestamp") or "") >=
                     str(rec.get("timestamp") or "")):
            out += _failure_html(fail)
        if not rec:
            out += "<p>No AI decision round recorded yet.</p></section>"
            continue
        out += (f"<p>{html.escape(str(rec.get('timestamp') or 'timestamp unknown'))}"
                f" · {html.escape(str(rec.get('summary') or ''))}</p>"
                "<table><tr><th>Token</th><th>Action</th><th>Reasoning</th></tr>")
        for d in rec.get("decisions") or []:
            details = []
            if d.get("size_pct_of_cash") is not None:
                details.append(f"size {d['size_pct_of_cash']}% of cash")
            if d.get("sell_pct_of_position") is not None:
                details.append(f"sell {d['sell_pct_of_position']}% of position")
            if d.get("confidence") is not None:
                details.append(f"confidence {d['confidence']}")
            if d.get("execution"):
                details.append(str(d["execution"]))
            if d.get("risks"):
                details.append("risks: " + ", ".join(str(x) for x in d["risks"]))
            reasoning = html.escape(str(d.get("reasoning") or "AI gave no reasoning"))
            if details:
                reasoning += f"<br><small>{html.escape(' · '.join(details))}</small>"
            out += (f"<tr><td title=\"{html.escape(str(d.get('mint', '')), quote=True)}\">"
                    f"{html.escape(str(d.get('symbol') or d.get('mint', '')[:8]))}</td>"
                    f"<td>{html.escape(str(d.get('action', 'hold')).upper())}</td>"
                    f"<td>{reasoning}</td></tr>")
        out += "</table></section>"
    return out

def copycat_html(st: dict) -> str:
    cc = st.get("copycat") or {}
    if not cc:
        return ("<section><h3>Copycat (smart-money accumulation)</h3>"
                "<p>Rules ledger starting next cycle. Pure rules, no AI: "
                "several distinct wallets buying size in 20m with small "
                "sells (GeckoTerminal free pool trades) -> $5 paper entry "
                "at current price. Not proven-wallet mirroring: no free "
                "wallet-PnL feed exists (GMGN 403, Birdeye key/paid, "
                "Solana RPC 429).</p></section>")
    out = ("<section><h3>Copycat signals (rules, no AI)</h3>"
           f"<p>{html.escape(str(cc.get('data_source','')))}"
           f" · last check {html.escape(str(cc.get('last_check_at','')))}</p>")
    sigs = list(reversed(cc.get("signals") or []))[:8]
    if not sigs:
        out += "<p>No accumulation signal yet — holding $100 cash.</p></section>"
        return out
    out += ("<table><tr><th>Time</th><th>Token</th><th>Signal</th>"
            "<th>Evidence</th></tr>")
    for g in sigs:
        wallets = ", ".join(html.escape(w[:6]) + "…" for w in g.get("wallets") or [])
        ev = (f"{g.get('size_buyers')} size buyers ({wallets}) · buy "
              f"${g.get('buy_volume_usd')} vs sell ${g.get('sell_volume_usd')} "
              f"in {g.get('window_minutes')}m · their avg "
              f"${g.get('their_avg_entry_usd')} · our entry "
              f"${g.get('our_entry_usd')} ({g.get('entry_premium_pct')}% "
              f"premium, ~{g.get('signal_delay_minutes')}m delay) · "
              + html.escape("; ".join(g.get("reasons") or [])))
        out += (f"<tr><td>{html.escape(str(g.get('ts','')))}</td>"
                f"<td>{html.escape(str(g.get('symbol','')))}</td>"
                f"<td>{html.escape(str(g.get('signal') or 'skipped'))}"
                f"{' · ENTERED $5' if g.get('entered') else ''}</td>"
                f"<td>{ev}</td></tr>")
    return out + "</table></section>"

def paper_live_html(st: dict | None = None) -> str:
    if st is None:
        try:
            st=json.loads((Path(__file__).parent/"output"/"paper_live_state.json").read_text())
        except Exception:
            return "<h2>Live paper trades (real prices, virtual $)</h2><p>No cycle yet — first runs on startup.</p>"
    _b=st.get('ai_budget') or {}
    _per_key=_b.get('used_by_key') or {}
    _keys=" · ".join(f"{k} {v}/{_b.get('limit_per_key',48)}" for k,v in _per_key.items() if k in (_b.get('slots') or ['key1']))
    _p=st.get('persistence') or {}
    _persist=("Persistence: GitHub Gist (survives Render restarts)"+(f" — last error: {_p['error']}" if _p.get('error') else "") if _p.get('configured') else "Persistence: LOCAL FILE ONLY — Render restarts wipe ledgers until MEMECOIN_STATE_GIST_ID + GITHUB_GIST_TOKEN are set")
    _warn="".join(f"<p class=warn>{html.escape(w)}</p>" for w in (st.get('openrouter_key_warnings') or []))
    _fb=st.get('reviewer_fallback') or {}
    _rev_short=str(_fb.get('name') or REVIEWER_NAME).replace(' reviewer','')
    _swaps=_fb.get('swaps') or []
    _swap_html=""
    if _swaps:
        _last=_swaps[-1]
        _swap_html=(f"<p class=warn>Reviewer auto-swapped {html.escape(str(_last.get('at','')))}: "
                    f"{html.escape(str(_last.get('from_model','')))} -&gt; {html.escape(str(_last.get('to_model','')))} "
                    f"({html.escape(str(_last.get('reason','')))}). Ledger carried over; "
                    f"rule: {html.escape(str(_fb.get('trigger_rule','')))}.</p>")
    elif _fb:
        _swap_html=(f"<p>Reviewer auto-swap armed: {html.escape(str(_fb.get('model_id','')))} "
                    f"will switch out on repeat 429 ({html.escape(str(_fb.get('trigger_rule','')))}).</p>")
    _sw=st.get('ai_model_switch') or {}
    _switch=(f"<p>AI models switched {html.escape(str(_sw.get('at',''))[:10])}: "
             f"{html.escape(str(_sw.get('from','')))} -&gt; "
             f"{html.escape(str(_sw.get('to','')))} (less congested free models; "
             f"ledgers carried over).</p>") if _sw else ""
    _sh=st.get('nano_shadow') or {}
    _shadow_html=""
    if _sh:
        _shadow_html=(f"<p>Capped shadow: Nano Omni capped shadow mirrors Nano Omni's paper picks with each position capped at "
                      f"{html.escape(str(_sh.get('cap_pct',25)))}% of shadow equity (started {html.escape(str(_sh.get('started_at',''))[:10])} "
                      f"at ${html.escape(str(_sh.get('start_equity','')))}); uncapped Nano Omni unchanged. Paper only."
                      + (f" <strong>SHADOW PAUSED — divergence: {html.escape(str(_sh.get('divergence')))}</strong>" if _sh.get('paused') else "")
                      + "</p>")
    out=f"<h2>Live paper trades (real prices, virtual $)</h2><p>{html.escape(_persist)}</p>{_warn}{_switch}{_swap_html}{_shadow_html}<p>AI autonomous Nano Omni/Particle-1/{html.escape(_rev_short)} (OpenRouter free): {_b.get('used',0)}/{_b.get('limit',48)} requests attempted today{(' ('+_keys+')') if _keys else ''} — failed attempts count too, so this can rise with no position taken; see Last AI decisions for the failure reason.</p><p>Cycle {st.get('cycles',0)} · last {html.escape(str(st.get('last_cycle_at','')))} · checks every 5 min · Grok rubric (enter &gt;=45, exit &lt;40; Astra retired Dec 31, ledger archived, Nano Omni fresh $100 in its slot) · Nano Omni/Particle-1/{html.escape(_rev_short)} AI decides buy/sell/hold + size, no rubric gates · Copycat smart-money accumulation rules (no AI, GeckoTerminal pool trades, $5 entries) · all five: take-profit +50%, stop-loss -30%. Page auto-refreshes.</p>" + last_ai_decisions_html(st) + copycat_html(st)
    for name,l in (st.get("ledgers") or {}).items():
        pos=l.get("positions") or {}
        rows="".join(f"<tr><td>{html.escape(str(v.get('symbol',k)))}</td><td>{v.get('qty','')}</td><td>{v.get('entry_price','')}</td></tr>" for k,v in pos.items()) or "<tr><td colspan=3>no open positions</td></tr>"
        realized=round(sum(tr.get('pnl_usd',0) for tr in l.get('trades',[]) if 'pnl_usd' in tr),2)
        out+=f"<section><h3>{html.escape(name)}</h3><p>Cash ${l.get('cash','')} · open {len(pos)} · realized P&amp;L ${realized}</p><table><tr><th>Token</th><th>Qty</th><th>Entry</th></tr>{rows}</table></section>"
    return out

def live_html() -> str:
    r = live_report()
    out = ("<p class=warn2><strong>LIVE READ-ONLY.</strong> Public data only. This app cannot sign, send, "
           "swap, or trade — there is no private-key field anywhere. Never enter a seed phrase/private key.</p>")
    w = r["wallet"] or {}
    if "sol_balance" in w:
        holds = "".join(f"<tr><td>{html.escape(h['mint'])}</td><td>{h['amount']}</td></tr>"
                        for h in w["token_holdings"]) or "<tr><td colspan=2>none</td></tr>"
        out += (f"<h2>Wallet (public address)</h2><p>{html.escape(w['public_address'])}<br>"
                f"SOL: {w['sol_balance']} · source {html.escape(w['source'])} · {html.escape(w['fetched_at'])}</p>"
                f"<table><tr><th>Mint</th><th>Amount</th></tr>{holds}</table>")
    else:
        out += f"<p>{html.escape(w.get('status',''))} Copy config.example.json to config.json and paste a PUBLIC address.</p>"
    for m in r["markets"]:
        s, a = m["snapshot"], m["assessments"]
        out += (f"<h3>{html.escape(s['token'])}</h3><p>${s['price_usd']} · liquidity ${s['liquidity_usd']:,.0f} · "
                f"vol1h ${s['volume_1h_usd']:,.0f}<br><small>{html.escape(s['source'])}</small><br>"
                f"{' · '.join(html.escape(x['model']) + ' ' + str(x['score']) for x in a)} · "
                f"{'agree' if m['models_agree'] else 'DISAGREE'} (research score only, no action taken)</p>")
    if r["errors"]:
        out += "<p>Errors: " + html.escape("; ".join(r["errors"])) + "</p>"
    return out

def page(tab: str) -> bytes:
    body = live_html() if tab == "live" else paper_html()
    return f"""<!doctype html><html><head><meta charset=utf-8><meta http-equiv="refresh" content="60"><title>Memecoin Research Desk</title>
<style>body{{font-family:system-ui;margin:2rem;background:#111;color:#eee}}table{{border-collapse:collapse}}
td,th{{border:1px solid #444;padding:4px 8px;overflow-wrap:anywhere}}.warn{{background:#7a1f1f;padding:1rem;border-radius:8px}}
.warn2{{background:#1f4d7a;padding:1rem;border-radius:8px}}nav a{{color:#8cf;margin-right:1rem;font-size:1.1rem}}
nav a.on{{font-weight:bold;text-decoration:none;color:#fff}}</style></head>
<body><h1>Memecoin Dual-Model Research Desk</h1>
<nav><a href="/" class="{'on' if tab!='live' else ''}">📄 Paper (simulation)</a>
<a href="/?tab=live" class="{'on' if tab=='live' else ''}">👁 Live Read-Only (public wallet)</a></nav>
<p>Scores are a descriptive rubric, not a probability of profit. Educational, not financial advice.</p>
{body}</body></html>""".encode()

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/report.json"):
            body, ct = json.dumps(run_replay(), indent=2).encode(), "application/json"
        elif self.path.startswith("/live.json"):
            body, ct = json.dumps(live_report(), indent=2).encode(), "application/json"
        else:
            body, ct = page("live" if "tab=live" in self.path else "paper"), "text/html"
        self.send_response(200); self.send_header("Content-Type", ct); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass

def _paper_loop():
    import paper_live
    while True:
        try: paper_live.main()
        except Exception as e: print("paper cycle error", type(e).__name__, e)
        time.sleep(int(os.environ.get("PAPER_CYCLE_SECS", "300")))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    if os.environ.get("PAPER_LIVE", "1") == "1":
        threading.Thread(target=_paper_loop, daemon=True).start()
    print(f"Desk on 0.0.0.0:{port} paper cycle every {os.environ.get('PAPER_CYCLE_SECS','300')}s")
    HTTPServer(("0.0.0.0", port), H).serve_forever()
