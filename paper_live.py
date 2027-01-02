#!/usr/bin/env python3
"""LIVE PAPER trading: real DexScreener prices, virtual money only.

Polls watch tokens + DexScreener trending (boosted) Solana tokens, enriches
snapshots with read-only on-chain mint/freeze authority + top-10 concentration
(public RPC allowlist in live.py), then trades FIVE separate $100 paper ledgers:
  Grok reviewer: rubric mock, unchanged (score >=45 enter, <40 exit).
    Astra analyst retired Dec 31, 2026 (John), ledger archived.
  Nano Omni analyst (Astra slot) + Particle-1 analyst + reviewer: AI-AUTONOMOUS
    Full snapshots + own portfolio in one batched OpenRouter-free call per
    model per decision round; the model decides buy/sell/hold + size with
    reasoning. NO rubric entry/exit gates for these two. Rounds paced by
    ai_autonomous_interval_minutes (default 30) under the per-key daily
    budget guard (48 req/day/key, 96 with both keys); between rounds they
    hold. No key / AI disabled -> clearly-labeled MOCK fallback on the
    rubric. Keys: env OPENROUTER_API_KEY, then OPENROUTER_API_KEY_2 once
    key1's budget is spent or it returns 429.
  Copycat (smart-money accumulation): pure RULES, no AI (John, Dec 30
    2026). GeckoTerminal free pool trades; several distinct wallets buying
    size in 20m with small sells -> $5 paper entry at current price,
    premium vs their average recorded, chase >30% skipped. See copycat.py
    for the honest data-source limits (no free proven-wallet PnL feed).
  ALL FIVE, hard safety: take-profit paper-sell at +50% vs entry and
  stop-loss at -30% (config take_profit_pct/stop_loss_pct), checked every
  cycle BEFORE any model decision, and a TP/SL close is never re-bought in
  the same cycle. 0.25% fee + slippage on every fill; realized P&L on close.
No wallet, no keys, no signing, no real orders — ever.
State: output/paper_live_state.json (incl. last_ai_decisions: each AI
model's latest real buy/sell/hold round + reasoning + timestamp, shown on
the dashboard; budget/between-round holds never overwrite it) ·
Append-only log: output/paper_live_log.jsonl
"""
from __future__ import annotations
import fcntl, json, os, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from desk import (Snapshot, PaperLedger, DailyBudget, make_adapters,
                  ANALYST_MODEL, REVIEWER_MODEL, SLOT_MODEL, SLOT_NAME,
                  LEGACY_AI_LEDGER_NAMES,
                  REVIEWER_FALLBACK_CHAIN, is_free_model_id,
                  openrouter_keys, openrouter_key_warnings,
                  TAKE_PROFIT_PCT, STOP_LOSS_PCT,
                  AI_DAILY_BUDGET, AI_AUTONOMOUS_INTERVAL_MINUTES)
import state_store
import copycat as copycat_mod
import live as live_mod
from live import fetch_market_snapshot, load_config, rpc_read, _get_json, validate_public_address

ROOT = Path(__file__).parent
STATE = ROOT / "output" / "paper_live_state.json"
LOG = ROOT / "output" / "paper_live_log.jsonl"
BOOSTED = ["https://api.dexscreener.com/token-boosts/top/v1",
           "https://api.dexscreener.com/token-boosts/latest/v1"]
MIN_LIQUIDITY = 25_000
MAX_WATCH = 20
MAX_TRENDING_CHECK = 20
# Capped shadow of Nano Omni (John, Jan 2 2027): mirrors Nano Omni's paper
# picks at capped size beside the unchanged uncapped ledger, so sizing vs
# picking can be compared. Paper only; no AI calls of its own.
SHADOW_NAME = "Nano Omni capped shadow (25% cap)"
SHADOW_CAP_PCT_DEFAULT = 25.0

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

def _fresh_state() -> dict:
    adapters = make_adapters()
    return {"simulated": True, "warning": "PAPER ONLY — virtual funds, real prices, no real orders.",
            "created_at": datetime.now(timezone.utc).isoformat(), "cycles": 0,
            "watch_tokens": [], "last_prices": {}, "symbols": {},
            "ledgers": {a.name: ledger_to_dict(PaperLedger(a.name)) for a in adapters}}

def load_state(path: Path = STATE, remote_opener=None) -> dict:
    """Local file merged with the durable gist copy (newer cycles wins).

    Remote is only consulted for the real STATE path, never test tmp paths.
    A gist failure never blocks trading: fall back to local and record why."""
    local = json.loads(path.read_text()) if path.exists() else None
    if path == STATE and state_store.configured():
        try:
            remote = state_store.load_remote(opener=remote_opener)
            merged = state_store.pick_newer(local, remote)
            if merged is not None:
                merged["persistence"] = {
                    "backend": "github-gist", "configured": True,
                    "loaded_from": "gist" if merged is remote else "local",
                    "error": None}
                return merged
        except Exception as e:  # gist down: local/fresh, labeled
            state = local or _fresh_state()
            state["persistence"] = {"backend": "github-gist",
                                    "configured": True, "loaded_from": "local",
                                    "error": f"load {type(e).__name__}"}
            return state
    state = local or _fresh_state()
    if path == STATE:
        state["persistence"] = {"backend": "local-file-only",
                                "configured": False, "loaded_from": "local",
                                "error": None}
    return state

