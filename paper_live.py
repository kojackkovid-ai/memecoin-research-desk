#!/usr/bin/env python3
"""LIVE PAPER trading: real DexScreener prices, virtual money only.

Polls watch tokens + DexScreener trending (boosted) Solana tokens, enriches
snapshots with read-only on-chain mint/freeze authority + top-10 concentration
(public RPC allowlist in live.py), scores rubric every cycle with 4 models (Astra/Grok mocks kept + GLM 5.3 / Nemotron AI)
(OpenRouter FREE AI review only on rubric entry candidates >=50, daily budget
guard 40 req, key from env OPENROUTER_API_KEY only, labeled mock fallback), and takes
PAPER entries/exits per existing desk rules:
  score >= 50 -> paper-enter (20% of cash, 0.25% fee + slippage)
  score <  40 -> paper-exit/watch
  price >= entry +50% -> take-profit paper-sell (config: take_profit_pct)
  price <= entry -30% -> stop-loss paper-sell (config: stop_loss_pct)
TP/SL checked before score rules; realized P&L recorded on every close.
Separate persistent $100 virtual ledger per model. No wallet, no keys, no
signing, no real orders — ever. State: output/paper_live_state.json
Append-only log: output/paper_live_log.jsonl
"""
from __future__ import annotations
import fcntl, json, os, tempfile
from datetime import datetime, timezone
from pathlib import Path
from desk import (Snapshot, PaperLedger, DailyBudget, make_adapters,
                  TAKE_PROFIT_PCT, STOP_LOSS_PCT, AI_DAILY_BUDGET, AI_COOLDOWN_HOURS)
import live as live_mod
from live import fetch_market_snapshot, load_config, rpc_read, _get_json, validate_public_address

ROOT = Path(__file__).parent
STATE = ROOT / "output" / "paper_live_state.json"
LOG = ROOT / "output" / "paper_live_log.jsonl"
BOOSTED = ["https://api.dexscreener.com/token-boosts/top/v1",
           "https://api.dexscreener.com/token-boosts/latest/v1"]
MIN_LIQUIDITY = 50_000
MAX_WATCH = 12
MAX_TRENDING_CHECK = 20

def enrich(snap: Snapshot, mint: str, rpc_url: str, opener=None) -> Snapshot:
    """Fill authority/top10 from public RPC reads; leave conservative on failure."""
    notes = []
    try:
        info = rpc_read(rpc_url, "getAccountInfo", [mint, {"encoding": "jsonParsed"}], opener=opener)
        parsed = ((info.get("value") or {}).get("data") or {}).get("parsed") or {}
        mi = parsed.get("info") or {}
        if "mintAuthority" in mi:
            snap.mint_authority_revoked = mi["mintAuthority"] is None
            snap.freeze_authority_revoked = mi.get("freezeAuthority") is None
            notes.append("authority=onchain")
    except Exception as e:
        notes.append(f"authority=UNKNOWN({type(e).__name__})")
    try:
        largest = rpc_read(rpc_url, "getTokenLargestAccounts", [mint], opener=opener)
        supply = rpc_read(rpc_url, "getTokenSupply", [mint], opener=opener)
        total = float((supply.get("value") or {}).get("uiAmount") or 0)
        top = sum(float(a.get("uiAmount") or 0) for a in (largest.get("value") or [])[:10])
        if total > 0:
            snap.top10_holder_pct = min(100.0, 100.0 * top / total)
            notes.append("top10=onchain(incl. pool accounts, conservative)")
    except Exception as e:
        notes.append(f"top10=UNKNOWN({type(e).__name__})")
    snap.source += " " + " ".join(notes) + " holders=UNKNOWN(0)"
    return snap

def trending_mints(opener=None) -> list[str]:
    mints = []
    for url in BOOSTED:
        try:
            data = _get_json(url, opener=opener)
            for row in data if isinstance(data, list) else []:
                if row.get("chainId") == "solana" and row.get("tokenAddress"):
                    try: mints.append(validate_public_address(row["tokenAddress"]))
                    except Exception: pass
        except Exception:
            pass
    return list(dict.fromkeys(mints))

