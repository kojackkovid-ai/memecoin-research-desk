import io, json, sys, unittest, urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
import live
from live import (validate_public_address, rpc_read, read_wallet,
                  fetch_market_snapshot, live_report, ReadOnlyViolation, READ_METHODS)

# Well-known public address (Solana system program / wrapped SOL mint) for format tests
GOOD = "So11111111111111111111111111111111111111112"

class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()

def opener_returning(payload_by_method=None, payload=None):
    def opener(req, timeout=None):
        if payload is not None:
            return FakeResp(json.dumps(payload).encode())
        body = json.loads(req.data.decode())
        return FakeResp(json.dumps(payload_by_method[body["method"]]).encode())
    return opener

class TestAddressValidation(unittest.TestCase):
    def test_good_address(self): self.assertEqual(validate_public_address(GOOD), GOOD)
    def test_rejects_seed_phrase(self):
        with self.assertRaises(ReadOnlyViolation):
            validate_public_address("abandon ability able about above absent absorb abstract absurd abuse access accident")
    def test_rejects_long_private_key_like(self):
        with self.assertRaises(ReadOnlyViolation): validate_public_address("5" * 88)
    def test_rejects_garbage_and_empty(self):
        for bad in ("", "hello", "0OIl-not-base58", GOOD + "extra"):
            with self.assertRaises(ReadOnlyViolation): validate_public_address(bad)

class TestRpcAllowlist(unittest.TestCase):
    def test_write_methods_blocked(self):
        for m in ("sendTransaction", "requestAirdrop", "simulateTransaction", "sendRawTransaction"):
            with self.assertRaises(ReadOnlyViolation): rpc_read("http://x", m, [])
    def test_allowlist_is_read_only(self):
        for m in READ_METHODS: self.assertTrue(m.startswith("get"))

class TestWalletRead(unittest.TestCase):
    def test_read_wallet_mock(self):
        payloads = {
            "getBalance": {"jsonrpc": "2.0", "id": 1, "result": {"value": 2_500_000_000}},
            "getTokenAccountsByOwner": {"jsonrpc": "2.0", "id": 1, "result": {"value": [
                {"pubkey": "Acct1111111111111111111111111111111111111",
                 "account": {"data": {"parsed": {"info": {"mint": GOOD,
                     "tokenAmount": {"uiAmount": 12.5, "decimals": 9}}}}}},
                {"pubkey": "Acct2222222222222222222222222222222222222",
                 "account": {"data": {"parsed": {"info": {"mint": GOOD,
                     "tokenAmount": {"uiAmount": 0, "decimals": 6}}}}}}]}}}
        w = read_wallet(GOOD, opener=opener_returning(payloads))
        self.assertEqual(w["sol_balance"], 2.5)
        self.assertEqual(len(w["token_holdings"]), 1)  # zero balance filtered
        self.assertTrue(w["read_only"]); self.assertIn("fetched_at", w)
    def test_rpc_error_raises(self):
        op = opener_returning(payload={"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}})
        with self.assertRaises(RuntimeError): rpc_read("http://x", "getBalance", [GOOD], opener=op)
    def test_network_failure_propagates(self):
        def boom(req, timeout=None): raise urllib.error.URLError("down")
        with self.assertRaises(urllib.error.URLError): read_wallet(GOOD, opener=boom)

class TestMarketSnapshot(unittest.TestCase):
    DEX = {"pairs": [{"chainId": "solana", "dexId": "raydium", "pairAddress": "PairXYZ",
                      "baseToken": {"symbol": "TEST"}, "priceUsd": "0.002",
                      "liquidity": {"usd": 50000}, "volume": {"h1": 8000}},
                     {"chainId": "ethereum", "priceUsd": "9", "liquidity": {"usd": 999999}}]}
    def test_snapshot_from_dexscreener(self):
        s = fetch_market_snapshot(GOOD, opener=opener_returning(payload=self.DEX))
        self.assertEqual(s.price_usd, 0.002); self.assertEqual(s.liquidity_usd, 50000)
        self.assertIn("dexscreener", s.source); self.assertIn("UNKNOWN", s.source)
        self.assertFalse(s.mint_authority_revoked)  # conservative, not invented-good
    def test_no_pairs_raises(self):
        with self.assertRaises(RuntimeError):
            fetch_market_snapshot(GOOD, opener=opener_returning(payload={"pairs": []}))
    def test_bad_mint_rejected(self):
        with self.assertRaises(ReadOnlyViolation): fetch_market_snapshot("not an address")

class TestLiveReport(unittest.TestCase):
    def test_no_address_configured(self):
        r = live_report({"public_address": "", "rpc_url": "http://x", "watch_tokens": []})
        self.assertIn("no public address", r["wallet"]["status"]); self.assertEqual(r["errors"], [])
    def test_failures_collected_not_crash(self):
        def boom(req, timeout=None): raise urllib.error.URLError("down")
        r = live_report({"public_address": GOOD, "rpc_url": "http://x", "watch_tokens": [GOOD]}, opener=boom)
        self.assertEqual(len(r["errors"]), 2)

class TestNoSigningSurface(unittest.TestCase):
    def test_live_source_has_no_signing(self):
        src = (Path(__file__).parent.parent / "live.py").read_text()
        # banned capabilities (allowlist test strings live in tests, not live.py)
        for banned in ("sendTransaction", "sign_transaction", "Keypair", "private_key =",
                       "seed_phrase =", "mnemonic", "jupiter", "quote-api"):
            self.assertNotIn(banned, src, banned)
    def test_config_example_has_no_secret_fields(self):
        cfg = json.loads((Path(__file__).parent.parent / "config.example.json").read_text())
        self.assertEqual(set(cfg), {"public_address", "rpc_url", "watch_tokens", "take_profit_pct", "stop_loss_pct",
                          "ai_analyst_model", "ai_reviewer_model", "ai_slot_model", "ai_daily_budget",
                          "ai_autonomous_interval_minutes", "copycat_enabled", "copycat_wallets",
                          "copycat_position_usd", "copycat_max_open",
                          "nano_shadow_enabled", "nano_shadow_cap_pct"})

if __name__ == "__main__":
    unittest.main()