def save_state(state: dict, path: Path = STATE, remote_opener=None):
    path.parent.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f: json.dump(state, f, indent=2)
    os.replace(tmp, path)
    if path == STATE and state_store.configured():
        try:
            state_store.save_remote(state, opener=remote_opener)
            state["persistence"] = {"backend": "github-gist",
                                    "configured": True,
                                    "loaded_from": (state.get("persistence") or {}).get("loaded_from"),
                                    "error": None,
                                    "saved_at": datetime.now(timezone.utc).isoformat()}
        except Exception as e:  # local copy already safe; label, don't crash
            state["persistence"] = {"backend": "github-gist",
                                    "configured": True,
                                    "loaded_from": (state.get("persistence") or {}).get("loaded_from"),
                                    "error": f"save {type(e).__name__}"}
        # persist the status itself locally for the dashboard
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w") as f: json.dump(state, f, indent=2)
        os.replace(tmp, path)

def _portfolio(led: PaperLedger, state: dict) -> dict:
    """What an AI-autonomous model sees of its own ledger."""
    prices = state["last_prices"]
    positions = []
    for mint, pos in led.positions.items():
        cur = prices.get(mint, pos["entry_price"])
        positions.append({
            "mint": mint, "symbol": state["symbols"].get(mint, mint[:8]),
            "qty": pos["qty"], "entry_price_usd": pos["entry_price"],
            "current_price_usd": cur, "cost_usd": round(pos["cost"], 2),
            "current_value_usd": round(pos["qty"] * cur, 2),
            "unrealized_pct": round((cur / pos["entry_price"] - 1) * 100, 2)
                              if pos["entry_price"] else None})
    closed = [t for t in led.trades if "pnl_usd" in t]
    return {"model": led.model, "cash_usd": round(led.cash, 2),
            "equity_usd": round(led.equity(prices), 2), "start_usd": led.start,
            "realized_pnl_usd": round(sum(t["pnl_usd"] for t in closed), 2),
            "open_positions": positions,
            "recent_trades": led.trades[-10:],
            "take_profit_pct": led.take_profit_pct,
            "stop_loss_pct": led.stop_loss_pct,
            "note": "PAPER ONLY. TP/SL force-close regardless of your decision."}

def _decision_rows(rows) -> tuple[list[dict], str]:
    """Normalize (mint, symbol, assessment) rows for state/dashboard."""
    out, counts = [], {"buy": 0, "sell": 0, "hold": 0}
    for mint, symbol, d in rows:
        action = d.get("action") if d.get("action") in counts else "hold"
        counts[action] += 1
        reasons = d.get("reasons") or []
        out.append({
            "mint": mint, "symbol": symbol or mint[:8], "action": action,
            "reasoning": str(reasons[0])[:500] if reasons else "AI gave no reasoning",
            "confidence": d.get("confidence"),
            "size_pct_of_cash": d.get("size_pct_of_cash"),
            "sell_pct_of_position": d.get("sell_pct_of_position"),
            "risks": [str(x)[:200] for x in (d.get("missing_or_risk") or [])[:8]],
            "execution": d.get("execution"),
        })
    summary = " · ".join(f"{a} {counts[a]}" for a in ("buy", "sell", "hold"))
    return out, summary

def _last_ai_decision(adapter, decisions: dict, items, now: str) -> dict | None:
    """Latest REAL AI round only; mock/budget/between-round holds excluded."""
    if not decisions or not all(
            str(d.get("mode", "")).startswith("AI autonomous (")
            and " via OpenRouter free" in str(d.get("mode", ""))
            for d in decisions.values()):
        return None
    rows, summary = _decision_rows(
        (mint, symbol, decisions[mint]) for mint, symbol, _snap in items
        if mint in decisions)
    if not rows:
        return None
    return {"model": adapter.name, "model_id": adapter.model_id,
            "timestamp": now, "summary": summary, "decisions": rows}

def _last_ai_decision_from_state(name: str, record, symbols: dict) -> dict | None:
    """Backfill normalized last decision from pre-existing ai_autonomous state."""
    if not isinstance(record, dict):
        return None
    decisions = record.get("decisions") or {}
    if not decisions or not all(
            isinstance(d, dict)
            and str(d.get("mode", "")).startswith("AI autonomous (")
            and " via OpenRouter free" in str(d.get("mode", ""))
            for d in decisions.values()):
        return None
    rows, summary = _decision_rows(
        (mint, symbols.get(mint, mint[:8]), d) for mint, d in decisions.items())
    first = next(iter(decisions.values()))
    return {"model": name, "model_id": first.get("model_id"),
            "timestamp": record.get("last_round_at"), "summary": summary,
            "decisions": rows}

def migrate_ai_model_switch(state: dict) -> dict:
    """One-time rename of the AI ledgers after the Dec 30, 2026 model
    switches (GLM/Nemotron -> Particle-1/Gemma, then Gemma ->
    INTELLECT-4 Dec 30 after a day of 429 cooldown, flat $100/0). Carries cash/positions/trades over under the new name,
    drops the old models' round/failure records so nothing is mislabeled
    and the next AI round is due immediately (no last_round_at carried),
    and leaves Astra/Grok untouched. Idempotent."""
    ledgers = state.setdefault("ledgers", {})
    switched = False
    for old, new in LEGACY_AI_LEDGER_NAMES.items():
        if old in ledgers:
            rec = ledgers.pop(old)
            if new not in ledgers:  # never duplicate/clobber a new ledger
                rec["model"] = new
                ledgers[new] = rec
            switched = True
        for key in ("ai_autonomous", "last_ai_decisions", "ai_last_failures"):
            (state.get(key) or {}).pop(old, None)
    if switched:
        state["ai_model_switch"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "from": "prior AI model(s) (429-saturated free tiers)",
            "to": f"{ANALYST_MODEL} / {REVIEWER_MODEL}",
            "note": "AI ledger(s) carried over; next AI round due immediately"}
    return state