def ledger_to_dict(led: PaperLedger) -> dict:
    return {"model": led.model, "cash": led.cash, "start": led.start,
            "positions": led.positions, "trades": led.trades,
            "peak": led.peak, "max_drawdown": led.max_drawdown,
            "take_profit_pct": led.take_profit_pct, "stop_loss_pct": led.stop_loss_pct}

def ledger_from_dict(d: dict) -> PaperLedger:
    led = PaperLedger(d["model"], d.get("start", 100.0),
                      take_profit_pct=d.get("take_profit_pct", TAKE_PROFIT_PCT),
                      stop_loss_pct=d.get("stop_loss_pct", STOP_LOSS_PCT))
    led.cash, led.positions, led.trades = d["cash"], d.get("positions", {}), d.get("trades", [])
    led.peak, led.max_drawdown = d.get("peak", led.start), d.get("max_drawdown", 0.0)
    return led

def load_state(path: Path = STATE) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    adapters = make_adapters()
    return {"simulated": True, "warning": "PAPER ONLY — virtual funds, real prices, no real orders.",
            "created_at": datetime.now(timezone.utc).isoformat(), "cycles": 0,
            "watch_tokens": [], "last_prices": {}, "symbols": {},
            "ledgers": {a.name: ledger_to_dict(PaperLedger(a.name)) for a in adapters}}

def save_state(state: dict, path: Path = STATE):
    path.parent.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f: json.dump(state, f, indent=2)
    os.replace(tmp, path)

