"""Dec 30, 2026 AI model switch: GLM/Nemotron (429-saturated) ->
Particle-1/INTELLECT-4 free models. Ledger rename migration must carry the
flat $100 AI ledgers over, leave Astra/Grok intact, drop old round/
failure records, and make the next AI round due immediately."""
import copy
import unittest

from desk import (ANALYST_MODEL, REVIEWER_MODEL, ANALYST_NAME, SLOT_NAME,
                  REVIEWER_NAME, make_adapters)
from paper_live import migrate_ai_model_switch
import dashboard


def legacy_state():
    return {
        "cycles": 90,
        "ledgers": {
            "Astra analyst": {"model": "Astra analyst", "cash": 11.57,
                              "positions": {"MINT1": {"qty": 5}},
                              "trades": [{"pnl_usd": -0.47}]},
            "Grok reviewer": {"model": "Grok reviewer", "cash": 45.38,
                              "positions": {"MINT2": {"qty": 7}},
                              "trades": [{"pnl_usd": -8.78}]},
            "GLM 5.3 analyst": {"model": "GLM 5.3 analyst", "cash": 100.0,
                                "positions": {}, "trades": []},
            "Nemotron reviewer": {"model": "Nemotron reviewer",
                                  "cash": 100.0, "positions": {},
                                  "trades": []},
        },
        "ai_autonomous": {
            "GLM 5.3 analyst": {"last_round_at": "2026-12-30T13:26:00+00:00",
                                "decisions": {}},
            "Nemotron reviewer": {"last_round_at": "2026-12-30T13:26:00+00:00",
                                  "decisions": {}},
        },
        "last_ai_decisions": {"GLM 5.3 analyst": {"decisions": [1]}},
        "ai_last_failures": {
            "GLM 5.3 analyst": {"detail": "429"},
            "Nemotron reviewer": {"detail": "429"},
        },
    }


class TestModelSwitch(unittest.TestCase):
    def test_new_free_models_and_names(self):
        self.assertEqual(ANALYST_MODEL, "particle-ai/particle-1:free")
        self.assertEqual(REVIEWER_MODEL, "prime-intellect/intellect-4:free")
        names = [a.name for a in make_adapters()]
        self.assertEqual(names, ["Nano Omni analyst", "Grok reviewer",
                                 ANALYST_NAME, REVIEWER_NAME])
        self.assertEqual(dashboard.AI_MODELS, (SLOT_NAME, ANALYST_NAME, REVIEWER_NAME))

    def test_migration_carries_flat_ledgers_and_preserves_rubric(self):
        st = legacy_state()
        astra, grok = copy.deepcopy(st["ledgers"]["Astra analyst"]), \
            copy.deepcopy(st["ledgers"]["Grok reviewer"])
        migrate_ai_model_switch(st)
        self.assertEqual(set(st["ledgers"]),
                         {"Astra analyst", "Grok reviewer",
                          ANALYST_NAME, REVIEWER_NAME})
        self.assertEqual(st["ledgers"]["Astra analyst"], astra)
        self.assertEqual(st["ledgers"]["Grok reviewer"], grok)
        for name in (ANALYST_NAME, REVIEWER_NAME):
            self.assertEqual(st["ledgers"][name]["model"], name)
            self.assertEqual(st["ledgers"][name]["cash"], 100.0)
            self.assertEqual(st["ledgers"][name]["positions"], {})
        self.assertIn("ai_model_switch", st)
        self.assertIn(ANALYST_MODEL, st["ai_model_switch"]["to"])

    def test_migration_makes_round_due_and_drops_old_records(self):
        st = migrate_ai_model_switch(legacy_state())
        # No last_round_at under new names -> age None -> round due now.
        self.assertEqual(st["ai_autonomous"], {})
        self.assertEqual(st["last_ai_decisions"], {})
        self.assertEqual(st["ai_last_failures"], {})

    def test_gemma_to_intellect4_preserves_particle_position(self):
        # Dec 30 pm: Gemma flat $100/0 after a day of 429s; Particle-1
        # holds a live paper position that must not be touched.
        st = {"ledgers": {
                  "Particle-1 analyst": {"model": "Particle-1 analyst",
                                         "cash": 95.0,
                                         "positions": {"MINT": {"qty": 3}},
                                         "trades": []},
                  "Gemma 4 26B reviewer": {"model": "Gemma 4 26B reviewer",
                                           "cash": 100.0, "positions": {},
                                           "trades": []}},
              "ai_autonomous": {"Gemma 4 26B reviewer": {"last_round_at": "x"}},
              "ai_last_failures": {"Gemma 4 26B reviewer": {"detail": "429"}}}
        migrate_ai_model_switch(st)
        self.assertEqual(set(st["ledgers"]),
                         {"Particle-1 analyst", REVIEWER_NAME})
        self.assertEqual(st["ledgers"]["Particle-1 analyst"]["cash"], 95.0)
        self.assertEqual(st["ledgers"][REVIEWER_NAME]["cash"], 100.0)
        self.assertEqual(st["ai_autonomous"], {})
        self.assertEqual(st["ai_last_failures"], {})

    def test_migration_idempotent_no_duplicates(self):
        st = migrate_ai_model_switch(legacy_state())
        before = copy.deepcopy(st["ledgers"])
        migrate_ai_model_switch(st)
        self.assertEqual(st["ledgers"], before)
        self.assertEqual(len(st["ledgers"]), 4)

    def test_dashboard_labels_new_models_and_switch(self):
        st = migrate_ai_model_switch(legacy_state())
        st.update({"ai_budget": {"used": 26, "limit": 96,
                                 "used_by_key": {"key1": 13, "key2": 13},
                                 "slots": ["key1", "key2"],
                                 "limit_per_key": 48},
                   "cycles": 90, "last_cycle_at": "2026-12-30T13:26:00+00:00",
                   "persistence": {"configured": True}})
        page = dashboard.paper_live_html(st)
        self.assertIn("Particle-1/INTELLECT-4", page)
        self.assertIn(ANALYST_NAME, page)
        self.assertIn(REVIEWER_NAME, page)
        self.assertIn("AI models switched", page)
        self.assertNotIn("GLM 5.3 analyst</h3>", page)
        self.assertNotIn("Nemotron reviewer</h3>", page)


if __name__ == "__main__":
    unittest.main()
