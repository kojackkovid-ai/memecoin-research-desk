#!/usr/bin/env python3
"""Memecoin dual-model PAPER research desk. Simulation only.

No wallet, signing, transactions, real orders, or buy/sell alerts.
Scores are a descriptive 0-100 rubric, NOT a probability of profit.
"""
from __future__ import annotations
import json, math, os, urllib.request
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
FEE_RATE = 0.0025          # hypothetical 0.25% per paper fill
MAX_STALE_SECONDS = 3600   # reject snapshots older than this vs replay clock
ENTRY_SCORE = 45           # paper-enter at score >= 45 (lowered 65->50->45, Dec 26 2026)
EXIT_SCORE = 40            # paper-exit/watch below 40 (was 45)
TAKE_PROFIT_PCT = 50.0     # paper-sell at >= +50% vs entry price (configurable)
STOP_LOSS_PCT = 30.0       # paper-sell at <= -30% vs entry price (configurable)
# OpenRouter FREE models (Dec 26, 2026). Key from env OPENROUTER_API_KEY only —
# never stored in config/state/logs. GLM/Nemotron are AI-AUTONOMOUS paper
# traders (John, Dec 26): full snapshots + portfolio in ONE batched call per
# model per decision round, buy/sell/hold + size by their own reasoning, NO
# rubric entry/exit gates. Free tier ~50 req/day, so rounds are paced by
# AI_AUTONOMOUS_INTERVAL_MINUTES under a persisted daily budget guard.
# Astra/Grok stay rubric mocks, unchanged. TP/SL safety applies to all four.
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
ANALYST_MODEL = "z-ai/glm-5.3:free"                    # GLM 5.3 (free)
REVIEWER_MODEL = "nvidia/nemotron-3.5-super-vl:free"   # Nemotron 3.5 Super VL (free)
AI_DAILY_BUDGET = 48       # requests/day across BOTH models (under 50 free cap)
AI_AUTONOMOUS_INTERVAL_MINUTES = 30.0  # 30min rounds, 48/day budget caps at 24 rounds

def decision_for(score: int) -> str:
    return "paper-enter" if score >= ENTRY_SCORE else ("paper-exit/watch" if score < EXIT_SCORE else "watch")

@dataclass
class Snapshot:
    token: str; timestamp: str; price_usd: float; liquidity_usd: float
    volume_1h_usd: float; holders: int; top10_holder_pct: float
    mint_authority_revoked: bool; freeze_authority_revoked: bool
    source: str = "offline-fixture"

    def validate(self, replay_time: datetime) -> list[str]:
        errs = []
        if not self.token: errs.append("missing token")
        for f in ("price_usd","liquidity_usd","volume_1h_usd"):
            v = getattr(self, f)
            if v is None or not isinstance(v,(int,float)) or math.isnan(v) or v < 0:
                errs.append(f"invalid {f}")
        if self.price_usd == 0: errs.append("zero price")
        if not (0 <= self.top10_holder_pct <= 100): errs.append("top10 pct out of range")
        try:
            ts = datetime.fromisoformat(self.timestamp.replace("Z","+00:00"))
            if ts.tzinfo is None: ts = ts.replace(tzinfo=timezone.utc)
            age = (replay_time - ts).total_seconds()
            if age > MAX_STALE_SECONDS: errs.append(f"stale snapshot ({age:.0f}s)")
            if age < -300: errs.append("timestamp in future (conflicting)")
        except Exception:
            errs.append("bad timestamp")
        return errs