def run_cycle(cfg=None, opener=None, state_path: Path = STATE, log_path: Path = LOG,
              fetch=fetch_market_snapshot, enrich_fn=enrich, trending=trending_mints,
              ai_opener=None) -> dict:
    cfg = cfg or load_config()
    state = load_state(state_path)
    watch = list(dict.fromkeys(list(cfg.get("watch_tokens", [])) + state.get("watch_tokens", [])))
    errors, added = [], []
    # trending refresh: add liquid newcomers up to MAX_WATCH
    candidates = [m for m in trending(opener=opener) if m not in watch][:MAX_TRENDING_CHECK]
    snaps: dict[str, Snapshot] = {}
    for mint in candidates:
        if len(watch) >= MAX_WATCH: break
        try:
            s = fetch(mint, opener=opener)
            if s.liquidity_usd >= MIN_LIQUIDITY:
                watch.append(mint); added.append(mint); snaps[mint] = s
        except Exception as e:
            errors.append(f"trending {mint[:8]}: {type(e).__name__}")
    adapters = make_adapters(cfg)
    # Astra/Grok ledgers preserved as-is; GLM/Nemotron ledgers are added
    # fresh ($100) by the setdefault below on first cycle after this change.
    budget = DailyBudget(int(cfg.get("ai_daily_budget", AI_DAILY_BUDGET)),
                         state.get("ai_budget"))
    ai_cache = state.setdefault("ai_cache", {})
    ai_enabled = cfg.get("ai_review", True)
    tp = float(cfg.get("take_profit_pct", TAKE_PROFIT_PCT))
    sl = float(cfg.get("stop_loss_pct", STOP_LOSS_PCT))
    ledgers = {n: ledger_from_dict(d) for n, d in state["ledgers"].items()}
    for a in adapters: ledgers.setdefault(a.name, PaperLedger(a.name))
    for led in ledgers.values():  # config wins, so thresholds stay tunable live
        led.take_profit_pct, led.stop_loss_pct = tp, sl
    now = datetime.now(timezone.utc).isoformat()
    rows, actions = [], []
    for mint in watch:
        try:
            snap = snaps.get(mint) or fetch(mint, opener=opener)
            symbol = snap.token
            snap = enrich_fn(snap, mint, cfg.get("rpc_url", live_mod.DEFAULT_RPC), opener=opener)
            snap.token = mint  # ledger key = mint, stable across symbol changes
            errs = snap.validate(datetime.now(timezone.utc))
            if errs:
                rows.append({"mint": mint, "symbol": symbol, "rejected": errs}); continue
            state["last_prices"][mint] = snap.price_usd
            state["symbols"][mint] = symbol
            # Rubric every cycle; AI review only inside assess() for entry
            # candidates (rubric >=50, not already held), budget-guarded.
            assessments = [a.assess(snap, ai_review=bool(ai_enabled), budget=budget,
                                    opener=ai_opener, cache=ai_cache,
                                    cooldown_hours=float(cfg.get("ai_cooldown_hours", AI_COOLDOWN_HOURS)),
                                    holding=mint in ledgers[a.name].positions)
                           for a in adapters]
            for a, assessment in zip(adapters, assessments):
                led = ledgers[a.name]; before = len(led.trades)
                # TP/SL first: a close here must not be re-bought this cycle
                if not led.check_take_profit_stop_loss(snap, now):
                    if assessment["decision"] == "paper-enter": led.enter(snap, now)
                    elif assessment["decision"] == "paper-exit/watch": led.exit(snap, now, "score dropped")
                if len(led.trades) > before:
                    actions.append({**led.trades[-1], "symbol": symbol})
                eq = led.equity(state["last_prices"]); led.peak = max(led.peak, eq)
                if led.peak: led.max_drawdown = max(led.max_drawdown, (led.peak - eq) / led.peak)
            rows.append({"mint": mint, "symbol": symbol, "price_usd": snap.price_usd,
                         "liquidity_usd": snap.liquidity_usd, "volume_1h_usd": snap.volume_1h_usd,
                         "top10_holder_pct": round(snap.top10_holder_pct, 2),
                         "mint_authority_revoked": snap.mint_authority_revoked,
                         "freeze_authority_revoked": snap.freeze_authority_revoked,
                         "source": snap.source, "assessments": assessments,
                         "models_agree": len({a["decision"] for a in assessments}) == 1})
        except Exception as e:
            errors.append(f"{mint[:8]}: {type(e).__name__}: {e}")
    state["ai_budget"] = budget.to_dict()
    state.update({"watch_tokens": watch, "cycles": state.get("cycles", 0) + 1,
                  "last_cycle_at": now,
                  "ledgers": {n: ledger_to_dict(l) for n, l in ledgers.items()}})
    save_state(state, state_path)
    summary = {n: l.summary(state["last_prices"]) for n, l in ledgers.items()}
    entry = {"ts": now, "simulated": True, "cycle": state["cycles"], "added_trending": added,
             "rows": rows, "actions": actions, "errors": errors, "ledgers": summary,
             "ai_budget": budget.to_dict()}
    log_path.parent.mkdir(exist_ok=True)
    with open(log_path, "a") as f: f.write(json.dumps(entry) + "\n")
    return entry

def main():
    lock_path = ROOT / "output" / ".paper_live.lock"
    lock_path.parent.mkdir(exist_ok=True)
    with open(lock_path, "w") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("paper cycle already running, skipping"); return
        e = run_cycle()
    print(f"=== PAPER ONLY cycle {e['cycle']} {e['ts']} ===")
    for r in e["rows"]:
        if "assessments" in r:
            scores = " · ".join(f"{a['model']} {a['score']} ({a['decision']}, {a['mode']})"
                                 for a in r["assessments"])
            print(f"{r['symbol']}: ${r['price_usd']:.8g} liq ${r['liquidity_usd']:,.0f} {scores}")
    for act in e["actions"]: print("ACTION:", json.dumps(act))
    if not e["actions"]: print("No paper entries/exits this cycle.")
    for n, s in e["ledgers"].items():
        print(f"{n}: equity ${s['equity_usd']} cash ${s['cash_usd']} open {s['open_positions']} "
              f"closed {s['closed_trades']} W{s['wins']}/L{s['losses']} "
              f"realized P&L ${s['realized_pnl_usd']} maxDD {s['max_drawdown_pct']}%")
    print(f"AI budget: {e['ai_budget']['used']}/{e['ai_budget']['limit']} OpenRouter free requests today")
    if e["errors"]: print("Errors:", e["errors"])

if __name__ == "__main__":
    main()
