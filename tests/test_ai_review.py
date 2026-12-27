import io, json, os, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
import paper_live
from desk import (Snapshot, AnalystAdapter, ReviewerAdapter, DailyBudget,
                  PaperLedger, ANALYST_MODEL, REVIEWER_MODEL, OPENROUTER_URL)

MINT = "So11111111111111111111111111111111111111112"
FAKE_KEY = "sk-or-test-not-a-real-key"
PORTFOLIO = {"model": "GLM 5.3 analyst", "cash_usd": 80.0, "equity_usd": 97.5,
             "start_usd": 100.0, "realized_pnl_usd": 0.0,
             "open_positions": [{"mint": MINT, "symbol": "TEST", "qty": 10,
                                 "entry_price_usd": 1.0, "current_price_usd": 1.2,
                                 "cost_usd": 20.0, "current_value_usd": 24.0,
                                 "unrealized_pct": 20.0}],
             "recent_trades": [], "take_profit_pct": 50.0, "stop_loss_pct": 30.0}

def snap(liq=200_000, vol=20_000, top10=10.0, price=1.0,
         mint_rev=True, freeze_rev=True):
    # default rubric: 25+20+0+15+12+13 = 85 analyst, 78 reviewer
    return Snapshot(token=MINT, timestamp=datetime.now(timezone.utc).isoformat(),
                    price_usd=price, liquidity_usd=liq, volume_1h_usd=vol, holders=0,
                    top10_holder_pct=top10, mint_authority_revoked=mint_rev,
                    freeze_authority_revoked=freeze_rev, source="test")

def low_snap(price=1.0):
    # rubric 15 (liquidity only): far below the old 50 entry gate
    return snap(liq=60_000, vol=100, top10=100, price=price,
                mint_rev=False, freeze_rev=False)

class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()

def ai_opener(decisions, calls=None):
    """decisions: list, or callable(model_id) -> list."""
    def opener(req, timeout=None):
        if calls is not None: calls.append(req)
        body = json.loads(req.data)
        dec = decisions(body["model"]) if callable(decisions) else decisions
        payload = {"choices": [{"message": {"content": json.dumps({"decisions": dec})}}]}
        return FakeResp(json.dumps(payload).encode())
    return opener

def buy_decision(size=10, token=MINT, reasoning="liquid enough, small size"):
    return [{"token": token, "action": "buy", "size_pct_of_cash": size,
             "confidence": 60, "reasoning": reasoning, "risks": ["holders unknown"]}]