def rubric(s: Snapshot) -> tuple[int, list[str], list[str]]:
    """Descriptive evidence rubric. Not calibrated, not a profit probability."""
    score, reasons, missing = 0, [], []
    if s.liquidity_usd >= 100_000: score += 25; reasons.append("liquidity >= $100k (+25)")
    elif s.liquidity_usd >= 25_000: score += 15; reasons.append("liquidity >= $25k (+15)")
    elif s.liquidity_usd >= 5_000: score += 5; reasons.append("thin liquidity (+5)")
    else: missing.append("liquidity under $5k")
    ratio = s.volume_1h_usd / s.liquidity_usd if s.liquidity_usd else 0
    if 0.05 <= ratio <= 1.0: score += 20; reasons.append("volume/liquidity in sane band (+20)")
    elif ratio > 1.0: score += 5; reasons.append("volume >> liquidity, churn risk (+5)")
    else: missing.append("low recent volume")
    if s.holders >= 1000: score += 15; reasons.append("1000+ holders (+15)")
    elif s.holders >= 250: score += 8; reasons.append("250+ holders (+8)")
    else: missing.append("few holders")
    if s.top10_holder_pct <= 25: score += 15; reasons.append("top10 <= 25% (+15)")
    elif s.top10_holder_pct <= 45: score += 7; reasons.append("top10 <= 45% (+7)")
    else: missing.append("holder concentration high")
    if s.mint_authority_revoked: score += 12; reasons.append("mint authority revoked (+12)")
    else: missing.append("mint authority NOT revoked")
    if s.freeze_authority_revoked: score += 13; reasons.append("freeze authority revoked (+13)")
    else: missing.append("freeze authority NOT revoked")
    return min(score,100), reasons, missing

class MockAdapter:
    """Clearly-labeled mock rubric lens. Default unless AI review is invoked."""
    name = "mock"; bias = 0; model_id = None
    def rubric_assessment(self, s: Snapshot) -> dict:
        score, reasons, missing = rubric(s)
        score = max(0, min(100, score + self.bias))
        return {"model": self.name, "model_id": self.model_id,
                "mode": "MOCK (simulated, no API call)",
                "score": score, "rubric_score": score, "reasons": reasons,
                "missing_or_risk": missing,
                "uncertainty": "high \u2014 rubric only, not a probability of profit",
                "decision": decision_for(score)}
    def assess(self, s: Snapshot, **kw) -> dict:
        return self.rubric_assessment(s)

class DailyBudget:
    """Persisted daily request guard shared by both AI models.

    Counts ATTEMPTS (a failed call may still count against the free cap).
    Resets on UTC date change. Serializes to/from plain dict for state file.
    """
    def __init__(self, limit: int = AI_DAILY_BUDGET, state: dict | None = None):
        self.limit = max(0, int(limit))
        state = state or {}
        self.date = state.get("date")
        self.used = int(state.get("used", 0))
    def _roll(self, now: datetime):
        today = now.astimezone(timezone.utc).date().isoformat()
        if self.date != today:
            self.date, self.used = today, 0
    def try_consume(self, now: datetime | None = None) -> bool:
        self._roll(now or datetime.now(timezone.utc))
        if self.used >= self.limit:
            return False
        self.used += 1
        return True
    def remaining(self, now: datetime | None = None) -> int:
        self._roll(now or datetime.now(timezone.utc))
        return max(0, self.limit - self.used)
    def to_dict(self) -> dict:
        self._roll(datetime.now(timezone.utc))
        return {"date": self.date, "used": self.used, "limit": self.limit}

