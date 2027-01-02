import unittest
from desk import PaperLedger, Snapshot, SLOT_NAME
import paper_live as pl

MINT = "Mint1111111111111111111111111111111111111111"

def snap(price=1.0):
    s = Snapshot(token=MINT, timestamp="2027-01-02T00:00:00+00:00",
                 price_usd=price, liquidity_usd=100_000.0,
                 volume_1h_usd=1000.0, holders=100, top10_holder_pct=10.0,
                 mint_authority_revoked=True, freeze_authority_revoked=True)
    return s

def setup(nano_cash=92.49):
    nano = PaperLedger(SLOT_NAME, start=100.0)
    nano.cash = nano_cash
    nano.trades = [{"action": "PAPER SELL (simulated, old)", "token": MINT,
                    "price_usd": 1.0, "pnl_usd": -7.51}]
    ledgers = {SLOT_NAME: nano}
    state = {"last_prices": {}, "symbols": {MINT: "TEST"}}
    meta = pl.ensure_nano_shadow(state, ledgers,
                                 {"nano_shadow_enabled": True,
                                  "nano_shadow_cap_pct": 25},
                                 "2027-01-02T00:32:00+00:00")
    return state, ledgers, meta

class NanoShadowTests(unittest.TestCase):
    def test_starts_at_nano_equity_flat(self):
        state, ledgers, meta = setup()
        sh = ledgers[pl.SHADOW_NAME]
        self.assertEqual(sh.cash, 92.49)
        self.assertEqual(sh.start, 92.49)
        self.assertEqual(sh.positions, {})
        self.assertEqual(meta["mirrored_through_trade"], 1)

    def test_all_in_buy_mirrored_at_cap(self):
        state, ledgers, meta = setup()
        nano, sh = ledgers[SLOT_NAME], ledgers[pl.SHADOW_NAME]
        self.assertTrue(nano.enter(snap(2.0), "t", notional_usd=92.49,
                                   allow_add=True))
        actions = []
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(2.0))},
                              "t", actions)
        pos = sh.positions[MINT]
        self.assertAlmostEqual(pos["cost"], 92.49 * 0.25, places=2)
        self.assertIn("capped shadow", sh.trades[-1]["decision_reason"])
        # uncapped unchanged by mirroring
        self.assertEqual(nano.cash, 0.0)
        # no double-count on re-mirror
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(2.0))},
                              "t", actions)
        self.assertEqual(len(sh.trades), 1)

    def test_small_buy_mirrored_same_size_and_sell_fraction(self):
        state, ledgers, meta = setup()
        nano, sh = ledgers[SLOT_NAME], ledgers[pl.SHADOW_NAME]
        nano.enter(snap(1.0), "t", notional_usd=10.0, allow_add=True)
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(1.0))},
                              "t", [])
        self.assertAlmostEqual(sh.positions[MINT]["cost"], 10.0, places=2)
        nano.exit(snap(1.2), "t", "AI sell", fraction=0.5)
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(1.2))},
                              "t", [])
        self.assertAlmostEqual(sh.positions[MINT]["cost"], 5.0, places=2)
        self.assertIn("pnl_usd", sh.trades[-1])

    def test_add_capped_by_total_position_cost(self):
        state, ledgers, meta = setup()
        nano, sh = ledgers[SLOT_NAME], ledgers[pl.SHADOW_NAME]
        nano.enter(snap(1.0), "t", notional_usd=20.0, allow_add=True)
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(1.0))},
                              "t", [])
        nano.enter(snap(1.0), "t", notional_usd=20.0, allow_add=True)
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(1.0))},
                              "t", [])
        # cap = 25% of ~92.49 equity = 23.12 total cost
        self.assertLessEqual(sh.positions[MINT]["cost"], 23.13)
        self.assertGreater(sh.positions[MINT]["cost"], 20.0)

    def test_unexplained_sell_pauses_shadow(self):
        state, ledgers, meta = setup()
        nano = ledgers[SLOT_NAME]
        nano.positions[MINT] = {"qty": 10.0, "cost": 10.0, "entry_price": 1.0}
        nano.exit(snap(1.0), "t", "AI sell")
        pl.mirror_nano_trades(state, ledgers, {MINT: ("TEST", snap(1.0))},
                              "t", [])
        self.assertTrue(meta["paused"])
        self.assertIn("divergence", meta)

    def test_shadow_tp_sl_rules_same(self):
        state, ledgers, meta = setup()
        sh = ledgers[pl.SHADOW_NAME]
        self.assertEqual(sh.take_profit_pct, 50.0)
        self.assertEqual(sh.stop_loss_pct, 30.0)
        sh.enter(snap(1.0), "t", notional_usd=10.0, allow_add=True)
        self.assertTrue(sh.check_take_profit_stop_loss(snap(1.55), "t2"))
        self.assertNotIn(MINT, sh.positions)

if __name__ == "__main__":
    unittest.main()
