#!/usr/bin/env python3
"""Unit tests for midi_cc lv2_preset pad mappings."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ROUTER_STATE", "/tmp/router-test-state.json")

from load_single import (  # noqa: E402
    LV2_PRESET_CC_THRESHOLD,
    build_cc_map,
    parse_midi_cc_entry,
    seed_last_lv2_presets,
    _apply_lv2_preset_cc,
)

PLUGIN = "http://drobilla.net/plugins/mda/EPiano"
BRIGHT = "http://drobilla.net/plugins/mda/presets#EPiano-bright"
MELLOW = "http://drobilla.net/plugins/mda/presets#EPiano-mellow"
SAMPLE_TTL = """@prefix lv2: <http://lv2plug.in/ns/lv2core#> .
@prefix pset: <http://lv2plug.in/ns/ext/presets#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<http://drobilla.net/plugins/mda/presets#EPiano-bright>
	a pset:Preset ;
	lv2:appliesTo <http://drobilla.net/plugins/mda/EPiano> ;
	rdfs:label "Bright" .

<http://drobilla.net/plugins/mda/presets#EPiano-mellow>
	a pset:Preset ;
	lv2:appliesTo <http://drobilla.net/plugins/mda/EPiano> ;
	rdfs:label "Mellow" .
"""


class ParseMidiCcLv2PresetTests(unittest.TestCase):
    def test_parse_lv2_preset_entry(self) -> None:
        parsed = parse_midi_cc_entry({"lv2_preset": "Bright", "label": "Bright"})
        self.assertEqual(parsed.param, "Bright")
        self.assertEqual(parsed.lv2_preset, "Bright")
        self.assertFalse(parsed.pass_through)

    def test_parse_string_param_unchanged(self) -> None:
        parsed = parse_midi_cc_entry("db_16")
        self.assertEqual(parsed.param, "db_16")
        self.assertIsNone(parsed.lv2_preset)


class BuildCcMapLv2PresetTests(unittest.TestCase):
    def test_resolves_labels_into_uris(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "mda.lv2"
            bundle.mkdir()
            (bundle / "EPiano-presets.ttl").write_text(SAMPLE_TTL, encoding="utf-8")
            old = os.environ.get("LV2_PATH")
            os.environ["LV2_PATH"] = tmp
            try:
                cc_map = build_cc_map(
                    {
                        "31": {
                            "uri": PLUGIN,
                            "midi_cc": {
                                "14": {"lv2_preset": "Bright", "label": "Bright"},
                                "15": {"lv2_preset": "Mellow", "label": "Mellow"},
                            },
                        }
                    }
                )
            finally:
                if old is None:
                    os.environ.pop("LV2_PATH", None)
                else:
                    os.environ["LV2_PATH"] = old

        self.assertEqual(cc_map[14].instance, 31)
        self.assertEqual(cc_map[14].lv2_preset, BRIGHT)
        self.assertEqual(cc_map[15].lv2_preset, MELLOW)


class ApplyLv2PresetCcTests(unittest.TestCase):
    def test_ignores_low_values_and_dedupes(self) -> None:
        mapping = mock.Mock(
            instance=31,
            param="Bright",
            lv2_preset=BRIGHT,
        )
        last: dict[int, str] = {}
        with mock.patch("load_single.mod_preset_load") as load:
            _apply_lv2_preset_cc(14, mapping, LV2_PRESET_CC_THRESHOLD - 1, 2, last)
            load.assert_not_called()

            _apply_lv2_preset_cc(14, mapping, 127, 2, last)
            load.assert_called_once_with(31, BRIGHT)
            self.assertEqual(last[31], BRIGHT)

            _apply_lv2_preset_cc(14, mapping, 127, 2, last)
            load.assert_called_once()


class SeedLastLv2PresetsTests(unittest.TestCase):
    def test_seeds_from_plugin_lv2_preset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "mda.lv2"
            bundle.mkdir()
            (bundle / "EPiano-presets.ttl").write_text(SAMPLE_TTL, encoding="utf-8")
            old = os.environ.get("LV2_PATH")
            os.environ["LV2_PATH"] = tmp
            try:
                seeded = seed_last_lv2_presets(
                    {"31": {"uri": PLUGIN, "lv2_preset": "Bright"}}
                )
            finally:
                if old is None:
                    os.environ.pop("LV2_PATH", None)
                else:
                    os.environ["LV2_PATH"] = old
        self.assertEqual(seeded[31], BRIGHT)


if __name__ == "__main__":
    unittest.main()