class OpenRouterAdapter(MockAdapter):
    """AI-autonomous paper trader (GLM / Nemotron).

    When OPENROUTER_API_KEY is present, the model receives the FULL snapshot
    of every watch token plus its own portfolio (cash, equity, positions with
    entry/current/unrealized, recent trades) in one batched call and decides
    buy/sell/hold + position size with reasoning per token. There are NO
    rubric entry/exit gates on this path: a token the rubric scores 10 can be
    bought and a rubric-85 holding can be sold, if the model so decides.
    Hard safety kept: paper only, TP/SL force-close (in the ledger/cycle),
    shared daily budget guard, sizes clamped to available cash/position.
    No key (or AI disabled) -> clearly-labeled MOCK fallback on the rubric,
    so the local desk keeps running and the log says it is not AI.
    Key present but budget exhausted / API failure -> HOLD, labeled; the
    rubric never silently trades in the AI's place.
    Key: env OPENROUTER_API_KEY only. Never stored, logged, or returned.
    assess() remains rubric-only research scoring for replay/live tabs and
    never spends AI budget.
    """
    autonomous = True
    def __init__(self, model_id: str | None = None):
        if model_id:
            self.model_id = model_id
    def assess(self, s: Snapshot, **kw) -> dict:
        return self.rubric_assessment(s)
    # --- decision helpers -------------------------------------------------
    def _assessment(self, action, mode, reasoning, risks=None, size_pct=None,
                    sell_pct=None, confidence=None, score=None):
        decision = {"buy": "paper-enter", "sell": "paper-exit",
                    "hold": "hold"}[action]
        return {"model": self.name, "model_id": self.model_id, "mode": mode,
                "action": action, "decision": decision, "score": score,
                "rubric_score": score,
                "size_pct_of_cash": size_pct,
                "sell_pct_of_position": sell_pct,
                "confidence": confidence,
                "reasons": [str(reasoning)[:500]] if reasoning else [],
                "missing_or_risk": [str(x)[:200] for x in (risks or [])[:8]],
                "uncertainty": "AI/mock decision, not a probability of profit"}
    def mock_fallback_decisions(self, items, why: str) -> dict:
        """Labeled rubric mock, used ONLY when no AI key / AI disabled."""
        out = {}
        for mint, symbol, snap in items:
            base = self.rubric_assessment(snap)
            action = {"paper-enter": "buy", "paper-exit/watch": "sell",
                      "watch": "hold"}[base["decision"]]
            out[mint] = self._assessment(
                action, f"MOCK fallback ({why}) — rubric, not AI autonomous",
                f"mock rubric score {base['score']}/100 -> {action}",
                risks=base["missing_or_risk"],
                size_pct=20.0 if action == "buy" else None,
                sell_pct=100.0 if action == "sell" else None,
                score=base["score"])
        return out
    def hold_decisions(self, items, mode: str, reasoning: str) -> dict:
        return {mint: self._assessment("hold", mode, reasoning)
                for mint, symbol, snap in items}
    def decide_autonomous(self, items, portfolio: dict, budget: DailyBudget | None = None,
                          opener=None, now: datetime | None = None,
                          ai_enabled: bool = True) -> dict:
        """One batched AI decision round. items=[(mint, symbol, Snapshot)]."""
        if not ai_enabled:
            return self.mock_fallback_decisions(items, "AI disabled in config")
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            return self.mock_fallback_decisions(items, "no OPENROUTER_API_KEY in env")
        now = now or datetime.now(timezone.utc)
        if budget is not None and not budget.try_consume(now):
            return self.hold_decisions(
                items,
                f"AI unavailable (OpenRouter daily budget exhausted {budget.used}/{budget.limit}) — holding",
                "daily AI budget exhausted; holding until reset, no rubric fallback trade")
        try:
            return self._call_autonomous(items, portfolio, key, opener=opener)
        except Exception as e:  # HTTP, timeout, bad JSON: hold, labeled
            return self.hold_decisions(
                items,
                f"MOCK fallback (OpenRouter failed: {type(e).__name__}) — holding, no rubric trade",
                "AI call failed; holding this round rather than trading on the rubric")
    def _call_autonomous(self, items, portfolio: dict, key: str, opener=None) -> dict:
        payload = {
            "portfolio": portfolio,
            "tokens": [{"mint": mint, "symbol": symbol, "snapshot": asdict(snap)}
                       for mint, symbol, snap in items],
        }
        prompt = (
            "You are an autonomous PAPER trader managing a $100 virtual memecoin "
            "portfolio. No real money or orders exist. Reason for yourself: there "
            "is no scoring rubric and no entry/exit threshold — decide buy, sell, "
            "or hold for EVERY token listed, with position sizing. Be skeptical: "
            "most memecoins go to zero, holding everything (buying nothing) is a "
            "valid decision, and unknown data (holders=0, top10 near 100 incl. "
            "pool accounts) means missing evidence, not safety. Consider "
            "liquidity, volume, authority revocation, concentration, your cash, "
            "open positions and their unrealized P&L, and diversification. "
            "System safety you cannot override: positions force-close at "
            "take-profit/stop-loss levels in the portfolio data; paper fills pay "
            "0.25% fee + slippage. For buy: size_pct_of_cash 0-100 (total buys "
            "should not exceed 100% of cash; buying a held token adds to it). "
            "For sell: sell_pct_of_position 0-100. Reply with JSON only: "
            '{"decisions": [{"token": "<mint>", "action": "buy|sell|hold", '
            '"size_pct_of_cash": <number>, "sell_pct_of_position": <number>, '
            '"confidence": <0-100>, "reasoning": "<why, specific to the data>", '
            '"risks": ["<short strings>"]}]}.\n'
            "Data: " + json.dumps(payload))
        req = urllib.request.Request(OPENROUTER_URL, data=json.dumps({
            "model": self.model_id, "temperature": 0.2, "max_tokens": 2000,
            "messages": [{"role": "user", "content": prompt}]}).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}",
                     "X-Title": "memecoin-research-desk"})
        open_fn = opener or urllib.request.urlopen
        with open_fn(req, timeout=60) as r:
            content = json.load(r)["choices"][0]["message"]["content"]
        parsed = json.loads(content[content.index("{"):content.rindex("}") + 1])
        raw = parsed.get("decisions")
        if not isinstance(raw, list):
            raise ValueError("AI reply missing decisions list")
        by_token = {}
        for d in raw:
            if isinstance(d, dict) and d.get("token") not in by_token:
                by_token[d.get("token")] = d
        def num(v, lo, hi, default=None):
            try:
                v = float(v)
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, v)) if math.isfinite(v) else default
        out = {}
        for mint, symbol, snap in items:
            d = by_token.get(mint)
            if not d:
                out[mint] = self._assessment(
                    "hold", f"AI autonomous ({self.model_id} via OpenRouter free)",
                    "AI returned no decision for this token; holding")
                continue
            action = str(d.get("action", "hold")).lower().strip()
            if action not in ("buy", "sell", "hold"):
                action = "hold"
            out[mint] = self._assessment(
                action, f"AI autonomous ({self.model_id} via OpenRouter free)",
                d.get("reasoning") or "AI gave no reasoning",
                risks=d.get("risks") if isinstance(d.get("risks"), list) else [],
                size_pct=num(d.get("size_pct_of_cash"), 0, 100, 0.0) if action == "buy" else None,
                sell_pct=num(d.get("sell_pct_of_position"), 0, 100, 100.0) if action == "sell" else None,
                confidence=num(d.get("confidence"), 0, 100))
        return out

