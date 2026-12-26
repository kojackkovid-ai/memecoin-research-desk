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
ENTRY_SCORE = 50           # paper-enter at score >= 50 (lowered from 65, Dec 26 2026)
EXIT_SCORE = 40            # paper-exit/watch below 40 (was 45)
TAKE_PROFIT_PCT = 50.0     # paper-sell at >= +50% vs entry price (configurable)
STOP_LOSS_PCT = 30.0       # paper-sell at <= -30% vs entry price (configurable)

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
    """Clearly-labeled mock. Used unless real API env vars are set."""
    name = "mock"; bias = 0
    def assess(self, s: Snapshot) -> dict:
        score, reasons, missing = rubric(s)
        score = max(0, min(100, score + self.bias))
        return {"model": self.name, "mode": "MOCK (simulated, no API call)",
                "score": score, "reasons": reasons, "missing_or_risk": missing,
                "uncertainty": "high — rubric only, not a probability of profit",
                "decision": decision_for(score)}

class AstraAdapter(MockAdapter):
    name = "Astra analyst"; bias = 0
    def assess(self, s):
        if os.environ.get("ASTRA_API_KEY") and os.environ.get("ASTRA_API_URL"):
            return _remote_assess(self.name, os.environ["ASTRA_API_URL"], os.environ["ASTRA_API_KEY"], s)
        return super().assess(s)

class GrokAdapter(MockAdapter):
    name = "Grok reviewer"; bias = -7  # independent, more skeptical mock lens
    def assess(self, s):
        if os.environ.get("XAI_API_KEY"):
            return _remote_assess(self.name, "https://api.x.ai/v1/chat/completions",
                                  os.environ["XAI_API_KEY"], s, model=os.environ.get("GROK_MODEL","grok-4"))
        return super().assess(s)

def _remote_assess(name, url, key, s, model="default"):
    """Optional authorized API path. Falls back to labeled mock on any failure."""
    try:
        prompt = ("Score this memecoin snapshot 0-100 as a descriptive research rubric "
                  "(not profit probability). Reply JSON {score,reasons,missing_or_risk}. " + json.dumps(asdict(s)))
        req = urllib.request.Request(url, data=json.dumps(
            {"model": model, "messages":[{"role":"user","content":prompt}]}).encode(),
            headers={"Content-Type":"application/json","Authorization":f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            content = json.load(r)["choices"][0]["message"]["content"]
        parsed = json.loads(content[content.index("{"):content.rindex("}")+1])
        score = max(0, min(100, int(parsed["score"])))
        return {"model": name, "mode": "API", "score": score,
                "reasons": parsed.get("reasons",[]), "missing_or_risk": parsed.get("missing_or_risk",[]),
                "uncertainty": "model output, not a probability of profit",
                "decision": decision_for(score)}
    except Exception as e:
        out = MockAdapter().assess(s); out["model"]=name
        out["mode"]=f"MOCK fallback (API failed: {type(e).__name__})"; return out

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
    def enter(self, s: Snapshot, ts: str):
        if s.token in self.positions or self.cash < 5: return
        notional = round(min(self.cash * 0.20, self.cash), 2)  # 20% of cash per paper position
        slip = self._slippage(s, notional); fee = notional * FEE_RATE
        qty = (notional - fee) / (s.price_usd * (1 + slip))
        self.cash -= notional
        self.positions[s.token] = {"qty": qty, "cost": notional, "entry_price": s.price_usd}
        self.trades.append({"ts":ts,"model":self.model,"action":"PAPER BUY (simulated)",
            "token":s.token,"notional_usd":notional,"fee_usd":round(fee,4),
            "slippage_pct":round(slip*100,3),"price_usd":s.price_usd,"qty":qty})
    def exit(self, s: Snapshot, ts: str, why: str):
        p = self.positions.pop(s.token, None)
        if not p: return
        slip = self._slippage(s, p["qty"] * s.price_usd)
        gross = p["qty"] * s.price_usd * (1 - slip); fee = gross * FEE_RATE
        proceeds = gross - fee; self.cash += proceeds
        realized = round(proceeds - p["cost"], 2)
        self.trades.append({"ts":ts,"model":self.model,"action":f"PAPER SELL (simulated, {why})",
            "token":s.token,"proceeds_usd":round(proceeds,2),"fee_usd":round(fee,4),
            "slippage_pct":round(slip*100,3),"price_usd":s.price_usd,
            "entry_price_usd":p["entry_price"],"cost_usd":round(p["cost"],2),
            "exit_reason":why,
            "return_pct":round((s.price_usd / p["entry_price"] - 1) * 100, 2) if p["entry_price"] else None,
            "pnl_usd":realized,"realized_pnl_usd":realized})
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
    adapters = [AstraAdapter(), GrokAdapter()]
    ledgers = {a.name: PaperLedger(a.name) for a in adapters}
    log, prices = [], {}
    for s in snaps:
        replay_time = datetime.fromisoformat(s.timestamp.replace("Z","+00:00"))
        errs = s.validate(replay_time)
        if errs:
            log.append({"ts":s.timestamp,"token":s.token,"rejected":errs,"simulated":True}); continue
        prices[s.token] = s.price_usd
        assessments = [a.assess(s) for a in adapters]
        agree = assessments[0]["decision"] == assessments[1]["decision"]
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
