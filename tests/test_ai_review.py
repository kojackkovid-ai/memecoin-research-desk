import io, json, os, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
import paper_live
from desk import (Snapshot, AnalystAdapter, ReviewerAdapter, DailyBudget,
                  ANALYST_MODEL, REVIEWER_MODEL, OPENROUTER_URL)

MINT = "So11111111111111111111111111111111111111112"
FAKE_KEY = "sk-or-test-not-a-real-key"

def snap(liq=200_000, vol=20_000, top10=10.0):
    # rubric: 25+20+0+15+12+13 = 85 analyst, 78 reviewer
    return Snapshot(token=MINT, timestamp=datetime.now(timezone.utc).isoformat(),
                    price_usd=1.0, liquidity_usd=liq, volume_1h_usd=vol, holders=0,
                    top10_holder_pct=top10, mint_authority_revoked=True,
                    freeze_authority_revoked=True, source="test")

class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()

def ai_opener(score=80, calls=None):
    def opener(req, timeout=None):
        if calls is not None: calls.append(req)
        body = {"choices": [{"message": {"content": json.dumps(
            {"score": score, "reasons": ["liquid"], "missing_or_risk": ["holders unknown"]})}}]}
        return FakeResp(json.dumps(body).encode())
    return opener

class TestAIReview(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY}); p.start(); self.addCleanup(p.stop)
    def test_model_ids(self):
        self.assertEqual(ANALYST_MODEL, "z-ai/glm-5.3:free")
        self.assertEqual(REVIEWER_MODEL, "nvidia/nemotron-3.5-super-vl:free")
    def test_candidate_calls_openrouter_with_env_key(self):
        calls = []
        a = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                    opener=ai_opener(80, calls))
        self.assertEqual(len(calls), 1)
        req = calls[0]
        self.assertEqual(req.full_url, OPENROUTER_URL)
        self.assertEqual(req.headers["Authorization"], f"Bearer {FAKE_KEY}")
        self.assertEqual(json.loads(req.data)["model"], "z-ai/glm-5.3:free")
        self.assertEqual(a["score"], 80); self.assertEqual(a["rubric_score"], 85)
        self.assertIn("AI (", a["mode"]); self.assertEqual(a["decision"], "paper-enter")
        self.assertNotIn(FAKE_KEY, json.dumps(a))  # key never in output
    def test_reviewer_uses_nemotron(self):
        calls = []
        ReviewerAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                 opener=ai_opener(70, calls))
        self.assertEqual(json.loads(calls[0].data)["model"], "nvidia/nemotron-3.5-super-vl:free")
    def test_no_ai_below_entry_or_when_holding_or_rubric_only(self):
        calls = []
        low = snap(liq=1_000, vol=0, top10=100)  # rubric 25 -> not a candidate
        a = AnalystAdapter().assess(low, ai_review=True, budget=DailyBudget(40), opener=ai_opener(calls=calls))
        b = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                    opener=ai_opener(calls=calls), holding=True)
        c = AnalystAdapter().assess(snap(), ai_review=False, opener=ai_opener(calls=calls))
        self.assertEqual(calls, [])
        self.assertIn("MOCK", a["mode"]); self.assertIn("MOCK", b["mode"]); self.assertIn("MOCK", c["mode"])
    def test_ai_veto_blocks_entry(self):
        a = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                    opener=ai_opener(30))
        self.assertEqual(a["score"], 30); self.assertEqual(a["decision"], "paper-exit/watch")
    def test_no_key_mock_fallback_labeled(self):
        with patch.dict(os.environ, {}, clear=True):
            calls = []
            a = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                        opener=ai_opener(calls=calls))
        self.assertEqual(calls, []); self.assertEqual(a["score"], 85)
        self.assertEqual(a["mode"], "MOCK (no OPENROUTER_API_KEY in env)")
    def test_budget_guard_40_and_exhaustion_fallback(self):
        budget = DailyBudget(2)  # same guard, small limit for the test
        calls = []
        for _ in range(2):
            AnalystAdapter().assess(snap(), ai_review=True, budget=budget, opener=ai_opener(calls=calls))
        a = AnalystAdapter().assess(snap(), ai_review=True, budget=budget, opener=ai_opener(calls=calls))
        self.assertEqual(len(calls), 2)
        self.assertIn("budget exhausted 2/2", a["mode"]); self.assertEqual(a["score"], 85)
        self.assertEqual(DailyBudget().limit, 40)  # production default
    def test_budget_resets_next_utc_day(self):
        b = DailyBudget(1, {"date": "2026-12-26", "used": 1})
        self.assertFalse(b.try_consume(datetime(2026, 12, 26, 23, tzinfo=timezone.utc)))
        self.assertTrue(b.try_consume(datetime(2026, 12, 27, 0, 1, tzinfo=timezone.utc)))
        self.assertEqual(b.to_dict(), {"date": "2026-12-27", "used": 1, "limit": 1})
    def test_api_failure_and_bad_json_fallback(self):
        def boom(req, timeout=None): raise OSError("down")
        a = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40), opener=boom)
        self.assertIn("MOCK fallback (OpenRouter failed: OSError)", a["mode"])
        def junk(req, timeout=None):
            return FakeResp(json.dumps({"choices": [{"message": {"content": "no json"}}]}).encode())
        b = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40), opener=junk)
        self.assertIn("MOCK fallback", b["mode"]); self.assertEqual(b["score"], 85)
    def test_cached_verdict_reused_in_cooldown(self):
        cache, calls = {}, []
        now = datetime.now(timezone.utc)
        a = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                    opener=ai_opener(30, calls), cache=cache, now=now)
        b = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                    opener=ai_opener(99, calls), cache=cache,
                                    now=now + timedelta(hours=1))
        self.assertEqual(len(calls), 1)          # veto cached, no re-call, no mock re-buy
        self.assertEqual(b["score"], 30); self.assertIn("AI cached", b["mode"])
        c = AnalystAdapter().assess(snap(), ai_review=True, budget=DailyBudget(40),
                                    opener=ai_opener(99, calls), cache=cache,
                                    now=now + timedelta(hours=7))
        self.assertEqual(len(calls), 2); self.assertEqual(c["score"], 99)