class AstraAdapter(MockAdapter):
    """Original mock analyst. Ledger preserved alongside the AI models."""
    name = "Astra analyst"; bias = 0

class GrokAdapter(MockAdapter):
    """Original mock reviewer, skeptical lens. Ledger preserved."""
    name = "Grok reviewer"; bias = -7

class AnalystAdapter(OpenRouterAdapter):
    name = "GLM 5.3 analyst"; bias = 0; model_id = ANALYST_MODEL

class ReviewerAdapter(OpenRouterAdapter):
    name = "Nemotron reviewer"; bias = -7  # bias only in labeled mock fallback
    model_id = REVIEWER_MODEL

def make_adapters(cfg: dict | None = None) -> list:
    """4 models, separate $100 paper ledger each (John, Dec 26 2026):
    Astra + Grok rubric mocks unchanged; GLM + Nemotron AI-autonomous
    (own buy/sell/hold + size reasoning, no rubric gates) when a key is set.
    Only the AI pair can spend the shared daily AI budget."""
    cfg = cfg or {}
    return [AstraAdapter(), GrokAdapter(),
            AnalystAdapter(cfg.get("ai_analyst_model") or ANALYST_MODEL),
            ReviewerAdapter(cfg.get("ai_reviewer_model") or REVIEWER_MODEL)]

