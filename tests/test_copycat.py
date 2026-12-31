import json, os, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
import copycat, paper_live
from desk import Snapshot

MINT = "So11111111111111111111111111111111111111112"
POOL = "4uUZpgTTnksnD8cwAD3wxsxPcPpxcKvoYwyKHLDfmon1"
NOW = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
W = ["WalletA1111111111111111111111111111111111",
     "WalletB2222222222222222222222222222222222",
     "WalletC3333333333333333333333333333333333",
     "WalletD4444444444444444444444444444444444"]

def trade(wallet, kind, vol, price=1.0, mins_ago=5):
    return {"tx": "x", "wallet": wallet, "kind": kind, "volume_usd": vol,
            "price_usd": price, "anomalous": False,
            "ts": (NOW - timedelta(minutes=mins_ago)).isoformat()}

def accumulation():
    return [trade(W[0], "buy", 150), trade(W[1], "buy", 120),
            trade(W[2], "buy", 100), trade(W[3], "sell", 40)]

class TestSignal(unittest.TestCase):
    def test_accumulation_signal_with_evidence(self):
        sig = copycat.evaluate_signal(accumulation(), NOW, {}, 1.05)
        self.assertEqual(sig["signal"], "smart-money accumulation")
        self.assertEqual(sig["size_buyers"], 3)
        self.assertEqual(sig["buy_volume_usd"], 370)
        self.assertAlmostEqual(sig["entry_premium_pct"], 5.0)
        self.assertEqual(sig["signal_delay_minutes"], 5.0)
        self.assertEqual(len(sig["wallets"]), 3)
    def test_two_buyers_no_signal(self):
        sig = copycat.evaluate_signal(accumulation()[:2], NOW, {}, 1.0)
        self.assertIsNone(sig["signal"])
    def test_heavy_sells_skip(self):
        trades = accumulation() + [trade(W[3], "sell", 300)]
        sig = copycat.evaluate_signal(trades, NOW, {}, 1.0)
        self.assertIsNone(sig["signal"]); self.assertIn("ratio", sig["reasons"][-1])
    def test_wash_single_wallet_skip(self):
        trades = [trade(W[0], "buy", 900), trade(W[1], "buy", 60),
                  trade(W[2], "buy", 60)]
        sig = copycat.evaluate_signal(trades, NOW, {}, 1.0)
        self.assertIsNone(sig["signal"]); self.assertIn("wash", sig["reasons"][-1])
    def test_chasing_premium_skip(self):
        sig = copycat.evaluate_signal(accumulation(), NOW, {}, 1.50)
        self.assertIsNone(sig["signal"]); self.assertIn("chase", sig["reasons"][-1])
    def test_old_trades_ignored(self):
        trades = [dict(t, ts=(NOW - timedelta(hours=2)).isoformat())
                  for t in accumulation()]
        self.assertIsNone(copycat.evaluate_signal(trades, NOW, {}, 1.0)["signal"])
    def test_configured_wallet_copy(self):
        cfg = {"copycat_wallets": [W[0]]}
        sig = copycat.evaluate_signal([trade(W[0], "buy", 80)], NOW, cfg, 1.0)
        self.assertIn("copy", sig["signal"])
        self.assertEqual(sig["tracked_wallets_hit"], [W[0]])
    def test_pair_parse(self):
        self.assertEqual(copycat.pair_from_source(f"dex pair={POOL} dex=pumpswap"), POOL)
        self.assertIsNone(copycat.pair_from_source("test"))

def snap(price=1.05):
    return Snapshot(token="TEST", timestamp=NOW.isoformat(), price_usd=price,
                    liquidity_usd=200_000, volume_1h_usd=20_000, holders=0,
                    top10_holder_pct=10.0, mint_authority_revoked=True,
                    freeze_authority_revoked=True,
                    source=f"dexscreener pair={POOL} dex=pumpswap")

class TestLedgerIntegration(unittest.TestCase):
    def setUp(self):
        for k in ("OPENROUTER_API_KEY", "OPENROUTER_API_KEY_2"):
            os.environ.pop(k, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.cfg = {"public_address": "", "rpc_url": "http://x",
                    "watch_tokens": [MINT]}
    def cycle(self, s=None, trades=None, now=NOW):
        return paper_live.run_cycle(
            cfg=self.cfg, state_path=self.state, log_path=self.log,
            fetch=lambda mint, opener=None: s or snap(),
            enrich_fn=lambda sn, m, r, opener=None: sn,
            trending=lambda opener=None: [], now_dt=now,
            copycat_fetch=lambda pool, opener=None: trades or accumulation())
    def test_fifth_ledger_enters_5_and_others_untouched_shape(self):
        e = self.cycle()
        self.assertEqual(set(e["ledgers"]),
                         {"Nano Omni analyst", "Grok reviewer", "Particle-1 analyst",
                          "INTELLECT-4 reviewer", copycat.COPYCAT_NAME})
        cc = [a for a in e["actions"] if a["model"] == copycat.COPYCAT_NAME]
        self.assertEqual(len(cc), 1)
        self.assertEqual(cc[0]["notional_usd"], 5.0)
        self.assertIn("smart-money accumulation", cc[0]["decision_reason"])
        self.assertIn("premium", cc[0]["decision_reason"])
        st = json.loads(self.state.read_text())
        self.assertEqual(st["ledgers"][copycat.COPYCAT_NAME]["cash"], 95.0)
        self.assertTrue(st["copycat"]["signals"][-1]["entered"])
        self.assertIn("GeckoTerminal", st["copycat"]["data_source"])
    def test_no_signal_holds_100(self):
        e = self.cycle(trades=[trade(W[0], "buy", 10)])
        self.assertEqual(e["ledgers"][copycat.COPYCAT_NAME]["cash_usd"], 100.0)
        self.assertEqual(e["ledgers"][copycat.COPYCAT_NAME]["open_positions"], [])
    def test_take_profit_and_cooldown(self):
        self.cycle()
        e = self.cycle(s=snap(price=1.60), now=NOW + timedelta(hours=1))
        sells = [a for a in e["actions"] if a["model"] == copycat.COPYCAT_NAME]
        self.assertEqual(len(sells), 1); self.assertIn("take-profit", sells[0]["exit_reason"])
        # fresh accumulation 1h later: cooldown blocks re-entry
        later = NOW + timedelta(hours=2)
        trades = [dict(t, ts=(later - timedelta(minutes=5)).isoformat())
                  for t in accumulation()]
        e = self.cycle(s=snap(price=1.05), trades=trades, now=later)
        self.assertEqual(e["ledgers"][copycat.COPYCAT_NAME]["open_positions"], [])
    def test_dashboard_shows_copycat(self):
        self.cycle()
        import dashboard
        st = json.loads(self.state.read_text())
        page = dashboard.paper_live_html(st)
        self.assertIn("Copycat (smart-money accumulation)", page)
        self.assertIn("ENTERED $5", page)
        self.assertIn("no AI", page)

if __name__ == "__main__":
    unittest.main()
