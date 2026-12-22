import json
import tempfile
import threading
import unittest
from pathlib import Path

import autopilot
import appstate
import budget
import registry


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "foreman.json"

    def test_loads_apps_and_the_cap(self):
        self.path.write_text(json.dumps({
            "max_concurrent": 3,
            "apps": {"Clock": {}, "Maps": {"path": "/x/Maps"}},
        }))
        r = registry.load(self.path)
        self.assertEqual(r.max_concurrent, 3)
        self.assertEqual(r.path("Maps"), Path("/x/Maps"))
        self.assertEqual(r.path("Clock"), Path.home() / "Development" / "Clock")
        self.assertEqual(r.names(), ("Clock", "Maps"))

    def test_a_missing_file_is_empty_not_an_error(self):
        r = registry.load(self.dir / "absent.json")
        self.assertEqual(r.names(), ())
        self.assertEqual(r.max_concurrent, 2)

    def test_an_unknown_app_raises_naming_it(self):
        with self.assertRaises(ValueError) as ctx:
            registry.load(self.dir / "absent.json").path("Nope")
        self.assertIn("Nope", str(ctx.exception))

    def test_an_unparseable_file_raises_naming_the_file(self):
        self.path.write_text("{not json")
        with self.assertRaises(ValueError) as ctx:
            registry.load(self.path)
        self.assertIn("foreman.json", str(ctx.exception))

    def test_the_model_defaults_and_parses_variants(self):
        """Measured in the spike: the service's default model cannot emit tool
        calls, so a session without an explicit model can never ask a
        question. The model is config, with a tool-capable default."""
        self.path.write_text(json.dumps({"apps": {}}))
        self.assertEqual(registry.load(self.path).model,
                         {"providerID": "deepseek", "id": "deepseek-v4-pro"})
        self.path.write_text(json.dumps(
            {"apps": {}, "model": "opencode/gpt-6.1-sol#high"}))
        self.assertEqual(registry.load(self.path).model,
                         {"providerID": "opencode", "id": "gpt-6.1-sol",
                          "variant": "high"})

    def test_a_non_object_apps_section_raises_naming_the_file(self):
        self.path.write_text(json.dumps({"apps": ["Clock"]}))
        with self.assertRaises(ValueError) as ctx:
            registry.load(self.path)
        self.assertIn("foreman.json", str(ctx.exception))
        self.assertIn("apps", str(ctx.exception))

    def test_a_non_object_app_entry_raises_naming_the_file(self):
        self.path.write_text(json.dumps({"apps": {"Clock": "not an object"}}))
        with self.assertRaises(ValueError) as ctx:
            registry.load(self.path)
        self.assertIn("foreman.json", str(ctx.exception))
        self.assertIn("Clock", str(ctx.exception))

    def test_a_null_app_entry_is_the_defaults(self):
        self.path.write_text(json.dumps({"apps": {"Clock": None}}))
        r = registry.load(self.path)
        self.assertEqual(r.path("Clock"),
                         Path.home() / "Development" / "Clock")

    def test_a_non_integer_cap_raises_naming_the_file(self):
        for cap in ("two", {"value": 2}, [2], 2.5):
            with self.subTest(cap=cap):
                self.path.write_text(json.dumps(
                    {"apps": {}, "max_concurrent": cap}))
                with self.assertRaises(ValueError) as ctx:
                    registry.load(self.path)
                self.assertIn("foreman.json", str(ctx.exception))
                self.assertIn("max_concurrent", str(ctx.exception))

    def test_a_non_string_app_path_raises_naming_the_file(self):
        self.path.write_text(json.dumps({"apps": {"Clock": {"path": 5}}}))
        with self.assertRaises(ValueError) as ctx:
            registry.load(self.path)
        self.assertIn("foreman.json", str(ctx.exception))
        self.assertIn("Clock", str(ctx.exception))

    def test_a_non_string_model_raises_naming_the_file(self):
        self.path.write_text(json.dumps({"apps": {}, "model": 5}))
        with self.assertRaises(ValueError) as ctx:
            registry.load(self.path)
        self.assertIn("foreman.json", str(ctx.exception))
        self.assertIn("model", str(ctx.exception))

    def test_the_summary_model_defaults_to_deepseek_flash(self):
        for value in ({}, {"summary_model": None}, {"summary_model": "  "}):
            with self.subTest(value=value):
                self.path.write_text(json.dumps({"apps": {}, **value}))
                self.assertEqual(registry.load(self.path).summary_model,
                                 "deepseek-flash")

    def test_a_summary_model_override_is_read(self):
        self.path.write_text(json.dumps(
            {"apps": {}, "summary_model": "deepseek-v4-pro"}))
        self.assertEqual(registry.load(self.path).summary_model,
                         "deepseek-v4-pro")

    def test_a_model_ref_round_trips_to_the_config_string(self):
        self.assertEqual(
            registry.format_model({"providerID": "deepseek",
                                   "id": "deepseek-flash",
                                   "variant": "max"}),
            "deepseek/deepseek-flash#max")
        self.assertEqual(
            registry.format_model({"providerID": "opencode",
                                   "id": "gpt-6.1-sol"}),
            "opencode/gpt-6.1-sol")
        self.assertEqual(registry.format_model(None), "")

    def test_save_model_preserves_the_rest_of_the_config(self):
        self.path.write_text(json.dumps({
            "apps": {"Clock": {"package": "com.crowleysimon.clock"}},
            "max_concurrent": 3,
            "summary_model": "deepseek-v4-pro",
        }))
        ref = registry.save_model("opencode/gpt-6.1-sol#high", self.path)
        self.assertEqual(ref, {"providerID": "opencode", "id": "gpt-6.1-sol",
                               "variant": "high"})
        loaded = registry.load(self.path)
        self.assertEqual(loaded.model, ref)
        self.assertEqual(loaded.max_concurrent, 3)
        self.assertEqual(loaded.summary_model, "deepseek-v4-pro")
        self.assertIn("Clock", loaded.apps)

    def test_save_model_refuses_a_malformed_ref(self):
        for value in ("", "deepseek", "/flash", "deepseek/", None, 5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    registry.save_model(value, self.path)
                self.assertIn("model", str(ctx.exception))

    def test_the_debug_copy_is_the_package_plus_suffix(self):
        self.assertEqual(registry.DEBUG_SUFFIX, ".debug")
        self.assertEqual(registry.debug_package("com.crowleysimon.clock"),
                         "com.crowleysimon.clock.debug")

    def test_auto_answer_defaults_true_and_supports_per_app_override(self):
        self.path.write_text(json.dumps({
            "auto_answer": True,
            "apps": {
                "Clock": {"path": "/tmp/Clock"},
                "Notes": {"path": "/tmp/Notes", "auto_answer": False},
            },
        }), encoding="utf-8")
        reg = registry.load(self.path)
        self.assertTrue(reg.auto_answer)
        self.assertTrue(reg.auto_answer_for("Clock"))
        self.assertFalse(reg.auto_answer_for("Notes"))

        self.path.write_text(json.dumps({"auto_answer": "yes"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            registry.load(self.path)

        self.path.write_text(json.dumps({
            "apps": {"Clock": {"auto_answer": 1}},
        }), encoding="utf-8")
        with self.assertRaises(ValueError):
            registry.load(self.path)

    def test_reviewer_model_save_load_fallback_and_clear(self):
        self.path.write_text(json.dumps({
            "apps": {},
            "model": "deepseek/deepseek-v4-pro",
        }), encoding="utf-8")
        reg = registry.load(self.path)
        self.assertIsNone(reg.reviewer_model)
        self.assertEqual(reg.effective_reviewer_model(), reg.model)

        saved = registry.save_reviewer_model("opencode/gpt-6.1-sol#high", self.path)
        self.assertEqual(saved, {"providerID": "opencode", "id": "gpt-6.1-sol", "variant": "high"})
        reg2 = registry.load(self.path)
        self.assertEqual(reg2.reviewer_model, saved)
        self.assertEqual(reg2.effective_reviewer_model(), saved)
        self.assertEqual(reg2.model, {"providerID": "deepseek", "id": "deepseek-v4-pro"})

        cleared = registry.save_reviewer_model("", self.path)
        self.assertIsNone(cleared)
        reg3 = registry.load(self.path)
        self.assertIsNone(reg3.reviewer_model)
        self.assertEqual(reg3.effective_reviewer_model(), reg3.model)

    def test_concurrent_save_model_and_autopilot_save_config_preserve_keys(self):
        self.path.write_text(json.dumps({
            "apps": {"Clock": {"package": "com.crowleysimon.clock"}},
        }), encoding="utf-8")
        orig_cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.path
        errors = []
        iterations = 40
        try:
            def write_model():
                try:
                    for i in range(iterations):
                        registry.save_model(f"opencode/gpt-6.1-sol#{i}", self.path)
                except BaseException as exc:
                    errors.append(exc)

            def write_autopilot():
                try:
                    for i in range(iterations):
                        autopilot.save_config(
                            autopilot.AutopilotConfig(enabled=bool(i % 2)),
                            self.path,
                        )
                except BaseException as exc:
                    errors.append(exc)

            def write_budget():
                try:
                    for i in range(iterations):
                        budget.save_config(budget.BudgetConfig(proposal_cap=10 + i))
                except BaseException as exc:
                    errors.append(exc)

            threads = [
                threading.Thread(target=write_model),
                threading.Thread(target=write_autopilot),
                threading.Thread(target=write_budget),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            registry.CONFIG_PATH = orig_cfg

        self.assertEqual(errors, [])
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIn("apps", raw)
        self.assertIn("model", raw)
        self.assertIn("autopilot", raw)
        self.assertIn("budget", raw)
        self.assertEqual(raw["model"], f"opencode/gpt-6.1-sol#{iterations - 1}")
        self.assertEqual(raw["autopilot"]["enabled"], bool((iterations - 1) % 2))
        self.assertEqual(raw["budget"]["proposal_cap"], 10 + iterations - 1)
        self.assertEqual(budget._config_path(), orig_cfg)
