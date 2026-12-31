import io, json, os, sys, tempfile, unittest, urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
import dashboard
import paper_live
from desk import (Snapshot, AnalystAdapter, ReviewerAdapter, DailyBudget,
                  PaperLedger, ANALYST_MODEL, REVIEWER_MODEL, OPENROUTER_URL)

MINT = "So11111111111111111111111111111111111111112"
FAKE_KEY = "sk-or-test-not-a-real-key"
FAKE_KEY2 = "sk-or-test-second-not-a-real-key"
PORTFOLIO = {"model": "Particle-1 analyst", "cash_usd": 80.0, "equity_usd": 97.5,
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
        os.environ.pop("OPENROUTER_API_KEY_2", None)  # rotation tests opt in explicitly
    def test_model_ids(self):
        self.assertEqual(ANALYST_MODEL, "particle-ai/particle-1:free")
        self.assertEqual(REVIEWER_MODEL, "prime-intellect/intellect-4:free")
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
        self.assertEqual(sent["model"], "particle-ai/particle-1:free")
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
                         "prime-intellect/intellect-4:free")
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
        self.assertEqual(DailyBudget().limit, 48)   # production default
    def test_budget_resets_next_utc_day(self):
        b = DailyBudget(1, {"version": 2, "date": "2026-12-26",
                            "used_by_key": {"key1": 1}, "slots": ["key1"]})
        self.assertFalse(b.try_consume(datetime(2026, 12, 26, 23, tzinfo=timezone.utc)))
        self.assertTrue(b.try_consume(datetime(2026, 12, 27, 0, 1, tzinfo=timezone.utc)))
        self.assertEqual(b.to_dict(datetime(2026, 12, 27, 1, tzinfo=timezone.utc)),
                         {"version": 2, "date": "2026-12-27", "used": 1,
                          "limit": 1, "limit_per_key": 1, "slots": ["key1"],
                          "used_by_key": {"key1": 1, "key2": 0,
                                          "key3": 0, "key4": 0},
                          "cooldown_until": {}})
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
        led = PaperLedger("Particle-1 analyst")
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

