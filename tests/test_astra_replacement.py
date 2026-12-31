"""Dec 31, 2026 (John): Astra retired -> Nano Omni AI slot; Nemotron
reasoning-cap fix; Copycat ratio/top10 recalibration."""
import io, json, sys, unittest
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from desk import (SLOT_MODEL, SLOT_NAME, Snapshot, SlotAdapter,
                  is_free_model_id, make_adapters)
from paper_live import migrate_astra_to_slot
import copycat

MINT = "So11111111111111111111111111111111111111112"
NOW = datetime(2026, 12, 31, 5, 0, tzinfo=timezone.utc)

def snap():
    return Snapshot(token=MINT, timestamp=NOW.isoformat(), price_usd=1.0,
                    liquidity_usd=200_000, volume_1h_usd=20_000, holders=0,
                    top10_holder_pct=100.0, mint_authority_revoked=True,
                    freeze_authority_revoked=True, source="test")

class TestSlot(unittest.TestCase):
    def test_free_model_not_in_chain(self):
        self.assertEqual(SLOT_MODEL, "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free")
        self.assertTrue(is_free_model_id(SLOT_MODEL))
        names = [a.name for a in make_adapters()]
        self.assertEqual(names[0], SLOT_NAME)
        self.assertNotIn("Astra analyst", names)
    def test_migration_archives_astra_fresh_100_others_intact(self):
        st = {"ledgers": {
            "Astra analyst": {"model": "Astra analyst", "cash": 22.22,
                              "positions": {MINT: {"qty": 1, "cost": 5,
                                                   "entry_price": 1}},
                              "trades": [{"pnl_usd": -13.28}]},
            "Grok reviewer": {"model": "Grok reviewer", "cash": 44.53,
                              "positions": {}, "trades": []}}}
        migrate_astra_to_slot(st)
        self.assertNotIn("Astra analyst", st["ledgers"])
        self.assertEqual(st["retired_ledgers"]["Astra analyst"]["cash"], 22.22)
        self.assertEqual(st["ledgers"][SLOT_NAME]["cash"], 100.0)
        self.assertEqual(st["ledgers"][SLOT_NAME]["positions"], {})
        self.assertEqual(st["ledgers"]["Grok reviewer"]["cash"], 44.53)
        migrate_astra_to_slot(st)  # idempotent
        self.assertEqual(st["ledgers"][SLOT_NAME]["cash"], 100.0)
    def test_reasoning_token_cap_in_payload(self):
        sent = {}
        def opener(req, timeout=None):
            sent.update(json.loads(req.data))
            body = {"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"decisions": [
                    {"token": MINT, "action": "hold",
                     "reasoning": "wait", "risks": []}]})}}]}
            return io.BytesIO(json.dumps(body).encode())
        a = SlotAdapter()
        out = a._call_autonomous([(MINT, "TEST", snap())], {}, "k",
                                 opener=opener)
        self.assertEqual(sent["model"], SLOT_MODEL)
        self.assertEqual(sent["reasoning"],
                         {"max_tokens": 256, "exclude": True})
        self.assertEqual(out[MINT]["action"], "hold")
    def test_empty_content_reasoning_field_salvaged(self):
        def opener(req, timeout=None):
            body = {"choices": [{"finish_reason": "length", "message": {
                "content": "", "reasoning": json.dumps({"decisions": [
                    {"token": MINT, "action": "buy",
                     "size_pct_of_cash": 5, "reasoning": "active",
                     "risks": []}]})}}]}
            return io.BytesIO(json.dumps(body).encode())
        out = SlotAdapter()._call_autonomous(
            [(MINT, "TEST", snap())], {}, "k", opener=opener)
        self.assertEqual(out[MINT]["action"], "buy")

class TestCopycatRecalibration(unittest.TestCase):
    def test_ratio_2_signal_now_passes(self):
        # Dec 30 evidence shape: buys $2,387 vs sells $1,125 (ratio 2.1)
        trades = []
        for i, amt in enumerate((800, 800, 787)):
            trades.append({"wallet": f"W{i}", "kind": "buy",
                           "volume_usd": amt, "price_usd": 1.0,
                           "ts": NOW.isoformat(), "anomalous": False})
        trades.append({"wallet": "S1", "kind": "sell",
                       "volume_usd": 1125, "price_usd": 1.0,
                       "ts": NOW.isoformat(), "anomalous": False})
        sig = copycat.evaluate_signal(trades, NOW, {}, 1.0)
        self.assertEqual(sig["signal"], "smart-money accumulation")
    def test_ratio_below_1_5_still_skips(self):
        trades = [{"wallet": f"W{i}", "kind": "buy", "volume_usd": 200,
                   "price_usd": 1.0, "ts": NOW.isoformat(),
                   "anomalous": False} for i in range(3)]
        trades.append({"wallet": "S1", "kind": "sell", "volume_usd": 500,
                       "price_usd": 1.0, "ts": NOW.isoformat(),
                       "anomalous": False})
        sig = copycat.evaluate_signal(trades, NOW, {}, 1.0)
        self.assertIsNone(sig["signal"])

if __name__ == "__main__":
    unittest.main()

class TestCompactOutput(unittest.TestCase):
    def test_holds_list_parsed(self):
        def opener(req, timeout=None):
            sent = json.loads(req.data)
            assert "COMPACT FORMAT" in sent["messages"][0]["content"]
            assert sent["max_tokens"] == 12000
            body = {"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"decisions": [], "holds": [MINT]})}}]}
            return io.BytesIO(json.dumps(body).encode())
        out = SlotAdapter()._call_autonomous(
            [(MINT, "TEST", snap())], {"cash_usd": 100}, "k", opener=opener)
        self.assertEqual(out[MINT]["action"], "hold")
