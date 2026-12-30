#!/usr/bin/env python3
"""429 classification / cooldown / one-time unstick tests. Dec 30, 2026.

Bug: any OpenRouter 429 marked the key exhausted (48/48) for the whole
UTC day, so transient free-model rate limits idled Particle-1/INTELLECT-4 for days.
"""
import io, json, os, sys, unittest, urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
from desk import (DailyBudget, classify_429, AnalystAdapter, Snapshot)

NOW = datetime(2026, 12, 30, 6, 50, tzinfo=timezone.utc)
MINT = "Mint1111111111111111111111111111111111111"
PORTFOLIO = {"cash": 100.0, "equity": 100.0, "positions": []}


def snap():
    return Snapshot(token=MINT, timestamp=NOW.isoformat(), price_usd=1.0,
                    liquidity_usd=200000, volume_1h_usd=20000, holders=0,
                    top10_holder_pct=10.0, mint_authority_revoked=True,
                    freeze_authority_revoked=True, source="test")


def http429(body=b"", headers=None):
    return urllib.error.HTTPError(
        "https://openrouter.ai/api/v1/chat/completions", 429,
        "Too Many Requests", headers or {}, io.BytesIO(body))


class TestClassify429(unittest.TestCase):
    def test_transient_body_is_cooldown_not_daily(self):
        daily, secs = classify_429(http429(
            b'{"error":{"message":"Provider returned error: '
            b'rate-limited upstream, retry shortly"}}'), NOW)
        self.assertFalse(daily)
        self.assertEqual(secs, 30 * 60)          # default cooldown

    def test_empty_body_is_transient(self):
        daily, secs = classify_429(http429(), NOW)
        self.assertFalse(daily)
        self.assertEqual(secs, 30 * 60)

    def test_daily_cap_body_is_daily(self):
        daily, _ = classify_429(http429(
            b'{"error":{"message":"Rate limit exceeded: '
            b'free-models-per-day. Add 10 credits to unlock more."}}'), NOW)
        self.assertTrue(daily)

    def test_retry_after_honored_and_capped(self):
        _, secs = classify_429(http429(b"slow down", {"Retry-After": "120"}), NOW)
        self.assertEqual(secs, 120)
        _, secs = classify_429(http429(b"slow down", {"Retry-After": "99999"}), NOW)
        self.assertEqual(secs, 60 * 60)          # capped at 60 min

    def test_ratelimit_reset_header(self):
        reset = str(int((NOW + timedelta(minutes=10)).timestamp()))
        _, secs = classify_429(
            http429(b"slow down", {"X-RateLimit-Reset": reset}), NOW)
        self.assertEqual(secs, 600)


class TestCooldownBudget(unittest.TestCase):
    def test_transient_429_cools_down_then_recovers(self):
        b = DailyBudget(48); b.set_slots(["key1", "key2"])
        self.assertEqual(b.acquire(NOW, ["key1"]), "key1")
        daily, secs = classify_429(http429(b"upstream busy"), NOW)
        self.assertFalse(daily)
        b.mark_cooldown("key1", secs, NOW)
        self.assertEqual(b.used_by_key["key1"], 1)        # not exhausted
        self.assertIsNone(b.acquire(NOW, ["key1"]))        # benched
        self.assertEqual(b.remaining(NOW, ["key1", "key2"]), 48)  # key2 only
        later = NOW + timedelta(minutes=31)
        self.assertEqual(b.acquire(later, ["key1"]), "key1")  # recovered

    def test_daily_429_exhausts(self):
        b = DailyBudget(48); b.set_slots(["key1", "key2"])
        b.acquire(NOW, ["key1"])
        daily, _ = classify_429(http429(b"free-models-per-day"), NOW)
        self.assertTrue(daily)
        b.mark_exhausted("key1", NOW)
        self.assertEqual(b.used_by_key["key1"], 48)
        self.assertIsNone(b.acquire(NOW + timedelta(hours=2), ["key1"]))

    def test_old_format_48_48_unsticks_on_load(self):
        b = DailyBudget(48, {"date": "2026-12-30",
                             "used_by_key": {"key1": 48, "key2": 48},
                             "slots": ["key1", "key2"]})
        self.assertEqual((b.used_by_key["key1"], b.used_by_key["key2"]), (0, 0))
        self.assertEqual(b.slots, ["key1", "key2"])
        self.assertEqual(b.remaining(NOW, ["key1", "key2"]), 96)

    def test_cooldown_persists_through_dict(self):
        b = DailyBudget(48); b.set_slots(["key1", "key2"])
        b.acquire(NOW, ["key1"]); b.mark_cooldown("key1", 1800, NOW)
        d = b.to_dict(NOW)
        self.assertEqual(d["version"], 2)
        b2 = DailyBudget(48, d)
        self.assertTrue(b2.in_cooldown("key1", NOW + timedelta(minutes=5)))
        self.assertIsNone(b2.acquire(NOW + timedelta(minutes=5), ["key1"]))
        self.assertEqual(b2.acquire(NOW + timedelta(minutes=31), ["key1"]),
                         "key1")

    def test_utc_roll_clears_cooldown_and_usage(self):
        b = DailyBudget(48); b.set_slots(["key1", "key2"])
        b.acquire(NOW, ["key1"]); b.mark_cooldown("key1", 3600, NOW)
        nxt = datetime(2026, 12, 31, 0, 1, tzinfo=timezone.utc)
        self.assertEqual(b.remaining(nxt, ["key1", "key2"]), 96)
        self.assertFalse(b.in_cooldown("key1", nxt))
        self.assertEqual(b.used, 0)


class TestDecideWith429(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"OPENROUTER_API_KEY": "k-one",
                                    "OPENROUTER_API_KEY_2": "k-two"},
                       clear=False)
        p.start(); self.addCleanup(p.stop)
        for var in ("OPENROUTER_API_KEY_3", "OPENROUTER_API_KEY_4",
                    "TRADER_KEY"):
            os.environ.pop(var, None)

    def test_daily_429_on_key1_rotates_and_exhausts_only_key1(self):
        calls = []
        def opener(req, timeout=None):
            calls.append(req)
            if req.headers["Authorization"] == "Bearer k-one":
                raise http429(b'{"error":{"message":"Rate limit exceeded: '
                              b'free-models-per-day"}}')
            body = json.dumps({"choices": [{"message": {"content":
                json.dumps({"decisions": [{"token": MINT, "action": "hold",
                    "reasoning": "wait", "risks": []}]})}}]}).encode()
            class R(io.BytesIO):
                def __enter__(self): return self
                def __exit__(self, *a): pass
            return R(body)
        budget = DailyBudget(48)
        d = AnalystAdapter().decide_autonomous(
            [(MINT, "TEST", snap())], PORTFOLIO, budget=budget,
            opener=opener, now=NOW)[MINT]
        self.assertEqual(d["action"], "hold")
        self.assertIn("key2", d["mode"])
        self.assertEqual((budget.used_by_key["key1"],
                          budget.used_by_key["key2"]), (48, 1))


if __name__ == "__main__":
    unittest.main()
