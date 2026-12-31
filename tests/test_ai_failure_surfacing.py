"""Dec 30, 2026: AI counter rose +2/round with zero recorded rounds and
no visible reason. Failure reason must surface (sanitized), truncated
replies must salvage, embedded errors must rotate on 429."""
import io, json, os, sys, unittest, urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
import dashboard
from desk import Snapshot, AnalystAdapter, DailyBudget

MINT = "So11111111111111111111111111111111111111112"
MINT2 = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
FAKE_KEY = "sk-or-test-not-a-real-key"
FAKE_KEY2 = "sk-or-test-second-not-a-real-key"
PORTFOLIO = {"cash_usd": 100.0, "open_positions": []}

def snap():
    return Snapshot(token=MINT, timestamp=datetime.now(timezone.utc).isoformat(),
                    price_usd=1.0, liquidity_usd=200_000, volume_1h_usd=20_000,
                    holders=0, top10_holder_pct=10.0,
                    mint_authority_revoked=True, freeze_authority_revoked=True,
                    source="test")

class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()

def content_opener(content, calls=None, finish="stop"):
    def opener(req, timeout=None):
        if calls is not None: calls.append((req, timeout))
        payload = {"choices": [{"finish_reason": finish,
                                "message": {"content": content}}]}
        return FakeResp(json.dumps(payload).encode())
    return opener

class TestFailureSurfacing(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": FAKE_KEY})
        p.start(); self.addCleanup(p.stop)
        os.environ.pop("OPENROUTER_API_KEY_2", None)

    def test_http_404_detail_surfaced_and_secret_redacted(self):
        body = json.dumps({"error": {"message":
            "model not found for key sk-or-secretvalue123"}}).encode()
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found",
                                         {}, io.BytesIO(body))
        a = AnalystAdapter()
        budget = DailyBudget(48)
        d = a.decide_autonomous([(MINT, "TEST", snap())], PORTFOLIO,
                                budget=budget, opener=opener)[MINT]
        self.assertEqual(d["action"], "hold")
        self.assertIn("HTTPError 404", d["mode"])
        self.assertEqual(budget.used, 1)  # attempt counted, honestly
        fail = a.last_failure
        self.assertEqual(fail["http_status"], 404)
        self.assertEqual(fail["key_slot"], "key1")
        self.assertIn("model not found", fail["detail"])
        self.assertNotIn("sk-or-secretvalue123", json.dumps(fail))
        self.assertNotIn(FAKE_KEY, json.dumps(fail))

    def test_truncated_reply_salvages_complete_decisions(self):
        content = ('{"decisions": [{"token": "%s", "action": "buy", '
                   '"size_pct_of_cash": 10, "confidence": 60, '
                   '"reasoning": "liquid", "risks": []}, '
                   '{"token": "%s", "action": "buy", "reasoning": "cut of'
                   % (MINT, MINT2))
        a = AnalystAdapter()
        out = a.decide_autonomous(
            [(MINT, "TEST", snap()), (MINT2, "TEST2", snap())], PORTFOLIO,
            budget=DailyBudget(48), opener=content_opener(content))
        self.assertEqual(out[MINT]["action"], "buy")
        self.assertEqual(out[MINT2]["action"], "hold")  # missing -> hold
        self.assertIn("AI autonomous", out[MINT]["mode"])
        self.assertIsNone(a.last_failure)

    def test_empty_content_failure_detail_names_finish_reason(self):
        a = AnalystAdapter()
        d = a.decide_autonomous([(MINT, "TEST", snap())], PORTFOLIO,
                                budget=DailyBudget(48),
                                opener=content_opener("", finish="length"))[MINT]
        self.assertEqual(d["action"], "hold")
        self.assertIn("empty content", a.last_failure["detail"])
        self.assertIn("finish_reason=length", a.last_failure["detail"])

    def test_embedded_429_rotates_to_second_key(self):
        os.environ["OPENROUTER_API_KEY_2"] = FAKE_KEY2
        self.addCleanup(os.environ.pop, "OPENROUTER_API_KEY_2", None)
        calls = []
        def opener(req, timeout=None):
            calls.append(req)
            if len(calls) == 1:
                return FakeResp(json.dumps(
                    {"error": {"code": 429, "message": "rate limited"}}).encode())
            payload = {"choices": [{"message": {"content": json.dumps(
                {"decisions": [{"token": MINT, "action": "hold",
                                "reasoning": "wait", "risks": []}]})}}]}
            return FakeResp(json.dumps(payload).encode())
        a = AnalystAdapter()
        budget = DailyBudget(48)
        d = a.decide_autonomous([(MINT, "TEST", snap())], PORTFOLIO,
                                budget=budget, opener=opener)[MINT]
        self.assertEqual(len(calls), 2)
        self.assertEqual(budget.used, 2)  # both attempts counted
        self.assertIn("AI autonomous", d["mode"])
        self.assertIsNone(a.last_failure)  # success clears failure

    def test_payload_low_reasoning_and_larger_token_cap(self):
        calls = []
        content = json.dumps({"decisions": [
            {"token": MINT, "action": "hold", "reasoning": "wait",
             "risks": []}]})
        AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=DailyBudget(48),
            opener=content_opener(content, calls))
        sent = json.loads(calls[0][0].data)
        self.assertGreaterEqual(sent["max_tokens"], 6000)
        self.assertEqual(sent["reasoning"], {"max_tokens": 512,
                                             "exclude": True})
        self.assertGreaterEqual(calls[0][1], 90)

    def test_dashboard_shows_stored_and_legacy_failure(self):
        st = {"ai_budget": {"used": 24, "limit": 96, "limit_per_key": 48,
                            "slots": ["key1", "key2"],
                            "used_by_key": {"key1": 12, "key2": 12}},
              "cycles": 86, "last_cycle_at": "2026-12-30T13:10:21+00:00",
              "ledgers": {},
              "ai_last_failures": {"Particle-1 analyst": {
                  "model_id": "particle-ai/particle-1:free",
                  "timestamp": "2026-12-30T13:00:00+00:00",
                  "key_slot": "key1", "error_type": "HTTPError",
                  "http_status": 404, "detail": "model not found",
                  "cooldown_until": None}},
              "ai_autonomous": {"INTELLECT-4 reviewer": {
                  "last_round_at": "2026-12-30T13:00:00+00:00",
                  "decisions": {MINT: {
                      "model_id": "prime-intellect/intellect-4:free",
                      "mode": "MOCK fallback (OpenRouter failed: "
                              "ValueError) — holding, no rubric trade",
                      "action": "hold",
                      "reasons": ["AI call failed (ValueError: bad json)"]}}}}}
        page = dashboard.paper_live_html(st)
        self.assertIn("requests attempted today", page)
        self.assertIn("Last AI attempt failed", page)
        self.assertIn("model not found", page)
        self.assertIn("bad json", page)
        self.assertIn("counter counts attempts", page)

if __name__ == "__main__":
    unittest.main()