def migrate_astra_to_slot(state: dict) -> dict:
    """Dec 31, 2026 (John): retire Astra rubric mock, replace its slot
    with Nano Omni AI-autonomous. Astra's full ledger record is ARCHIVED
    under state['retired_ledgers'] (never wiped, history preserved);
    LFM starts a FRESH $100 so it is judged on its own decisions, not
    Astra's inherited positions/realized loss. Other ledgers untouched.
    Idempotent."""
    ledgers = state.setdefault("ledgers", {})
    _lfm = ledgers.get("LFM 3 analyst")
    if _lfm is not None and SLOT_NAME != "LFM 3 analyst":
        # LFM 3 never completed a round/traded; archive + remove the
        # orphan so only the five live ledgers show.
        state.setdefault("retired_ledgers", {})["LFM 3 analyst"] = _lfm
        ledgers.pop("LFM 3 analyst")
        for _k in ("ai_autonomous", "ai_failures"):
            (state.get(_k) or {}).pop("LFM 3 analyst", None)
    if "Astra analyst" in ledgers and SLOT_NAME not in ledgers:
        retired = state.setdefault("retired_ledgers", {})
        retired["Astra analyst"] = ledgers.pop("Astra analyst")
        ledgers[SLOT_NAME] = ledger_to_dict(PaperLedger(SLOT_NAME))
        state["astra_retired"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "from": "Astra analyst (rubric mock)",
            "to": f"{SLOT_NAME} ({SLOT_MODEL}, AI-autonomous)",
            "note": "Astra ledger archived in retired_ledgers; "
                    "Nano Omni starts fresh $100 for a fair test"}
    return state

# --- Reviewer auto-swap on repeat 429 (John, Dec 30 2026 ~4:05 PM ET) ---
# Trigger rule (prompt, anti-thrash): swap the reviewer model out when a
# decision round 429s on >=2 DISTINCT keys with no success (proves it is
# the model/provider, not one key -- John just added keys 3/4, so a fresh
# 429 across keys is exactly his "gets 429 again" case), OR after 2
# consecutive all-429 rounds (covers single-key-available rounds). A 429
# on one key followed by success on the next never swaps. Swap happens
# in the same cycle with an immediate retry on the next chain model when
# budget remains; otherwise at the start of the next cycle. Ledger
# cash/positions/trades carry over under the new name; Particle-1 and
# the other ledgers are untouched. Chain is free-models-only (desk.py).
REVIEWER_SWAP_RULE = ("swap on 429 across >=2 distinct keys in one round, "
                      "or 2 consecutive all-429 rounds; immediate retry "
                      "on next free model")

def ensure_reviewer_fallback(state: dict) -> tuple[str, str]:
    """Current (name, model_id) for the reviewer ledger, persisted in
    state so swaps survive restarts via the Gist. Infers the chain
    position from an existing ledger name on first run."""
    fb = state.get("reviewer_fallback")
    if not isinstance(fb, dict) or not is_free_model_id(fb.get("model_id")):
        ledgers = state.get("ledgers") or {}
        idx = next((i for i, (n, _m) in enumerate(REVIEWER_FALLBACK_CHAIN)
                    if n in ledgers), 0)
        name, model = REVIEWER_FALLBACK_CHAIN[idx]
        fb = {"chain_index": idx, "name": name, "model_id": model,
              "consecutive_429_rounds": 0, "swaps": [],
              "trigger_rule": REVIEWER_SWAP_RULE,
              "armed": "2026-12-30 (John: if INTELLECT gets 429 again, "
                       "switch it out)"}
        state["reviewer_fallback"] = fb
    # Crash-safety: if a swap was recorded but the ledger record still
    # sits under the previous chain name, carry it over now.
    ledgers = state.setdefault("ledgers", {})
    if fb["name"] not in ledgers:
        for name, _m in REVIEWER_FALLBACK_CHAIN:
            if name in ledgers:
                rec = ledgers.pop(name); rec["model"] = fb["name"]
                ledgers[fb["name"]] = rec
                break
    return fb["name"], fb["model_id"]

def reviewer_should_swap(state: dict, slots_429) -> bool:
    fb = state.get("reviewer_fallback") or {}
    return (len(set(slots_429 or [])) >= 2
            or int(fb.get("consecutive_429_rounds") or 0) >= 2)