class TestAIAutonomousAdapter(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY}); p.start(); self.addCleanup(p.stop)
    def test_model_ids(self):
        self.assertEqual(ANALYST_MODEL, "z-ai/glm-5.3:free")
        self.assertEqual(REVIEWER_MODEL, "nvidia/nemotron-3.5-super-vl:free")
    def test_ai_buys_below_rubric_gate_with_own_size(self):
        calls = []
        items = [(MINT, "TEST", low_snap())]  # rubric 15: old gate would block
        d = AnalystAdapter().decide_autonomous(
            items, PORTFOLIO, budget=DailyBudget(40),
            opener=ai_opener(buy_decision(size=10), calls))[MINT]
        self.assertEqual(len(calls), 1)
        req = calls[0]
        self.assertEqual(req.full_url, OPENROUTER_URL)
        self.assertEqual(req.headers["Authorization"], f"Bearer {FAKE_KEY}")
        sent = json.loads(req.data)
        self.assertEqual(sent["model"], "z-ai/glm-5.3:free")
        prompt = sent["messages"][0]["content"]
        self.assertIn(MINT, prompt)                 # full snapshot sent
        self.assertIn('"cash_usd": 80.0', prompt)   # portfolio sent
        self.assertIn("unrealized_pct", prompt)
        self.assertEqual(d["action"], "buy")
        self.assertEqual(d["size_pct_of_cash"], 10)
        self.assertIsNone(d["score"])               # no rubric score/gate
        self.assertIn("AI autonomous", d["mode"])
        self.assertIn("liquid enough", d["reasons"][0])
        self.assertNotIn(FAKE_KEY, json.dumps(d))   # key never in output
    def test_reviewer_uses_nemotron_and_can_sell_high_rubric(self):
        calls = []
        dec = [{"token": MINT, "action": "sell", "sell_pct_of_position": 50,
                "reasoning": "taking half off", "risks": []}]
        d = ReviewerAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40),
            opener=ai_opener(dec, calls))[MINT]     # rubric 78, AI sells anyway
        self.assertEqual(json.loads(calls[0].data)["model"],
                         "nvidia/nemotron-3.5-super-vl:free")
        self.assertEqual(d["action"], "sell")
        self.assertEqual(d["sell_pct_of_position"], 50)
    def test_one_call_batches_all_tokens(self):
        calls = []
        mint2 = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        items = [(MINT, "TEST", snap()), (mint2, "TEST2", low_snap())]
        budget = DailyBudget(40)
        out = AnalystAdapter().decide_autonomous(
            items, PORTFOLIO, budget=budget,
            opener=ai_opener(buy_decision() + buy_decision(token=mint2), calls))
        self.assertEqual(len(calls), 1)             # batched, not per-token
        self.assertEqual(budget.used, 1)
        self.assertEqual(set(out), {MINT, mint2})
    def test_invalid_missing_and_clamped_decisions_hold_or_clamp(self):
        dec = [{"token": MINT, "action": "yolo", "size_pct_of_cash": 500,
                "reasoning": "?", "risks": []},
               {"token": "unknown-mint", "action": "buy", "size_pct_of_cash": 10}]
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40),
            opener=ai_opener(dec))[MINT]
        self.assertEqual(d["action"], "hold")       # invalid action -> hold
        d2 = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40),
            opener=ai_opener([]))[MINT]
        self.assertEqual(d2["action"], "hold")      # missing decision -> hold
        d3 = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40),
            opener=ai_opener(buy_decision(size=500)))[MINT]
        self.assertEqual(d3["size_pct_of_cash"], 100)  # clamped to cash
    def test_no_key_mock_fallback_labeled_rubric(self):
        with patch.dict(os.environ, {}, clear=True):
            calls = []
            hi = AnalystAdapter().decide_autonomous(
                [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40),
                opener=ai_opener(buy_decision(), calls))[MINT]
            lo = AnalystAdapter().decide_autonomous(
                [(MINT, "TEST", low_snap())], PORTFOLIO, budget=DailyBudget(40),
                opener=ai_opener(buy_decision(), calls))[MINT]
        self.assertEqual(calls, [])                 # no AI call without key
        self.assertEqual(hi["action"], "buy"); self.assertEqual(hi["score"], 85)
        self.assertEqual(hi["size_pct_of_cash"], 20)
        self.assertIn("MOCK fallback (no OPENROUTER_API_KEY in env)", hi["mode"])
        self.assertIn("not AI autonomous", hi["mode"])
        self.assertEqual(lo["action"], "sell")      # mock rubric exit mapping
    def test_budget_exhausted_holds_no_rubric_trade(self):
        budget = DailyBudget(1)
        calls = []
        AnalystAdapter().decide_autonomous([(MINT, "TEST", snap())], PORTFOLIO,
                                           budget=budget,
                                           opener=ai_opener(buy_decision(), calls))
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget,
            opener=ai_opener(buy_decision(), calls))[MINT]
        self.assertEqual(len(calls), 1)
        self.assertEqual(d["action"], "hold")       # rubric 85 but NO fallback buy
        self.assertIn("budget exhausted 1/1", d["mode"])
        self.assertEqual(DailyBudget().limit, 40)   # production default
    def test_budget_resets_next_utc_day(self):
        b = DailyBudget(1, {"date": "2026-12-26", "used": 1})
        self.assertFalse(b.try_consume(datetime(2026, 12, 26, 23, tzinfo=timezone.utc)))
        self.assertTrue(b.try_consume(datetime(2026, 12, 27, 0, 1, tzinfo=timezone.utc)))
        self.assertEqual(b.to_dict(), {"date": "2026-12-27", "used": 1, "limit": 1})
    def test_api_failure_and_bad_json_hold_labeled(self):
        def boom(req, timeout=None): raise OSError("down")
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40), opener=boom)[MINT]
        self.assertEqual(d["action"], "hold")
        self.assertIn("MOCK fallback (OpenRouter failed: OSError)", d["mode"])
        def junk(req, timeout=None):
            return FakeResp(json.dumps({"choices": [{"message": {"content": "no json"}}]}).encode())
        d2 = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(40), opener=junk)[MINT]
        self.assertEqual(d2["action"], "hold"); self.assertIn("MOCK fallback", d2["mode"])
    def test_ledger_sized_add_and_partial_sell(self):
        led = PaperLedger("GLM 5.3 analyst")
        s = snap()
        self.assertTrue(led.enter(s, "t1", notional_usd=10, allow_add=True,
                                  reason="ai", size_pct_of_cash=10))
        self.assertTrue(led.enter(snap(price=2.0), "t2", notional_usd=10,
                                  allow_add=True, reason="ai adds"))
        self.assertAlmostEqual(led.positions[MINT]["cost"], 20.0)
        self.assertGreater(led.positions[MINT]["entry_price"], 1.0)  # weighted avg
        self.assertFalse(PaperLedger("Astra analyst").enter(s, "t", notional_usd=0.5))
        self.assertTrue(led.exit(snap(price=2.0), "t3", "AI autonomous sell",
                                 fraction=0.5, reason="half off"))
        self.assertIn(MINT, led.positions)          # partial: still holding half
        self.assertAlmostEqual(led.positions[MINT]["cost"], 10.0)
        sell = led.trades[-1]
        self.assertEqual(sell["sell_pct_of_position"], 50.0)
        self.assertIn("pnl_usd", sell)

