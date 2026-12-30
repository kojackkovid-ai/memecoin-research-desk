"""Reviewer auto-swap on repeat 429 (John, Dec 30 2026 ~4:05 PM ET:
"If INTELLECT gets 429 again, then I want you to switch it out")."""
import io, json, os, sys, tempfile, unittest, urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
import dashboard
import paper_live
from desk import (Snapshot, ReviewerAdapter, REVIEWER_FALLBACK_CHAIN,
                  is_free_model_id)

MINT = "So11111111111111111111111111111111111111112"

def snap(price=1.0):
    return Snapshot(token=MINT, timestamp=datetime.now(timezone.utc).isoformat(),
                    price_usd=price, liquidity_usd=200_000, volume_1h_usd=20_000,
                    holders=0, top10_holder_pct=10.0,
                    mint_authority_revoked=True, freeze_authority_revoked=True,
                    source="test")

class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()

def hold_payload():
    dec = [{"token": MINT, "action": "hold", "reasoning": "wait", "risks": []}]
    return FakeResp(json.dumps(
        {"choices": [{"message": {"content": json.dumps({"decisions": dec})}}]}
    ).encode())

def http429(req):
    return urllib.error.HTTPError(req.full_url, 429, "rate", {},
                                  io.BytesIO(b"upstream busy"))

class TestChain(unittest.TestCase):
    def test_chain_all_free_and_starts_intellect(self):
        self.assertEqual(REVIEWER_FALLBACK_CHAIN[0],
                         ("INTELLECT-4 reviewer",
                          "prime-intellect/intellect-4:free"))
        for _name, model in REVIEWER_FALLBACK_CHAIN:
            self.assertTrue(is_free_model_id(model), model)
        self.assertFalse(is_free_model_id("openai/gpt-5"))
        with self.assertRaises(ValueError):
            ReviewerAdapter("openai/gpt-5")

class TestAutoSwapCycle(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-one",
                                    "OPENROUTER_API_KEY_2": "k-two"})
        p.start(); self.addCleanup(p.stop)
        for v in ("OPENROUTER_API_KEY_3", "OPENROUTER_API_KEY_4", "TRADER_KEY"):
            os.environ.pop(v, None)
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.cfg = {"public_address": "", "rpc_url": "http://x",
                    "watch_tokens": [MINT], "ai_daily_budget": 48,
                    "ai_autonomous_interval_minutes": 0}
        # INTELLECT ledger with cash/position to prove carry-over
        self.state.write_text(json.dumps({
            "simulated": True, "cycles": 180, "watch_tokens": [],
            "last_prices": {}, "symbols": {},
            "ledgers": {"INTELLECT-4 reviewer": {
                "model": "INTELLECT-4 reviewer", "cash": 87.0, "start": 100.0,
                "positions": {MINT: {"qty": 10.0, "cost": 10.0,
                                     "entry_price": 1.0}},
                "trades": [], "peak": 100.0, "max_drawdown": 0.0}}}))

    def cycle(self, opener):
        return paper_live.run_cycle(
            cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=lambda mint, opener=None: snap(),
            enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=lambda opener=None: [], ai_opener=opener)

    def test_429_on_two_keys_swaps_and_retries_same_cycle(self):
        calls = []
        def opener(req, timeout=None):
            model = json.loads(req.data)["model"]; calls.append(model)
            if "intellect" in model:
                raise http429(req)
            return hold_payload()
        e = self.cycle(opener)
        st = json.loads(self.state.read_text())
        fb = st["reviewer_fallback"]
        self.assertEqual(fb["model_id"], "nvidia/nemotron-3.5-lightning:free")
        self.assertEqual(len(fb["swaps"]), 1)
        self.assertEqual(fb["swaps"][0]["slots_429"], ["key1", "key2"])
        # ledger carried over, renamed, others intact
        self.assertNotIn("INTELLECT-4 reviewer", st["ledgers"])
        led = st["ledgers"]["Nemotron 3.5 Lightning reviewer"]
        self.assertEqual(led["cash"], 87.0)
        self.assertIn(MINT, led["positions"])
        self.assertIn("Particle-1 analyst", st["ledgers"])
        # immediate retry happened on the new model, same cycle
        self.assertIn("nvidia/nemotron-3.5-lightning:free", calls)
        self.assertIn("Nemotron 3.5 Lightning reviewer",
                      st["last_ai_decisions"])
        page = dashboard.paper_live_html(st)
        self.assertIn("Reviewer auto-swapped", page)
        self.assertIn("Nemotron 3.5 Lightning", page)

    def test_one_key_429_then_success_no_swap(self):
        seen = {"intellect": 0}
        def opener(req, timeout=None):
            model = json.loads(req.data)["model"]
            if "intellect" in model:
                seen["intellect"] += 1
                if seen["intellect"] == 1:
                    raise http429(req)
            return hold_payload()
        self.cycle(opener)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["reviewer_fallback"]["model_id"],
                         "prime-intellect/intellect-4:free")
        self.assertEqual(st["reviewer_fallback"]["swaps"], [])
        self.assertIn("INTELLECT-4 reviewer", st["ledgers"])

    def test_fallback_also_429s_continues_down_chain(self):
        def opener(req, timeout=None):
            model = json.loads(req.data)["model"]
            if "intellect" in model or "nemotron-3.5-lightning" in model:
                raise http429(req)
            return hold_payload()
        self.cycle(opener)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["reviewer_fallback"]["model_id"],
                         "recursive/flint-v1.1:free")
        self.assertEqual(len(st["reviewer_fallback"]["swaps"]), 2)
        self.assertIn("Flint 1.1 reviewer", st["ledgers"])

    def test_two_consecutive_single_key_rounds_swap(self):
        os.environ.pop("OPENROUTER_API_KEY_2", None)
        def opener(req, timeout=None):
            model = json.loads(req.data)["model"]
            if "intellect" in model:
                raise http429(req)
            return hold_payload()
        self.cycle(opener)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["reviewer_fallback"]["swaps"], [])  # 1st: no swap
        self.assertEqual(
            st["reviewer_fallback"]["consecutive_429_rounds"], 1)
        # clear key cooldown so round 2 can attempt on the same key
        st["ai_budget"]["cooldown_until"] = {}
        self.state.write_text(json.dumps(st))
        self.cycle(opener)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["reviewer_fallback"]["model_id"],
                         "nvidia/nemotron-3.5-lightning:free")

if __name__ == "__main__":
    unittest.main()