class PaperLedger:
    """Separate virtual ledger per model. $100 start, fees + slippage modeled."""
    def __init__(self, model: str, start: float = 100.0,
                 take_profit_pct: float = TAKE_PROFIT_PCT,
                 stop_loss_pct: float = STOP_LOSS_PCT):
        self.model, self.cash, self.start = model, start, start
        self.take_profit_pct = float(take_profit_pct)
        self.stop_loss_pct = float(stop_loss_pct)
        self.positions: dict[str, dict] = {}; self.trades: list[dict] = []
        self.peak = start; self.max_drawdown = 0.0
    def _slippage(self, s: Snapshot, notional: float) -> float:
        # hypothetical: 0.1% base + size vs liquidity impact, capped 5%
        return min(0.05, 0.001 + (notional / s.liquidity_usd if s.liquidity_usd else 0.05))
    def enter(self, s: Snapshot, ts: str, notional_usd: float | None = None,
              allow_add: bool = False, reason: str | None = None,
              size_pct_of_cash: float | None = None) -> bool:
        """Paper buy. Default: rubric models, 20% of cash, no adding.
        AI-autonomous models pass their own notional and may add to a held
        position (weighted-average entry). Size is clamped to cash on hand."""
        if s.token in self.positions and not allow_add: return False
        if notional_usd is None:
            if self.cash < 5: return False
            notional = round(min(self.cash * 0.20, self.cash), 2)
        else:
            notional = round(min(float(notional_usd), self.cash), 2)
            if notional < 1: return False
        slip = self._slippage(s, notional); fee = notional * FEE_RATE
        qty = (notional - fee) / (s.price_usd * (1 + slip))
        self.cash -= notional
        old = self.positions.get(s.token)
        if old:
            total_qty = old["qty"] + qty
            old["entry_price"] = (old["qty"] * old["entry_price"] + qty * s.price_usd) / total_qty
            old["qty"] = total_qty; old["cost"] += notional
        else:
            self.positions[s.token] = {"qty": qty, "cost": notional, "entry_price": s.price_usd}
        trade = {"ts":ts,"model":self.model,"action":"PAPER BUY (simulated)",
            "token":s.token,"notional_usd":notional,"fee_usd":round(fee,4),
            "slippage_pct":round(slip*100,3),"price_usd":s.price_usd,"qty":qty}
        if size_pct_of_cash is not None: trade["size_pct_of_cash"] = size_pct_of_cash
        if reason: trade["decision_reason"] = str(reason)[:500]
        self.trades.append(trade)
        return True
    def exit(self, s: Snapshot, ts: str, why: str, fraction: float = 1.0,
             reason: str | None = None) -> bool:
        """Paper sell; fraction<1 is a partial sell (AI sizing), cost basis
        and realized P&L split proportionally. Default full exit."""
        p = self.positions.get(s.token)
        if not p: return False
        fraction = max(0.0, min(1.0, float(fraction)))
        if fraction <= 0: return False
        qty_sell = p["qty"] * fraction; cost_basis = p["cost"] * fraction
        slip = self._slippage(s, qty_sell * s.price_usd)
        gross = qty_sell * s.price_usd * (1 - slip); fee = gross * FEE_RATE
        proceeds = gross - fee; self.cash += proceeds
        realized = round(proceeds - cost_basis, 2)
        if fraction >= 0.999:
            self.positions.pop(s.token, None)
        else:
            p["qty"] -= qty_sell; p["cost"] -= cost_basis
        trade = {"ts":ts,"model":self.model,"action":f"PAPER SELL (simulated, {why})",
            "token":s.token,"proceeds_usd":round(proceeds,2),"fee_usd":round(fee,4),
            "slippage_pct":round(slip*100,3),"price_usd":s.price_usd,
            "entry_price_usd":p["entry_price"],"cost_usd":round(cost_basis,2),
            "exit_reason":why,"sell_pct_of_position":round(fraction*100,2),
            "return_pct":round((s.price_usd / p["entry_price"] - 1) * 100, 2) if p["entry_price"] else None,
            "pnl_usd":realized,"realized_pnl_usd":realized}
        if reason: trade["decision_reason"] = str(reason)[:500]
        self.trades.append(trade)
        return True
    def check_take_profit_stop_loss(self, s: Snapshot, ts: str) -> bool:
        """Paper-close if price hit TP/SL vs entry. Returns True if closed.

        Checked before score entry/exit so a TP/SL close is never instantly
        re-bought in the same cycle. Realized P&L lands in the sell trade.
        """
        p = self.positions.get(s.token)
        if not p or not p.get("entry_price"): return False
        change_pct = (s.price_usd / p["entry_price"] - 1) * 100
        if change_pct >= self.take_profit_pct:
            self.exit(s, ts, f"take-profit +{self.take_profit_pct:g}% hit ({change_pct:+.1f}%)")
            return True
        if change_pct <= -self.stop_loss_pct:
            self.exit(s, ts, f"stop-loss -{self.stop_loss_pct:g}% hit ({change_pct:+.1f}%)")
            return True
        return False
    def equity(self, prices: dict) -> float:
        return self.cash + sum(p["qty"]*prices.get(t, p["entry_price"]) for t,p in self.positions.items())
    def summary(self, prices: dict) -> dict:
        eq = self.equity(prices); closed = [t for t in self.trades if "pnl_usd" in t]
        return {"model":self.model,"simulated":True,"start_usd":self.start,
            "cash_usd":round(self.cash,2),"equity_usd":round(eq,2),
            "hypothetical_pnl_usd":round(eq-self.start,2),
            "realized_pnl_usd":round(sum(t["pnl_usd"] for t in closed),2),
            "take_profit_pct":self.take_profit_pct,"stop_loss_pct":self.stop_loss_pct,
            "closed_trades":len(closed),
            "wins":sum(1 for t in closed if t["pnl_usd"]>0),
            "losses":sum(1 for t in closed if t["pnl_usd"]<=0),
            "open_positions":list(self.positions),
            "max_drawdown_pct":round(self.max_drawdown*100,2)}

