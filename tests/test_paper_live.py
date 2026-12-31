import json, os, sys, tempfile, unittest
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
import paper_live
from desk import Snapshot

MINT = "So11111111111111111111111111111111111111112"
MINT2 = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

def snap(price=1.0, liq=200_000, vol=20_000, top10=10.0, mint_rev=True, freeze_rev=True):
    return Snapshot(token="TEST", timestamp=datetime.now(timezone.utc).isoformat(),
                    price_usd=price, liquidity_usd=liq, volume_1h_usd=vol, holders=0,
                    top10_holder_pct=top10, mint_authority_revoked=mint_rev,
                    freeze_authority_revoked=freeze_rev, source="test")

class TestPaperLive(unittest.TestCase):
    def setUp(self):
        # AI adapters must never call the real API from tests: no key -> mock fallback
        self._saved_key = os.environ.pop("OPENROUTER_API_KEY", None)
        self._saved_key2 = os.environ.pop("OPENROUTER_API_KEY_2", None)
        self.addCleanup(lambda: self._saved_key and os.environ.__setitem__("OPENROUTER_API_KEY", self._saved_key))
        self.addCleanup(lambda: self._saved_key2 and os.environ.__setitem__("OPENROUTER_API_KEY_2", self._saved_key2))
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.cfg = {"public_address": "", "rpc_url": "http://x", "watch_tokens": [MINT]}
    def cycle(self, s, trending=lambda opener=None: []):
        return paper_live.run_cycle(cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=lambda mint, opener=None: s, enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=trending)
    def test_entry_persists_and_no_double_buy(self):
        e = self.cycle(snap())  # 85 LFM/Particle, 78 Grok/Nemotron -> all 4 enter (AI mock fallback, no key)
        self.assertEqual(len(e["actions"]), 4)
        self.assertEqual({a["model"] for a in e["actions"]},
                         {"Nano Omni analyst", "Grok reviewer", "Particle-1 analyst", "INTELLECT-4 reviewer"})
        for act in e["actions"]:
            self.assertIn("PAPER BUY", act["action"]); self.assertGreater(act["fee_usd"], 0)
        e2 = self.cycle(snap(price=1.1))
        self.assertEqual(e2["actions"], [])  # already holding
        st = json.loads(self.state.read_text())
        self.assertEqual(st["cycles"], 2)
        self.assertIn(MINT, st["ledgers"]["Nano Omni analyst"]["positions"])
    def test_exit_on_score_drop_with_pnl(self):
        self.cycle(snap())
        e = self.cycle(snap(price=1.5, liq=1_000, vol=0, top10=100, mint_rev=False, freeze_rev=False))
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual(len(sells), 4)
        for s in sells: self.assertIn("pnl_usd", s)
        self.assertEqual(e["ledgers"]["Nano Omni analyst"]["open_positions"], [])
    def test_mid_score_50_enters_analysts_only(self):
        # LFM/Particle 25(liq)+12(mint)+13(freeze)=50 -> enter; Grok/Nemotron 43 -> watch
        e = self.cycle(snap(liq=200_000, vol=100, top10=100))
        self.assertEqual(len(e["actions"]), 2)
        self.assertEqual({a["model"] for a in e["actions"]}, {"Nano Omni analyst", "Particle-1 analyst"})
        self.assertIn("PAPER BUY", e["actions"][0]["action"])
    def test_low_score_no_entry(self):
        e = self.cycle(snap(liq=60_000, vol=100, top10=100, mint_rev=False, freeze_rev=False))
        self.assertEqual(e["actions"], [])
    def test_trending_adds_only_liquid(self):
        self.cfg["watch_tokens"] = []
        def fetch(mint, opener=None):
            return snap(liq=200_000) if mint == MINT else snap(liq=1_000)
        e = paper_live.run_cycle(cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=fetch, enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=lambda opener=None: [MINT, MINT2])
        self.assertEqual(e["added_trending"], [MINT])
    def test_log_append_only_and_simulated(self):
        self.cycle(snap()); self.cycle(snap())
        lines = self.log.read_text().strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(json.loads(l)["simulated"] for l in lines))
    def test_take_profit_closes_at_plus_50_with_realized_pnl(self):
        self.cycle(snap())                       # enter both at $1.00
        e = self.cycle(snap(price=1.49))         # +49%: still open, no re-buy
        self.assertEqual(e["actions"], [])
        e = self.cycle(snap(price=1.50))         # exactly +50%: TP close, no same-cycle re-buy
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual(len(e["actions"]), 4); self.assertEqual(len(sells), 4)
        for s in sells:
            self.assertIn("take-profit", s["exit_reason"])
            self.assertEqual(s["return_pct"], 50.0)
            self.assertGreater(s["realized_pnl_usd"], 0)
            self.assertEqual(s["realized_pnl_usd"], s["pnl_usd"])
        for name in ("Nano Omni analyst", "Grok reviewer"):
            led = e["ledgers"][name]
            self.assertEqual(led["open_positions"], [])
            self.assertEqual(led["closed_trades"], 1)
            self.assertGreater(led["realized_pnl_usd"], 0)
            self.assertEqual(led["wins"], 1)
    def test_stop_loss_closes_at_minus_30_with_realized_loss(self):
        self.cycle(snap())
        e = self.cycle(snap(price=0.71))         # -29%: still open
        self.assertEqual(e["actions"], [])
        e = self.cycle(snap(price=0.70))         # exactly -30%: SL close
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual(len(sells), 4)
        for s in sells:
            self.assertIn("stop-loss", s["exit_reason"])
            self.assertEqual(s["return_pct"], -30.0)
            self.assertLess(s["realized_pnl_usd"], 0)
        self.assertLess(e["ledgers"]["Nano Omni analyst"]["realized_pnl_usd"], 0)
        self.assertEqual(e["ledgers"]["Nano Omni analyst"]["losses"], 1)
    def test_tp_sl_configurable(self):
        self.cfg["take_profit_pct"] = 10; self.cfg["stop_loss_pct"] = 5
        self.cycle(snap())
        e = self.cycle(snap(price=1.10))         # +10% hits custom TP (not default 50)
        sells = [a for a in e["actions"] if "take-profit" in a.get("exit_reason", "")]
        self.assertEqual(len(sells), 4)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ledgers"]["Nano Omni analyst"]["take_profit_pct"], 10)
        self.assertEqual(st["ledgers"]["Nano Omni analyst"]["stop_loss_pct"], 5)
    def test_realized_pnl_sums_across_closes(self):
        self.cycle(snap()); self.cycle(snap(price=1.50))   # TP win
        self.cycle(snap(price=1.50))                        # re-enter next cycle at 1.50
        e = self.cycle(snap(price=1.04))                    # ~-30.7% from 1.50 -> SL loss
        led = e["ledgers"]["Nano Omni analyst"]
        self.assertEqual(led["closed_trades"], 2)
        st = json.loads(self.state.read_text())
        closed = [t for t in st["ledgers"]["Nano Omni analyst"]["trades"] if "pnl_usd" in t]
        self.assertAlmostEqual(led["realized_pnl_usd"],
                               round(sum(t["realized_pnl_usd"] for t in closed), 2))
    def test_no_real_trading_surface(self):
        src = (Path(__file__).parent.parent / "paper_live.py").read_text()
        for banned in ("sendTransaction", "Keypair", "private_key", "seed_phrase", "jupiter"):
            self.assertNotIn(banned, src)

if __name__ == "__main__":
    unittest.main()
