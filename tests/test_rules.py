"""无需启动 AstrBot，直接验证配置与决策规则。"""

import json
import unittest
from pathlib import Path

from tts_config import SettingsReader, capture_segments


class ConfigTests(unittest.TestCase):
    def test_missing_config_matches_schema_defaults(self):
        path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(path.read_text("utf-8-sig"))
        cfg = SettingsReader(self.fail)
        self.assertEqual(cfg.read({}), cfg.read({k: v.get("default") for k, v in schema.items()}))

    def test_regex_cache_tracks_edits_and_is_scoped_to_instance(self):
        warnings = []
        reader = SettingsReader(warnings.append)
        options = {"custom_filter_patterns": ["[", "abc"], "on_demand_patterns": ["SAY"]}
        first = reader.read(options)
        self.assertIs(first.od_patterns, reader.read(options).od_patterns)
        self.assertTrue(first.od_patterns[0].search("say"))
        self.assertFalse(first.patterns[0].search("ABC"))
        options["on_demand_patterns"][0] = "READ"
        updated = reader.read(options)
        self.assertTrue(updated.od_patterns[0].search("read"))
        self.assertFalse(first.od_patterns[0].search("read"))
        self.assertEqual(len(warnings), 1)
        SettingsReader(warnings.append).read(options)
        self.assertEqual(len(warnings), 2)

    def test_agent_hook_uses_same_options_as_settings(self):
        reader = SettingsReader(self.fail)
        for mode in (None, "all", "dedupe", "final", "unknown"):
            for enabled in (None, "false", "1", False):
                raw = {"agent_speech_mode": mode, "enabled": enabled}
                cfg = reader.read(raw)
                self.assertEqual(capture_segments(raw), cfg.enabled and cfg.agent_speech_mode != "all")
