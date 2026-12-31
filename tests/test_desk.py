import sys, unittest
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from desk import Snapshot, rubric, AstraAdapter, GrokAdapter, PaperLedger, run_replay, decision_for, ENTRY_SCORE, EXIT_SCORE

def snap(**kw):
    base = dict(token="SIM-X", timestamp="2026-12-26T10:00:00Z", price_usd=0.001,
                liquidity_usd=150000, volume_1h_usd=30000, holders=2400,
                top10_holder_pct=18, mint_authority_revoked=True, freeze_authority_revoked=True)
    base.update(kw); return Snapshot(**base)

class TestDesk(unittest.TestCase):
    def test_rubric_bounds(self):
        score, reasons, missing = rubric(snap())
        self.assertTrue(0 <= score <= 100); self.assertGreaterEqual(score, ENTRY_SCORE)
        bad, _, miss = rubric(snap(liquidity_usd=100, holders=10, top10_holder_pct=90,
                                   mint_authority_revoked=False, freeze_authority_revoked=False))
        self.assertLess(bad, EXIT_SCORE); self.assertTrue(miss)
    def test_thresholds_45_entry_40_exit(self):
        self.assertEqual((ENTRY_SCORE, EXIT_SCORE), (45, 40))
        self.assertEqual(decision_for(45), "paper-enter")
        self.assertEqual(decision_for(44), "watch")
        self.assertEqual(decision_for(44), "watch")
        self.assertEqual(decision_for(40), "watch")
        self.assertEqual(decision_for(39), "paper-exit/watch")
        # score exactly 50: liq>=100k(25)+mint(12)+freeze(13), rest zero
        a = AstraAdapter().assess(snap(volume_1h_usd=100, holders=0, top10_holder_pct=100))
        self.assertEqual(a["score"], 50); self.assertEqual(a["decision"], "paper-enter")
        # score 45: liq(25)+volume band(20), no authority -> watch, NOT exit (was exit <45 boundary zone)
        a45 = AstraAdapter().assess(snap(holders=0, top10_holder_pct=100,
                                         mint_authority_revoked=False, freeze_authority_revoked=False))
        self.assertEqual(a45["score"], 45); self.assertEqual(a45["decision"], "paper-enter")
    def test_validation_rejects_bad_and_stale(self):
        now = datetime(2026,12,26,10,0,tzinfo=timezone.utc)
        self.assertTrue(snap(price_usd=0).validate(now))
        self.assertTrue(snap(timestamp="2026-12-20T10:00:00Z").validate(now))
        self.assertEqual(snap().validate(now), [])
    def test_mock_adapters_labeled_and_independent(self):
        a, g = AstraAdapter().assess(snap()), GrokAdapter().assess(snap())
        self.assertIn("MOCK", a["mode"]); self.assertIn("MOCK", g["mode"])
        self.assertNotEqual(a["score"], g["score"])  # separate lenses
    def test_ledger_fees_slippage_and_separation(self):
        l1, l2 = PaperLedger("A"), PaperLedger("G")
        l1.enter(snap(), "2026-12-26T10:00:00Z")
        self.assertLess(l1.cash, 100); self.assertEqual(l2.cash, 100)  # no shared funds
        self.assertGreater(l1.trades[0]["fee_usd"], 0)
        self.assertGreater(l1.trades[0]["slippage_pct"], 0)
        l1.exit(snap(price_usd=0.002), "2026-12-26T11:00:00Z", "test")
        self.assertEqual(l1.positions, {})
    def test_replay_end_to_end(self):
        r = run_replay()
        self.assertTrue(r["simulated"])
        self.assertEqual(set(r["ledgers"]), {"Nano Omni analyst", "Grok reviewer", "Particle-1 analyst", "INTELLECT-4 reviewer"})
        for d in r["ledgers"].values():
            self.assertEqual(d["summary"]["start_usd"], 100.0)
            self.assertEqual(d["summary"]["open_positions"], [])
        self.assertTrue(any("rejected" in row for row in r["log"]))  # SIM-BROKEN rejected
    def test_no_real_trading_surface(self):
        src = (Path(__file__).parent.parent/"desk.py").read_text().lower()
        for banned in ("private_key", "sign_transaction", "send_transaction", "walletconnect"):
            self.assertNotIn(banned, src)

if __name__ == "__main__":
    unittest.main()