def perform_reviewer_swap(state: dict, now: str, slots_429,
                          reason: str) -> tuple[str, str] | None:
    """Advance the reviewer to the next free model in the chain.
    Renames the persisted ledger record (carry-over), drops the old
    model's round/failure records, records the swap. None if the
    chain is exhausted (router is last; then it just keeps retrying)."""
    fb = state["reviewer_fallback"]
    idx = int(fb.get("chain_index") or 0)
    if idx + 1 >= len(REVIEWER_FALLBACK_CHAIN):
        return None
    old_name, old_model = fb["name"], fb["model_id"]
    new_name, new_model = REVIEWER_FALLBACK_CHAIN[idx + 1]
    assert is_free_model_id(new_model)
    ledgers = state.setdefault("ledgers", {})
    if old_name in ledgers and new_name not in ledgers:
        rec = ledgers.pop(old_name); rec["model"] = new_name
        ledgers[new_name] = rec
    for key in ("ai_autonomous", "last_ai_decisions", "ai_last_failures"):
        (state.get(key) or {}).pop(old_name, None)
    fb.update({"chain_index": idx + 1, "name": new_name,
               "model_id": new_model, "consecutive_429_rounds": 0})
    _cd = (state.get("ai_budget") or {}).get("cooldown_until") or {}
    for _slot in set(slots_429 or []):
        _cd.pop(_slot, None)  # model-specific bench; new model may retry
    fb.setdefault("swaps", []).append(
        {"at": now, "from_name": old_name, "from_model": old_model,
         "to_name": new_name, "to_model": new_model,
         "slots_429": sorted(set(slots_429 or [])), "reason": reason})
    return old_name, new_name


def ensure_nano_shadow(state: dict, ledgers: dict, cfg: dict, now: str) -> dict | None:
    """Create the capped shadow ledger once, starting at Nano Omni's paper
    equity at activation. Existing shadow/meta are never reset. Returns the
    shadow meta dict, or None when disabled / Nano Omni is absent."""
    if not cfg.get("nano_shadow_enabled", True):
        return None
    nano = ledgers.get(SLOT_NAME)
    if nano is None:
        return None
    meta = state.get("nano_shadow")
    if SHADOW_NAME not in ledgers:
        start_eq = round(nano.equity(state.get("last_prices") or {}), 2)
        ledgers[SHADOW_NAME] = PaperLedger(
            SHADOW_NAME, start=start_eq,
            take_profit_pct=nano.take_profit_pct,
            stop_loss_pct=nano.stop_loss_pct)
        meta = {"cap_pct": float(cfg.get("nano_shadow_cap_pct",
                                         SHADOW_CAP_PCT_DEFAULT)),
                "started_at": now, "start_equity": start_eq,
                "mirrored_through_trade": len(nano.trades),
                "paused": False, "divergence": None, "events": []}
        state["nano_shadow"] = meta
    elif not isinstance(meta, dict):
        # Ledger exists but meta lost: resume mirroring from current Nano
        # trade count rather than replaying history (no double-count).
        meta = {"cap_pct": float(cfg.get("nano_shadow_cap_pct",
                                         SHADOW_CAP_PCT_DEFAULT)),
                "started_at": now,
                "start_equity": ledgers[SHADOW_NAME].start,
                "mirrored_through_trade": len(nano.trades),
                "paused": False, "divergence": None,
                "events": [{"ts": now, "event": "meta rebuilt; mirroring "
                            "resumed from current Nano trade count"}]}
        state["nano_shadow"] = meta
    return meta

def _shadow_snapshot(mint: str, price: float, valid: dict, now: str) -> Snapshot:
    if mint in valid:
        return valid[mint][1]
    return Snapshot(token=mint, timestamp=now, price_usd=price,
                    liquidity_usd=100_000.0, volume_1h_usd=0.0, holders=0,
                    top10_holder_pct=0.0, mint_authority_revoked=True,
                    freeze_authority_revoked=True, source="shadow-mirror")

def mirror_nano_trades(state: dict, ledgers: dict, valid: dict, now: str,
                       actions: list) -> None:
    """Mirror new uncapped Nano Omni paper trades into the capped shadow.

    Buys: same pick, notional = Nano's notional capped so total position
    cost stays within cap_pct of shadow equity (and within shadow cash).
    Sells: same fraction of the shadow position. Unexpected divergence
    (sell with no shadow position not explained by the shadow's own TP/SL,
    missing price) pauses the shadow and records why instead of silently
    diverging. Cash/cap-limited skips are recorded as events, not pauses:
    a capped ledger legitimately cannot fund every uncapped pick."""
    meta = state.get("nano_shadow")
    nano, shadow = ledgers.get(SLOT_NAME), ledgers.get(SHADOW_NAME)
    if not isinstance(meta, dict) or nano is None or shadow is None:
        return
    if meta.get("paused"):
        return
    start_idx = int(meta.get("mirrored_through_trade") or 0)
    if start_idx > len(nano.trades):  # history rewritten: do not guess
        meta["paused"] = True
        meta["divergence"] = (f"{now}: Nano trade count {len(nano.trades)} "
                              f"< mirrored index {start_idx}; shadow paused")
        return
    cap_pct = float(meta.get("cap_pct") or SHADOW_CAP_PCT_DEFAULT)
    for trade in nano.trades[start_idx:]:
        mint = trade.get("token")
        price = float(trade.get("price_usd") or 0)
        symbol = (state.get("symbols") or {}).get(mint, str(mint)[:8])
        if not mint or price <= 0:
            meta["paused"] = True
            meta["divergence"] = f"{now}: Nano trade missing token/price; shadow paused"
            break
        snap = _shadow_snapshot(mint, price, valid, now)
        before = len(shadow.trades)
        if str(trade.get("action", "")).startswith("PAPER BUY"):
            equity = shadow.equity(state.get("last_prices") or {})
            cap_room = equity * cap_pct / 100.0 - \
                (shadow.positions.get(mint) or {}).get("cost", 0.0)
            notional = min(float(trade.get("notional_usd") or 0),
                           cap_room, shadow.cash)
            if notional < 1:
                meta.setdefault("events", []).append(
                    {"ts": now, "event": f"skip buy {symbol}: cap/cash room "
                     f"${max(notional, 0):.2f} < $1 (capped sizing)"})
            elif not shadow.enter(snap, now, notional_usd=notional,
                                  allow_add=True,
                                  reason=f"capped shadow mirror of Nano Omni "
                                         f"buy (cap {cap_pct:g}% of equity)"):
                meta.setdefault("events", []).append(
                    {"ts": now, "event": f"skip buy {symbol}: shadow fill "
                     "guard rejected capped notional"})
        elif str(trade.get("action", "")).startswith("PAPER SELL"):
            fraction = float(trade.get("sell_pct_of_position") or 100.0) / 100.0
            if mint in shadow.positions:
                shadow.exit(snap, now, "capped shadow mirror of Nano Omni sell",
                            fraction=fraction)
            elif any(t.get("token") == mint and "pnl_usd" in t and
                     ("take-profit" in str(t.get("exit_reason", "")) or
                      "stop-loss" in str(t.get("exit_reason", "")))
                     for t in shadow.trades):
                meta.setdefault("events", []).append(
                    {"ts": now, "event": f"sell {symbol}: shadow already "
                     "exited via its own TP/SL; no mirror needed"})
            elif any(e.get("event", "").startswith(f"skip buy {symbol}")
                     for e in meta.get("events") or []):
                meta.setdefault("events", []).append(
                    {"ts": now, "event": f"sell {symbol}: shadow never "
                     "entered (cap/cash skip); nothing to mirror"})
            else:
                meta["paused"] = True
                meta["divergence"] = (f"{now}: Nano sold {symbol} but shadow "
                                      "holds no position; shadow paused")
                break
        if len(shadow.trades) > before:
            actions.append({**shadow.trades[-1], "symbol": symbol})
        meta["mirrored_through_trade"] = \
            int(meta.get("mirrored_through_trade") or 0) + 1
    meta["events"] = (meta.get("events") or [])[-50:]