class TestFourModelCycle(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY}); p.start(); self.addCleanup(p.stop)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.cfg = {"public_address": "", "rpc_url": "http://x", "watch_tokens": [MINT],
                    "ai_daily_budget": 40}
    def cycle(self, opener):
        return paper_live.run_cycle(cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=lambda mint, opener=None: snap(),
            enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=lambda opener=None: [], ai_opener=opener)
    def test_four_ledgers_ai_budget_persisted(self):
        calls = []
        e = self.cycle(ai_opener(80, calls))
        self.assertEqual(len(calls), 2)  # GLM + Nemotron only; mocks spend nothing
        self.assertEqual(set(e["ledgers"]), {"Astra analyst", "Grok reviewer",
                                             "GLM 5.3 analyst", "Nemotron reviewer"})
        self.assertEqual(len(e["actions"]), 4)  # all enter: rubric 85/78, AI 80
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ai_budget"]["used"], 2)
        self.assertEqual(st["ai_budget"]["limit"], 40)
        for led in st["ledgers"].values():
            self.assertEqual(led["start"], 100.0)
        self.assertNotIn(FAKE_KEY, self.state.read_text())
        self.assertNotIn(FAKE_KEY, self.log.read_text())
        # cycle 2: all holding -> zero AI calls
        e2 = self.cycle(ai_opener(80, calls))
        self.assertEqual(len(calls), 2); self.assertEqual(e2["actions"], [])
    def test_existing_astra_grok_ledgers_preserved_new_ai_added(self):
        # seed a pre-AI state file with only Astra/Grok and real balances
        old = {"simulated": True, "cycles": 26, "watch_tokens": [], "last_prices": {},
               "symbols": {}, "ledgers": {
                   "Astra analyst": {"model": "Astra analyst", "cash": 40.96, "start": 100.0,
                                     "positions": {}, "trades": [], "peak": 100.0, "max_drawdown": 0.03},
                   "Grok reviewer": {"model": "Grok reviewer", "cash": 64.0, "start": 100.0,
                                     "positions": {}, "trades": [], "peak": 101.6, "max_drawdown": 0.0}}}
        self.state.write_text(json.dumps(old))
        with patch.dict(os.environ, {}, clear=True):  # no key yet: mock fallback
            e = self.cycle(ai_opener(80))
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ledgers"]["Astra analyst"]["cash"], 40.96 - 8.19)  # 20% entry, preserved base
        self.assertIn("GLM 5.3 analyst", st["ledgers"])
        self.assertIn("Nemotron reviewer", st["ledgers"])
        modes = {a["model"]: a["mode"] for a in e["rows"][0]["assessments"]}
        self.assertIn("no OPENROUTER_API_KEY", modes["GLM 5.3 analyst"])

if __name__ == "__main__":
    unittest.main()