class TestFourModelCycle(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY}); p.start(); self.addCleanup(p.stop)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.cfg = {"public_address": "", "rpc_url": "http://x", "watch_tokens": [MINT],
                    "ai_daily_budget": 40, "ai_autonomous_interval_minutes": 0}
    def cycle(self, opener, s=None, now_dt=None):
        return paper_live.run_cycle(cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=lambda mint, opener=None: s or snap(),
            enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=lambda opener=None: [], ai_opener=opener, now_dt=now_dt)
    def test_ai_decides_independently_of_rubric_models(self):
        calls = []
        def dec(model):
            if "glm" in model: return buy_decision(size=10)
            return [{"token": MINT, "action": "hold", "reasoning": "not for me", "risks": []}]
        e = self.cycle(ai_opener(dec, calls))
        self.assertEqual(len(calls), 2)  # one batched call per AI model
        self.assertEqual(set(e["ledgers"]), {"Astra analyst", "Grok reviewer",
                                             "GLM 5.3 analyst", "Nemotron reviewer"})
        by_model = {a["model"]: a for a in e["actions"]}
        self.assertEqual(set(by_model), {"Astra analyst", "Grok reviewer", "GLM 5.3 analyst"})
        self.assertEqual(by_model["GLM 5.3 analyst"]["notional_usd"], 10.0)   # AI size
        self.assertEqual(by_model["Astra analyst"]["notional_usd"], 20.0)     # rubric 20%
        self.assertIn("liquid enough", by_model["GLM 5.3 analyst"]["decision_reason"])
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ai_budget"]["used"], 2)
        self.assertNotIn(FAKE_KEY, self.state.read_text())
        self.assertNotIn(FAKE_KEY, self.log.read_text())
    def test_ai_buys_token_rubric_rejects(self):
        e = self.cycle(ai_opener(buy_decision(size=15)), s=low_snap())
        self.assertEqual({a["model"] for a in e["actions"]},
                         {"GLM 5.3 analyst", "Nemotron reviewer"})  # no rubric gate
        self.assertTrue(all(a["notional_usd"] == 15.0 for a in e["actions"]))
    def test_ai_partial_sell_while_rubric_holds(self):
        self.cycle(ai_opener(buy_decision(size=20)))
        dec = [{"token": MINT, "action": "sell", "sell_pct_of_position": 50,
                "reasoning": "trim", "risks": []}]
        e = self.cycle(ai_opener(dec), s=snap(price=1.2))  # rubric still 85/78
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual({a["model"] for a in sells},
                         {"GLM 5.3 analyst", "Nemotron reviewer"})
        self.assertTrue(all(a["sell_pct_of_position"] == 50.0 for a in sells))
        st = json.loads(self.state.read_text())
        self.assertIn(MINT, st["ledgers"]["GLM 5.3 analyst"]["positions"])  # half left
        self.assertIn(MINT, st["ledgers"]["Astra analyst"]["positions"])    # untouched
    def test_tp_safety_overrides_ai_and_no_same_cycle_rebuy(self):
        self.cycle(ai_opener(buy_decision(size=20)))
        e = self.cycle(ai_opener(buy_decision(size=20)), s=snap(price=1.50))  # +50% TP
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual(len(e["actions"]), 4)      # TP closes all, AI buy skipped
        self.assertTrue(all("take-profit" in a["exit_reason"] for a in sells))
        modes = {a["model"]: a for a in e["rows"][0]["assessments"]}
        self.assertIn("no same-cycle re-buy", modes["GLM 5.3 analyst"]["execution"])
    def test_interval_pacing_holds_between_rounds(self):
        self.cfg["ai_autonomous_interval_minutes"] = 90
        calls = []
        t0 = datetime.now(timezone.utc)
        self.cycle(ai_opener(buy_decision(size=20), calls), now_dt=t0)
        self.assertEqual(len(calls), 2)
        dec = [{"token": MINT, "action": "sell", "sell_pct_of_position": 100,
                "reasoning": "exit now", "risks": []}]
        e = self.cycle(ai_opener(dec, calls), s=snap(price=1.1),
                       now_dt=t0 + timedelta(minutes=5))
        self.assertEqual(len(calls), 2)             # no new AI call inside interval
        self.assertEqual(e["actions"], [])          # AI holds; rubric holds too
        modes = {a["model"]: a["mode"] for a in e["rows"][0]["assessments"]}
        self.assertIn("between decision rounds", modes["GLM 5.3 analyst"])
        s3 = snap(price=1.1); s3.timestamp = (t0 + timedelta(minutes=91)).isoformat()
        e3 = self.cycle(ai_opener(dec, calls), s=s3,
                        now_dt=t0 + timedelta(minutes=91))
        self.assertEqual(len(calls), 4)             # next round runs
        self.assertEqual({a["model"] for a in e3["actions"]},
                         {"GLM 5.3 analyst", "Nemotron reviewer"})
    def test_existing_astra_grok_ledgers_preserved_new_ai_added(self):
        old = {"simulated": True, "cycles": 26, "watch_tokens": [], "last_prices": {},
               "symbols": {}, "ledgers": {
                   "Astra analyst": {"model": "Astra analyst", "cash": 40.96, "start": 100.0,
                                     "positions": {}, "trades": [], "peak": 100.0, "max_drawdown": 0.03},
                   "Grok reviewer": {"model": "Grok reviewer", "cash": 64.0, "start": 100.0,
                                     "positions": {}, "trades": [], "peak": 101.6, "max_drawdown": 0.0}}}
        self.state.write_text(json.dumps(old))
        with patch.dict(os.environ, {}, clear=True):  # no key: labeled mock fallback
            e = self.cycle(ai_opener(buy_decision()))
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ledgers"]["Astra analyst"]["cash"], 40.96 - 8.19)
        self.assertIn("GLM 5.3 analyst", st["ledgers"])
        self.assertIn("Nemotron reviewer", st["ledgers"])
        modes = {a["model"]: a["mode"] for a in e["rows"][0]["assessments"]}
        self.assertIn("MOCK fallback (no OPENROUTER_API_KEY", modes["GLM 5.3 analyst"])

if __name__ == "__main__":
    unittest.main()
