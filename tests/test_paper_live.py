import json, sys, tempfile, unittest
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
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.cfg = {"public_address": "", "rpc_url": "http://x", "watch_tokens": [MINT]}
    def cycle(self, s, trending=lambda opener=None: []):
        return paper_live.run_cycle(cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=lambda mint, opener=None: s, enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=trending)
    def test_entry_persists_and_no_double_buy(self):
        e = self.cycle(snap())  # score 25+20+0+15+12+13=85 Astra, 78 Grok -> enter both
        self.assertEqual(len(e["actions"]), 2)
        for act in e["actions"]:
            self.assertIn("PAPER BUY", act["action"]); self.assertGreater(act["fee_usd"], 0)
        e2 = self.cycle(snap(price=1.1))
        self.assertEqual(e2["actions"], [])  # already holding
        st = json.loads(self.state.read_text())
        self.assertEqual(st["cycles"], 2)
        self.assertIn(MINT, st["ledgers"]["Astra analyst"]["positions"])
    def test_exit_on_score_drop_with_pnl(self):
        self.cycle(snap())
        e = self.cycle(snap(price=1.5, liq=1_000, vol=0, top10=100, mint_rev=False, freeze_rev=False))
        sells = [a for a in e["actions"] if "PAPER SELL" in a["action"]]
        self.assertEqual(len(sells), 2)
        for s in sells: self.assertIn("pnl_usd", s)
        self.assertEqual(e["ledgers"]["Astra analyst"]["open_positions"], [])
    def test_mid_score_50_enters_astra_only(self):
        # Astra 25(liq)+12(mint)+13(freeze)=50 -> enter at new threshold; Grok 43 -> watch
        e = self.cycle(snap(liq=200_000, vol=100, top10=100))
        self.assertEqual(len(e["actions"]), 1)
        self.assertEqual(e["actions"][0]["model"], "Astra analyst")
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
    def test_no_real_trading_surface(self):
        src = (Path(__file__).parent.parent / "paper_live.py").read_text()
        for banned in ("sendTransaction", "Keypair", "private_key", "seed_phrase", "jupiter"):
            self.assertNotIn(banned, src)

if __name__ == "__main__":
    unittest.main()