class TestKeyRotation(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY,
                                    "OPENROUTER_API_KEY_2": FAKE_KEY2})
        p.start(); self.addCleanup(p.stop)
    def auths(self, calls):
        return [c.headers["Authorization"] for c in calls]
    def test_key1_used_first_key2_untouched(self):
        calls = []
        budget = DailyBudget(48)
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget,
            opener=ai_opener(buy_decision(), calls))[MINT]
        self.assertEqual(self.auths(calls), [f"Bearer {FAKE_KEY}"])
        self.assertIn("key1", d["mode"])
        self.assertEqual((budget.used_by_key["key1"], budget.used_by_key["key2"]), (1, 0))
        self.assertEqual(budget.limit, 96)          # 48/key x 2 keys
        self.assertEqual(budget.remaining(), 95)
        self.assertNotIn(FAKE_KEY, json.dumps(d))
        self.assertNotIn(FAKE_KEY2, json.dumps(budget.to_dict()))
    def test_rotates_to_key2_when_key1_budget_spent(self):
        calls = []
        budget = DailyBudget(2)                     # 2/key, 4 total
        for _ in range(3):
            d = AnalystAdapter().decide_autonomous(
                [(MINT, "TEST", snap())], PORTFOLIO, budget=budget,
                opener=ai_opener(buy_decision(), calls))[MINT]
        # least-used rotation alternates keys instead of draining key1
        self.assertEqual(self.auths(calls), [f"Bearer {FAKE_KEY}",
                                              f"Bearer {FAKE_KEY2}",
                                              f"Bearer {FAKE_KEY}"])
        self.assertIn("key1", d["mode"])
        self.assertEqual((budget.used_by_key["key1"], budget.used_by_key["key2"]), (2, 1))
        self.assertEqual((budget.used, budget.limit), (3, 4))
    def test_rotates_to_key2_on_transient_429_and_cools_key1_down(self):
        calls = []
        def opener(req, timeout=None):
            calls.append(req)
            if req.headers["Authorization"] == f"Bearer {FAKE_KEY}":
                raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, None)
            return ai_opener(buy_decision())(req, timeout=timeout)
        budget = DailyBudget(48)
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget, opener=opener)[MINT]
        self.assertEqual(d["action"], "buy")        # key2 saved the round
        self.assertIn("key2", d["mode"])
        self.assertEqual(self.auths(calls),
                         [f"Bearer {FAKE_KEY}", f"Bearer {FAKE_KEY2}"])
        # transient 429 (no daily-cap body): key1 benched in cooldown,
        # NOT exhausted for the day
        self.assertEqual((budget.used_by_key["key1"], budget.used_by_key["key2"]), (1, 1))
        self.assertTrue(budget.in_cooldown("key1"))
        # next round goes straight to key2, no wasted key1 call
        calls.clear()
        AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget,
            opener=ai_opener(buy_decision(), calls))
        self.assertEqual(self.auths(calls), [f"Bearer {FAKE_KEY2}"])
    def test_all_keys_429_or_budget_spent_holds(self):
        def always429(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, None)
        budget = DailyBudget(48)
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget, opener=always429)[MINT]
        self.assertEqual(d["action"], "hold")
        self.assertIn("429 on all keys", d["mode"])
        # transient 429s: attempts counted, keys cooled down, NOT 48/48
        self.assertEqual((budget.used_by_key["key1"], budget.used_by_key["key2"]), (1, 1))
        calls = []
        d2 = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget,
            opener=ai_opener(buy_decision(), calls))[MINT]
        self.assertEqual(calls, [])                 # no call while cooled down
        self.assertEqual(d2["action"], "hold")
        self.assertIn("429 cooldown", d2["mode"])
    def test_legacy_state_loads_as_key1_and_resets_per_key(self):
        # pre-v2 state was inflated by old 429 marking: one-time unstick
        today = datetime.now(timezone.utc).date().isoformat()
        b = DailyBudget(48, {"date": today, "used": 48, "limit": 48,
                             "slots": ["key1", "key2"]})
        self.assertEqual((b.used_by_key["key1"], b.used_by_key["key2"]), (0, 0))
        self.assertEqual(b.slots, ["key1", "key2"])  # slots preserved
        self.assertEqual(b.acquire(slots=["key1", "key2"]), "key1")
        b2 = DailyBudget(48, b.to_dict())            # v2 state round-trips
        self.assertEqual((b2.used_by_key["key1"], b2.used_by_key["key2"]), (1, 0))
        nxt = datetime.now(timezone.utc) + timedelta(days=1)
        self.assertEqual(b2.remaining(nxt, ["key1", "key2"]), 96)  # UTC reset

    def test_cycle_with_both_keys_reports_96_budget_no_key_leak(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        state, log = Path(tmp.name) / "state.json", Path(tmp.name) / "log.jsonl"
        cfg = {"public_address": "", "rpc_url": "http://x", "watch_tokens": [MINT],
               "ai_daily_budget": 48, "ai_autonomous_interval_minutes": 0}
        calls = []
        e = paper_live.run_cycle(cfg=cfg, state_path=state, log_path=log,
            fetch=lambda mint, opener=None: snap(),
            enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=lambda opener=None: [],
            ai_opener=ai_opener(buy_decision(size=10), calls))
        # least-used rotation: GLM on key1, Nemotron on key2
        self.assertEqual(self.auths(calls),
                         [f"Bearer {FAKE_KEY}", f"Bearer {FAKE_KEY2}", f"Bearer {FAKE_KEY}"])  # 3 AI models, least-used rotation
        self.assertEqual(e["ai_budget"]["limit"], 96)
        self.assertEqual((e["ai_budget"]["used_by_key"]["key1"],
                          e["ai_budget"]["used_by_key"]["key2"]), (2, 1))
        self.assertEqual(e["ai_autonomous"]["key_slots"], ["key1", "key2"])
        for text in (state.read_text(), log.read_text()):
            self.assertNotIn(FAKE_KEY, text); self.assertNotIn(FAKE_KEY2, text)

class TestFourModelCycle(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY}); p.start(); self.addCleanup(p.stop)
        os.environ.pop("OPENROUTER_API_KEY_2", None)  # rotation tests opt in explicitly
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
            if "particle" in model: return buy_decision(size=10)
            return [{"token": MINT, "action": "hold", "reasoning": "not for me", "risks": []}]
        e = self.cycle(ai_opener(dec, calls))
        self.assertEqual(len(calls), 3)  # one batched call per AI model
        self.assertEqual(set(e["ledgers"]), {"Nano Omni analyst", "Grok reviewer",
                                             "Particle-1 analyst", "INTELLECT-4 reviewer"})
        by_model = {a["model"]: a for a in e["actions"]}
        self.assertEqual(set(by_model), {"Grok reviewer", "Particle-1 analyst"})
        self.assertEqual(by_model["Particle-1 analyst"]["notional_usd"], 10.0)   # AI size
        self.assertEqual(by_model["Grok reviewer"]["notional_usd"], 20.0)     # rubric 20%
        self.assertIn("liquid enough", by_model["Particle-1 analyst"]["decision_reason"])
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ai_budget"]["used"], 3)
        self.assertNotIn(FAKE_KEY, self.state.read_text())
        self.assertNotIn(FAKE_KEY, self.log.read_text())
    def test_last_ai_decisions_persisted_and_rendered(self):
        def dec(model):
            if "particle" in model:
                return buy_decision(size=10, reasoning="liquidity supports a <small> test")
            return [{"token": MINT, "action": "hold",
                     "reasoning": "holders unknown, waiting", "risks": ["concentration"]}]
        t0 = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
        s = snap(); s.token = "TEST"; s.timestamp = t0.isoformat()
        self.cycle(ai_opener(dec), s=s, now_dt=t0)
        st = json.loads(self.state.read_text())
        glm = st["last_ai_decisions"]["Particle-1 analyst"]
        nem = st["last_ai_decisions"]["INTELLECT-4 reviewer"]
        self.assertEqual(glm["timestamp"], t0.isoformat())
        self.assertEqual(glm["summary"], "buy 1 · sell 0 · hold 0")
        self.assertEqual(glm["decisions"][0]["action"], "buy")
        self.assertEqual(glm["decisions"][0]["symbol"], "TEST")
        self.assertIn("liquidity supports", glm["decisions"][0]["reasoning"])
        self.assertEqual(nem["decisions"][0]["action"], "hold")
        self.assertIn("holders unknown", nem["decisions"][0]["reasoning"])
        page = dashboard.paper_live_html(st)
        self.assertIn("Last AI decisions", page)
        self.assertIn(t0.isoformat(), page)
        self.assertIn("BUY", page); self.assertIn("HOLD", page)
        self.assertIn("liquidity supports a &lt;small&gt; test", page)
        self.assertIn("holders unknown, waiting", page)
        self.assertNotIn("<small> test", page)  # reasoning is HTML-escaped
    def test_between_round_hold_does_not_overwrite_last_ai_reasoning(self):
        self.cfg["ai_autonomous_interval_minutes"] = 90
        t0 = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
        s = snap(); s.timestamp = t0.isoformat()
        self.cycle(ai_opener(buy_decision(reasoning="first real reasoning")),
                   s=s, now_dt=t0)
        s2 = snap(price=1.1); s2.timestamp = (t0 + timedelta(minutes=5)).isoformat()
        self.cycle(ai_opener(buy_decision(reasoning="must not appear")),
                   s=s2, now_dt=t0 + timedelta(minutes=5))
        st = json.loads(self.state.read_text())
        for name in ("Particle-1 analyst", "INTELLECT-4 reviewer"):
            rec = st["last_ai_decisions"][name]
            self.assertEqual(rec["timestamp"], t0.isoformat())
            self.assertIn("first real reasoning", rec["decisions"][0]["reasoning"])
        self.assertNotIn("must not appear", dashboard.paper_live_html(st))
    def test_dashboard_renders_legacy_ai_autonomous_reasoning(self):
        st = {"cycles": 20, "symbols": {MINT: "TEST"}, "ledgers": {},
              "ai_autonomous": {
                  "Particle-1 analyst": {
                      "last_round_at": "2026-12-27T02:30:00+00:00",
                      "decisions": {MINT: {
                          "model_id": ANALYST_MODEL, "action": "hold",
                          "mode": "AI autonomous (particle-ai/particle-1:free via OpenRouter free, key1)",
                          "reasons": ["legacy hold reasoning"],
                          "missing_or_risk": ["holders unknown"]}}},
                  "INTELLECT-4 reviewer": {
                      "last_round_at": "2026-12-27T02:30:00+00:00",
                      "decisions": {MINT: {
                          "model_id": REVIEWER_MODEL, "action": "hold",
                          "mode": "AI autonomous (prime-intellect/intellect-4:free via OpenRouter free, key1)",
                          "reasons": ["legacy nemotron reasoning"],
                          "missing_or_risk": []}}}}}
        page = dashboard.paper_live_html(st)
        self.assertIn("2026-12-27T02:30:00+00:00", page)
        self.assertIn("legacy hold reasoning", page)
        self.assertIn("legacy nemotron reasoning", page)
    def test_ai_buys_token_rubric_rejects(self):
        e = self.cycle(ai_opener(buy_decision(size=15)), s=low_snap())
        self.assertEqual({a["model"] for a in e["actions"]},
                         {"Nano Omni analyst", "Particle-1 analyst", "INTELLECT-4 reviewer"})  # no rubric gate
        self.assertTrue(all(a["notional_usd"] == 15.0 for a in e["actions"]))
    def test_ai_partial_sell_while_rubric_holds(self):
        self.cycle(ai_opener(buy_decision(size=20)))
        dec = [{"token": MINT, "action": "sell", "sell_pct_of_position": 50,
                "reasoning": "trim", "risks": []}]
        e = self.cycle(ai_opener(dec), s=snap(price=1.2))  # rubric still 85/78
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual({a["model"] for a in sells},
                         {"Nano Omni analyst", "Particle-1 analyst", "INTELLECT-4 reviewer"})
        self.assertTrue(all(a["sell_pct_of_position"] == 50.0 for a in sells))
        st = json.loads(self.state.read_text())
        self.assertIn(MINT, st["ledgers"]["Particle-1 analyst"]["positions"])  # half left
        self.assertIn(MINT, st["ledgers"]["Grok reviewer"]["positions"])    # untouched
    def test_tp_safety_overrides_ai_and_no_same_cycle_rebuy(self):
        self.cycle(ai_opener(buy_decision(size=20)))
        e = self.cycle(ai_opener(buy_decision(size=20)), s=snap(price=1.50))  # +50% TP
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual(len(e["actions"]), 4)      # TP closes all, AI buy skipped
        self.assertTrue(all("take-profit" in a["exit_reason"] for a in sells))
        modes = {a["model"]: a for a in e["rows"][0]["assessments"]}
        self.assertIn("no same-cycle re-buy", modes["Particle-1 analyst"]["execution"])
    def test_interval_pacing_holds_between_rounds(self):
        self.cfg["ai_autonomous_interval_minutes"] = 90
        calls = []
        t0 = datetime.now(timezone.utc)
        self.cycle(ai_opener(buy_decision(size=20), calls), now_dt=t0)
        self.assertEqual(len(calls), 3)
        dec = [{"token": MINT, "action": "sell", "sell_pct_of_position": 100,
                "reasoning": "exit now", "risks": []}]
        e = self.cycle(ai_opener(dec, calls), s=snap(price=1.1),
                       now_dt=t0 + timedelta(minutes=5))
        self.assertEqual(len(calls), 3)             # no new AI call inside interval
        self.assertEqual(e["actions"], [])          # AI holds; rubric holds too
        modes = {a["model"]: a["mode"] for a in e["rows"][0]["assessments"]}
        self.assertIn("between decision rounds", modes["Particle-1 analyst"])
        s3 = snap(price=1.1); s3.timestamp = (t0 + timedelta(minutes=91)).isoformat()
        e3 = self.cycle(ai_opener(dec, calls), s=s3,
                        now_dt=t0 + timedelta(minutes=91))
        self.assertEqual(len(calls), 6)             # next round runs
        self.assertEqual({a["model"] for a in e3["actions"]},
                         {"Nano Omni analyst", "Particle-1 analyst", "INTELLECT-4 reviewer"})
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
        self.assertEqual(st["retired_ledgers"]["Astra analyst"]["cash"], 40.96)  # archived intact
        self.assertNotIn("Astra analyst", st["ledgers"])
        self.assertEqual(st["ledgers"]["Nano Omni analyst"]["cash"], 100.0 - 20.0)  # fresh $100, mock buy 20%
        self.assertIn("Particle-1 analyst", st["ledgers"])
        self.assertIn("INTELLECT-4 reviewer", st["ledgers"])
        modes = {a["model"]: a["mode"] for a in e["rows"][0]["assessments"]}
        self.assertIn("MOCK fallback (no OPENROUTER_API_KEY", modes["Particle-1 analyst"])

if __name__ == "__main__":
    unittest.main()