def run_replay(path: Path | None = None) -> dict:
    path = path or ROOT/"data"/"fixtures.json"
    raw = json.loads(path.read_text())
    snaps = [Snapshot(**r) for r in raw["snapshots"]]
    snaps.sort(key=lambda s: s.timestamp)
    adapters = make_adapters()  # replay is rubric-only, never spends AI budget
    ledgers = {a.name: PaperLedger(a.name) for a in adapters}
    log, prices = [], {}
    for s in snaps:
        replay_time = datetime.fromisoformat(s.timestamp.replace("Z","+00:00"))
        errs = s.validate(replay_time)
        if errs:
            log.append({"ts":s.timestamp,"token":s.token,"rejected":errs,"simulated":True}); continue
        prices[s.token] = s.price_usd
        assessments = [a.assess(s) for a in adapters]
        agree = len({a["decision"] for a in assessments}) == 1
        for a, assessment in zip(adapters, assessments):
            led = ledgers[a.name]
            if assessment["decision"] == "paper-enter": led.enter(s, s.timestamp)
            elif assessment["decision"] == "paper-exit/watch": led.exit(s, s.timestamp, "score dropped")
            eq = led.equity(prices); led.peak = max(led.peak, eq)
            if led.peak: led.max_drawdown = max(led.max_drawdown, (led.peak-eq)/led.peak)
        log.append({"ts":s.timestamp,"token":s.token,"source":s.source,"simulated":True,
                    "assessments":assessments,"models_agree":agree})
    # final hypothetical liquidation at last replay price
    last = {s.token: s for s in snaps}
    for led in ledgers.values():
        for token in list(led.positions):
            led.exit(last[token], last[token].timestamp, "end of replay liquidation")
    return {"simulated": True, "warning": "PAPER ONLY — no real funds, orders, or profit claims.",
            "dataset": raw.get("name","fixtures"), "log": log,
            "ledgers": {k: {"summary": v.summary(prices), "trades": v.trades} for k,v in ledgers.items()}}

def main():
    report = run_replay()
    out = ROOT/"output"; out.mkdir(exist_ok=True)
    (out/"report.json").write_text(json.dumps(report, indent=2))
    with open(out/"log.jsonl","w") as f:
        for row in report["log"]: f.write(json.dumps(row)+"\n")
    print("=== SIMULATION ONLY — paper research desk, $100 virtual per model ===")
    for name, data in report["ledgers"].items():
        s = data["summary"]
        print(f"{name}: equity ${s['equity_usd']} (hypothetical P&L ${s['hypothetical_pnl_usd']}), "
              f"closed {s['closed_trades']} (W{s['wins']}/L{s['losses']}), max DD {s['max_drawdown_pct']}%")
    print(f"Wrote {out/'report.json'} and {out/'log.jsonl'}")

if __name__ == "__main__":
    main()
