#!/usr/bin/env python3
"""Persistence (gist) + 4-key / duplicate-key tests. Dec 28, 2026."""
import io, json, os, sys, unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent.parent))
from desk import DailyBudget, openrouter_keys, openrouter_key_warnings
import state_store

ENV4 = {"OPENROUTER_API_KEY": "k-one", "OPENROUTER_API_KEY_2": "k-two",
        "OPENROUTER_API_KEY_3": "k-three", "OPENROUTER_API_KEY_4": "k-four"}
GIST_ENV = {"MEMECOIN_STATE_GIST_ID": "abc123", "GITHUB_GIST_TOKEN": "tok"}


class TestFourKeys(unittest.TestCase):
    def test_four_distinct_keys_192_budget(self):
        with patch.dict(os.environ, ENV4, clear=False):
            self.assertEqual([s for s, _, _ in openrouter_keys()],
                             ["key1", "key2", "key3", "key4"])
            b = DailyBudget(48); b.set_slots(["key1", "key2", "key3", "key4"])
            self.assertEqual(b.limit, 192)
            self.assertEqual(openrouter_key_warnings(), [])

    def test_duplicate_key_value_collapsed_and_warned(self):
        env = dict(ENV4, OPENROUTER_API_KEY_2="k-one")  # same value as key1
        with patch.dict(os.environ, env, clear=False):
            slots = [s for s, _, _ in openrouter_keys()]
            self.assertEqual(slots, ["key1", "key3", "key4"])  # no fake capacity
            w = openrouter_key_warnings()
            self.assertEqual(len(w), 1)
            self.assertIn("OPENROUTER_API_KEY_2 duplicates OPENROUTER_API_KEY", w[0])
            self.assertNotIn("k-one", w[0])  # names only, never values

    def test_least_used_rotation_spreads_across_keys(self):
        b = DailyBudget(48); b.set_slots(["key1", "key2", "key3", "key4"])
        got = [b.acquire(slots=["key1", "key2", "key3", "key4"]) for _ in range(8)]
        self.assertEqual(sorted(got), ["key1", "key1", "key2", "key2",
                                       "key3", "key3", "key4", "key4"])
        self.assertEqual(set(b.used_by_key.values()), {2})

    def test_trader_key_alias_accepted_as_key3(self):
        env = {"OPENROUTER_API_KEY": "k-one", "TRADER_KEY": "k-trader"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual([(s, e) for s, e, _ in openrouter_keys()],
                             [("key1", "OPENROUTER_API_KEY"),
                              ("key3", "TRADER_KEY")])
            self.assertTrue(any("TRADER_KEY accepted as key3" in w
                                for w in openrouter_key_warnings()))

    def test_legacy_budget_state_fills_new_slots(self):
        # pre-v2 state: one-time unstick resets inflated usage to 0
        b = DailyBudget(48, {"date": "2999-01-01", "used": 5})
        self.assertEqual(b.used_by_key,
                         {"key1": 0, "key2": 0, "key3": 0, "key4": 0})


class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): pass


class TestGistStore(unittest.TestCase):
    def test_unconfigured_is_noop(self):
        self.assertFalse(state_store.configured({}))
        self.assertIsNone(state_store.load_remote(env={}))
        state_store.save_remote({"cycles": 1}, env={})  # must not raise

    def test_save_then_load_roundtrip(self):
        store = {}
        def opener(req, timeout=None):
            if req.method == "PATCH":
                store.update(json.loads(req.data)["files"])
                return FakeResp(b"{}")
            return FakeResp(json.dumps({"files": store}).encode())
        state = {"cycles": 57, "ledgers": {"Astra analyst": {"cash": 30.29}}}
        state_store.save_remote(state, env=GIST_ENV, opener=opener)
        self.assertEqual(state_store.load_remote(env=GIST_ENV, opener=opener), state)

    def test_seed_gist_without_ledgers_is_empty(self):
        def opener(req, timeout=None):
            return FakeResp(json.dumps({"files": {
                "paper_live_state.json": {"content": '{"seed": true}'}}}).encode())
        self.assertIsNone(state_store.load_remote(env=GIST_ENV, opener=opener))

    def test_pick_newer_survives_restart_seed(self):
        fresh = {"cycles": 0, "ledgers": {}}
        real = {"cycles": 57, "last_cycle_at": "2026-12-28T15:00:00+00:00"}
        self.assertIs(state_store.pick_newer(fresh, real), real)
        self.assertIs(state_store.pick_newer(real, fresh), real)
        self.assertIsNone(state_store.pick_newer(None, None))


if __name__ == "__main__":
    unittest.main()