def run_cycle(cfg=None, opener=None, state_path: Path = STATE, log_path: Path = LOG,
              fetch=fetch_market_snapshot, enrich_fn=enrich, trending=trending_mints,
              ai_opener=None, now_dt: datetime | None = None,
              copycat_fetch=None) -> dict:
    cfg = cfg or load_config()
    state = migrate_astra_to_slot(migrate_ai_model_switch(load_state(state_path)))
    if not state.get("reasoning_cap_fix_v2"):
        # One-time: models whose rounds truncated/failed pre-fix retry
        # on the next cycle instead of waiting out the 30-min cadence.
        state["reasoning_cap_fix_v2"] = now_dt.isoformat() if now_dt else True
        for _n in (SLOT_NAME, ensure_reviewer_fallback(state)[0]):
            (state.get("ai_autonomous") or {}).pop(_n, None)
    state.pop("ai_cache", None)  # pre-autonomous verdict cache, obsolete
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
    now_dt = now_dt or datetime.now(timezone.utc)
    reviewer = ensure_reviewer_fallback(state)
    _fb = state["reviewer_fallback"]
    _stored_fail = (state.get("ai_last_failures") or {}).get(reviewer[0]) or {}
    if reviewer_should_swap(state, _stored_fail.get("slots_429")):
        # Trigger met last cycle but no budget to retry then: swap now,
        # before adapters/ledgers are built, so the new model rounds
        # this cycle (no last_round_at under its name -> due).
        if perform_reviewer_swap(state, now_dt.isoformat(),
                                 _stored_fail.get("slots_429"),
                                 "deferred swap: repeat 429 trigger met"):
            reviewer = ensure_reviewer_fallback(state)
    adapters = make_adapters(cfg, reviewer=reviewer)
    rubric_adapters = [a for a in adapters if not getattr(a, "autonomous", False)]
    ai_adapters = [a for a in adapters if getattr(a, "autonomous", False)]
    budget = DailyBudget(int(cfg.get("ai_daily_budget", AI_DAILY_BUDGET)),
                         state.get("ai_budget"))
    ai_enabled = bool(cfg.get("ai_review", True))
    interval_min = float(cfg.get("ai_autonomous_interval_minutes",
                                 AI_AUTONOMOUS_INTERVAL_MINUTES))
    tp = float(cfg.get("take_profit_pct", TAKE_PROFIT_PCT))
    sl = float(cfg.get("stop_loss_pct", STOP_LOSS_PCT))
    ledgers = {n: ledger_from_dict(d) for n, d in state["ledgers"].items()}
    for a in adapters: ledgers.setdefault(a.name, PaperLedger(a.name))
    # Copycat fifth ledger: on in production (real state path) or when a
    # trades fetcher is injected (tests); existing four ledgers untouched.
    copycat_on = bool(copycat_mod.cfg_get(cfg, "copycat_enabled")) and \
        (copycat_fetch is not None or state_path == STATE)
    if copycat_on:
        ledgers.setdefault(copycat_mod.COPYCAT_NAME,
                           PaperLedger(copycat_mod.COPYCAT_NAME))
    for led in ledgers.values():  # config wins, so thresholds stay tunable live
        led.take_profit_pct, led.stop_loss_pct = tp, sl
    now = now_dt.isoformat()
    # Capped Nano Omni shadow: production (real state path) or explicit cfg.
    shadow_on = bool(cfg.get("nano_shadow_enabled", state_path == STATE))
    if shadow_on:
        ensure_nano_shadow(state, ledgers, cfg, now)
        if SHADOW_NAME in ledgers:
            ledgers[SHADOW_NAME].take_profit_pct = tp
            ledgers[SHADOW_NAME].stop_loss_pct = sl
    # 1) collect valid snapshots
    valid: dict[str, tuple[str, Snapshot]] = {}
    rejected: dict[str, dict] = {}
    for mint in watch:
        try:
            snap = snaps.get(mint) or fetch(mint, opener=opener)
            symbol = snap.token
            snap = enrich_fn(snap, mint, cfg.get("rpc_url", live_mod.DEFAULT_RPC), opener=opener)
            snap.token = mint  # ledger key = mint, stable across symbol changes
            errs = snap.validate(now_dt)
            if errs:
                rejected[mint] = {"mint": mint, "symbol": symbol, "rejected": errs}; continue
            state["last_prices"][mint] = snap.price_usd
            state["symbols"][mint] = symbol
            valid[mint] = (symbol, snap)
        except Exception as e:
            errors.append(f"{mint[:8]}: {type(e).__name__}: {e}")
    actions = []
    def record(led, symbol, before):
        if len(led.trades) > before:
            actions.append({**led.trades[-1], "symbol": symbol})
    # 2) TP/SL safety first, all four models, every cycle
    tp_sl_closed = set()
    tp_sl_names = [a.name for a in adapters] + \
        ([copycat_mod.COPYCAT_NAME] if copycat_on else []) + \
        ([SHADOW_NAME] if shadow_on and SHADOW_NAME in ledgers else [])
    for mint, (symbol, snap) in valid.items():
        for name in tp_sl_names:
            a_name = name
            led = ledgers[name]; before = len(led.trades)
            if led.check_take_profit_stop_loss(snap, now):
                tp_sl_closed.add((a_name, mint)); record(led, symbol, before)
    # 3) Grok: rubric rules, unchanged
    assessments_by_mint: dict[str, dict[str, dict]] = {m: {} for m in valid}
    for mint, (symbol, snap) in valid.items():
        for a in rubric_adapters:
            assessment = a.assess(snap)
            assessments_by_mint[mint][a.name] = assessment
            if (a.name, mint) in tp_sl_closed: continue
            led = ledgers[a.name]; before = len(led.trades)
            if assessment["decision"] == "paper-enter": led.enter(snap, now)
            elif assessment["decision"] == "paper-exit/watch":
                led.exit(snap, now, "score dropped")
            record(led, symbol, before)
    # 4) Nano Omni/Particle-1/reviewer: AI-autonomous rounds (or labeled mock fallback)
    items = [(mint, valid[mint][0], valid[mint][1]) for mint in watch if mint in valid]
    ai_state = state.setdefault("ai_autonomous", {})
    last_ai_decisions = state.setdefault("last_ai_decisions", {})
    ai_last_failures = state.setdefault("ai_last_failures", {})
    for a in ai_adapters:  # backfill once from rounds stored before this field
        if a.name not in last_ai_decisions:
            derived = _last_ai_decision_from_state(
                a.name, ai_state.get(a.name), state.get("symbols") or {})
            if derived:
                last_ai_decisions[a.name] = derived
    key_slots = [slot for slot, _, _ in openrouter_keys()]
    state["openrouter_key_warnings"] = openrouter_key_warnings()
    key_present = bool(key_slots)
    if key_slots:
        budget.set_slots(key_slots)
    round_due = {}
    for a in ai_adapters:
        last = (ai_state.get(a.name) or {}).get("last_round_at")
        try:
            age_min = (now_dt - datetime.fromisoformat(last)).total_seconds() / 60 if last else None
        except Exception:
            age_min = None
        round_due[a.name] = age_min is None or age_min >= interval_min
    # fair fight: only start a real AI round if BOTH models can call
    budget_ok = budget.remaining(now_dt, key_slots or None) >= len(ai_adapters)
    ai_round_ran = False
    for a in ai_adapters:
        led = ledgers[a.name]
        if ai_enabled and key_present and not round_due[a.name]:
            decisions = a.hold_decisions(
                items,
                f"AI autonomous ({a.model_id}) — between decision rounds, holding",
                f"next AI decision round in ~{interval_min:g} min cadence; "
                "TP/SL safety still checked every cycle")
        elif ai_enabled and key_present and not budget_ok:
            cooled = budget.cooldown_slots(now_dt)
            if cooled and budget.used < budget.limit:
                until = min(budget.cooldown_until[s] for s in cooled)
                ai_last_failures[a.name] = {
                    "model": a.name, "model_id": a.model_id,
                    "timestamp": now, "key_slot": None,
                    "error_type": "RateLimitCooldown", "http_status": 429,
                    "detail": "all keys in 429 cooldown",
                    "cooldown_until": until.isoformat()}
                decisions = a.hold_decisions(
                    items,
                    f"AI unavailable (OpenRouter keys in 429 cooldown until "
                    f"{until.isoformat()}) — holding",
                    "transient rate limit cooldown, not daily budget; "
                    "holding until cooldown clears, no rubric fallback trade")
            else:
                ai_last_failures[a.name] = {
                    "model": a.name, "model_id": a.model_id,
                    "timestamp": now, "key_slot": None,
                    "error_type": "DailyBudgetExhausted",
                    "http_status": None,
                    "detail": f"daily AI budget {budget.used}/{budget.limit}",
                    "cooldown_until": None}
                decisions = a.hold_decisions(
                    items,
                    f"AI unavailable (OpenRouter daily budget {budget.used}/{budget.limit}) — holding",
                    "not enough daily AI budget left for both models; holding, no rubric fallback trade")
        else:
            while True:
                decisions = a.decide_autonomous(
                    items, _portfolio(led, state), budget=budget,
                    opener=ai_opener, now=now_dt, ai_enabled=ai_enabled)
                if getattr(a, "role", None) != "reviewer":
                    break
                # Reviewer auto-swap (John Dec 30): repeat 429 -> switch
                # model out and retry NOW on the next free model, same
                # ledger carried over. Success resets the streak; a
                # one-key 429 then success never reaches here as failure.
                fb = state["reviewer_fallback"]
                if getattr(a, "last_round_succeeded", False):
                    fb["consecutive_429_rounds"] = 0
                    break
                slots_429 = list(getattr(a, "last_429_slots", []) or [])
                if not slots_429:
                    break  # non-429 failure: labeled hold, no swap
                fb["consecutive_429_rounds"] = \
                    int(fb.get("consecutive_429_rounds") or 0) + 1
                if not reviewer_should_swap(state, slots_429):
                    break
                budget.clear_cooldown(slots_429)
                if budget.remaining(now_dt, key_slots or None) < 1:
                    break  # swap deferred to next cycle start (stored)
                swapped = perform_reviewer_swap(
                    state, now, slots_429,
                    f"{a.model_id} 429 on {sorted(set(slots_429))} "
                    f"({fb['consecutive_429_rounds']} consecutive all-429 "
                    "round(s)); John: switch it out")
                if not swapped:
                    break  # chain exhausted: router keeps retrying
                old_name, new_name = swapped
                ledgers[new_name] = ledgers.pop(old_name)
                led = ledgers[new_name]; led.model = new_name
                for pair in list(tp_sl_closed):
                    if pair[0] == old_name:
                        tp_sl_closed.add((new_name, pair[1]))
                a.name, a.model_id = new_name, fb["model_id"]
                a.last_failure = None
                # loop: immediate retry round on the new model
            # Surface WHY a round failed (sanitized); a real round clears it.
            if getattr(a, "last_failure", None):
                fail = dict(a.last_failure)
                if getattr(a, "last_429_slots", None):
                    fail["slots_429"] = sorted(set(a.last_429_slots))
                ai_last_failures[a.name] = fail
            else:
                ai_last_failures.pop(a.name, None)
            if ai_enabled and key_present:
                ai_round_ran = True
                ai_state[a.name] = {"last_round_at": now, "decisions": decisions}
        cash_at_decision = led.cash
        for mint, symbol, snap in items:
            d = decisions[mint]
            assessments_by_mint[mint][a.name] = d
            before = len(led.trades)
            reasoning = (d.get("reasons") or [None])[0]
            if d["action"] == "buy" and (a.name, mint) in tp_sl_closed:
                d["execution"] = "skipped: TP/SL closed this cycle, no same-cycle re-buy"
            elif d["action"] == "buy":
                size_pct = d.get("size_pct_of_cash") or 0
                is_ai = d["mode"].startswith("AI autonomous")
                # AI sizes are % of cash at decision time; mock fallback keeps
                # the old 20%-of-current-cash behavior per fill
                base_cash = cash_at_decision if is_ai else led.cash
                notional = base_cash * size_pct / 100.0
                if not led.enter(snap, now, notional_usd=notional,
                                 allow_add=is_ai, reason=reasoning,
                                 size_pct_of_cash=size_pct):
                    d["execution"] = "not filled (size/cash/position guard)"
            elif d["action"] == "sell":
                is_ai = d["mode"].startswith("AI autonomous")
                fraction = (d.get("sell_pct_of_position") or 100.0) / 100.0
                led.exit(snap, now,
                         "AI autonomous sell" if is_ai else "mock fallback score dropped",
                         fraction=fraction, reason=reasoning)
            record(led, symbol, before)
        last = _last_ai_decision(a, decisions, items, now)
        if last:  # only a real AI round replaces the displayed reasoning
            last_ai_decisions[a.name] = last
    # 4a) Mirror Nano Omni's new paper trades into the capped shadow.
    if shadow_on:
        mirror_nano_trades(state, ledgers, valid, now, actions)
    # 4b) Copycat: smart-money accumulation rules (no AI, no rubric)
    if copycat_on:
        fetch_trades = copycat_fetch or copycat_mod.fetch_pool_trades
        led = ledgers[copycat_mod.COPYCAT_NAME]
        cc_state = state.setdefault("copycat", {"signals": []})
        cc_state["rules"] = {k: copycat_mod.cfg_get(cfg, k)
                             for k in copycat_mod.DEFAULTS}
        cc_state["data_source"] = ("GeckoTerminal free keyless pool trades; "
            "GMGN leaderboard 403, Birdeye wallet PnL needs key/paid, "
            "Solana public RPC signatures 429 -- accumulation proxy, "
            "not proven-wallet mirroring unless copycat_wallets configured")
        # time exit first (TP/SL already ran above)
        max_hold = timedelta(hours=float(
            copycat_mod.cfg_get(cfg, "copycat_max_hold_hours")))
        for mint in list(led.positions):
            if mint not in valid: continue
            buys = [t for t in led.trades if t["token"] == mint
                    and t["action"].startswith("PAPER BUY")]
            opened = buys[-1]["ts"] if buys else None
            try:
                age = now_dt - datetime.fromisoformat(opened)
            except Exception:
                age = None
            if age and age >= max_hold:
                before = len(led.trades)
                led.exit(valid[mint][1], now,
                         f"copycat max hold {max_hold.total_seconds()/3600:g}h")
                record(led, valid[mint][0], before)
                tp_sl_closed.add((copycat_mod.COPYCAT_NAME, mint))
        checked = 0
        for mint, symbol, snap in items:
            if checked >= int(copycat_mod.cfg_get(
                    cfg, "copycat_max_tokens_per_cycle")): break
            if mint in led.positions: continue
            if len(led.positions) >= int(copycat_mod.cfg_get(
                    cfg, "copycat_max_open")): break
            if snap.liquidity_usd < float(copycat_mod.cfg_get(
                    cfg, "copycat_min_liquidity_usd")): continue
            pair = copycat_mod.pair_from_source(snap.source)
            if not pair: continue
            checked += 1
            try:
                trades = fetch_trades(pair, opener=opener)
            except Exception as e:
                errors.append(f"copycat {symbol}: {type(e).__name__}")
                continue
            sig = copycat_mod.evaluate_signal(trades, now_dt, cfg,
                                              snap.price_usd)
            sig.update({"ts": now, "mint": mint, "symbol": symbol})
            if not sig["signal"]:
                if sig["reasons"]:  # near-signal skipped: keep evidence
                    cc_state["signals"] = (cc_state.get("signals") or [])[-19:] + [sig]
                continue
            # guards: safety filters, cooldown, same-cycle TP/SL
            skip = None
            if not (snap.mint_authority_revoked and snap.freeze_authority_revoked):
                skip = "mint/freeze authority not both revoked"
            elif float(copycat_mod.cfg_get(cfg, "copycat_max_top10_pct")) \
                    < snap.top10_holder_pct < 99.0:
                # top10 >=99% = UNKNOWN, not measured concentration:
                # enrich() counts pool accounts, so live snapshots read
                # ~100% for every token (Dec 31: a $1,604-vs-$1 signal
                # was blocked by this alone). Blocking on unknown data
                # made Copycat unable to ever enter; authority +
                # liquidity guards still apply.
                skip = f"top10 {snap.top10_holder_pct:.0f}% too concentrated"
            elif (copycat_mod.COPYCAT_NAME, mint) in tp_sl_closed:
                skip = "TP/SL/time exit this cycle, no same-cycle re-buy"
            else:
                sells = [t for t in led.trades if t["token"] == mint
                         and "pnl_usd" in t]
                if sells:
                    try:
                        since = now_dt - datetime.fromisoformat(sells[-1]["ts"])
                        if since < timedelta(hours=float(copycat_mod.cfg_get(
                                cfg, "copycat_cooldown_hours"))):
                            skip = "cooldown after last exit on this mint"
                    except Exception:
                        pass
            if skip:
                sig["signal"] = None; sig["reasons"].append(f"skip: {skip}")
                cc_state["signals"] = (cc_state.get("signals") or [])[-19:] + [sig]
                continue
            before = len(led.trades)
            entered = led.enter(
                snap, now,
                notional_usd=float(copycat_mod.cfg_get(
                    cfg, "copycat_position_usd")),
                reason=copycat_mod.signal_reason(sig, symbol))
            sig["entered"] = bool(entered)
            cc_state["signals"] = (cc_state.get("signals") or [])[-19:] + [sig]
            record(led, symbol, before)
        cc_state["last_check_at"] = now
    # 5) drawdown bookkeeping + rows in watch order
    for led in ledgers.values():
        eq = led.equity(state["last_prices"]); led.peak = max(led.peak, eq)
        if led.peak: led.max_drawdown = max(led.max_drawdown, (led.peak - eq) / led.peak)
    rows = []
    for mint in watch:
        if mint in rejected:
            rows.append(rejected[mint]); continue
        if mint not in valid: continue
        symbol, snap = valid[mint]
        assessments = [assessments_by_mint[mint][a.name] for a in adapters]
        rows.append({"mint": mint, "symbol": symbol, "price_usd": snap.price_usd,
                     "liquidity_usd": snap.liquidity_usd, "volume_1h_usd": snap.volume_1h_usd,
                     "top10_holder_pct": round(snap.top10_holder_pct, 2),
                     "mint_authority_revoked": snap.mint_authority_revoked,
                     "freeze_authority_revoked": snap.freeze_authority_revoked,
                     "source": snap.source, "assessments": assessments,
                     "models_agree": len({x.get("action") or x["decision"]
                                          for x in assessments}) == 1})
    state["ai_budget"] = budget.to_dict()
    state.update({"watch_tokens": watch, "cycles": state.get("cycles", 0) + 1,
                  "last_cycle_at": now,
                  "ledgers": {n: ledger_to_dict(l) for n, l in ledgers.items()}})
    save_state(state, state_path)
    summary = {n: l.summary(state["last_prices"]) for n, l in ledgers.items()}
    entry = {"ts": now, "simulated": True, "cycle": state["cycles"], "added_trending": added,
             "rows": rows, "actions": actions, "errors": errors, "ledgers": summary,
             "ai_budget": budget.to_dict(),
             "ai_autonomous": {"interval_minutes": interval_min,
                               "round_ran": ai_round_ran,
                               "key_present": key_present,
                               "key_slots": key_slots}}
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
            scores = " · ".join(
                f"{a['model']} {a.get('action') or a['decision']}"
                + (f" {a['score']}" if a.get("score") is not None else "")
                + f" ({a['mode']})" for a in r["assessments"])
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
