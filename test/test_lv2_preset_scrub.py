#!/usr/bin/env python3
"""Unit tests for LV2 preset scrub (LCXL encoder → preset_load)."""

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
    COMMON_CHANNEL,
    FLUIDA_PRESET_CC,
    Lv2PresetEntry,
    Lv2PresetScrubConfig,
    _process_cc_event,
    cc_value_to_preset_index,
    handle_lv2_preset_scrub_cc,
    list_lv2_presets_for_plugin,
    parse_lv2_preset_scrub,
    seed_last_lv2_scrub_indexes,
)

PLUGIN = "https://thewavewarden.com/odin2"

ODIN_TTL = """@prefix lv2: <http://lv2plug.in/ns/lv2core#> .
@prefix pset: <http://lv2plug.in/ns/ext/presets#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<>
	a pset:Preset ;
	lv2:appliesTo <https://thewavewarden.com/odin2> ;
	rdfs:label "Circus Horror Show" ;
	lv2:port [
		lv2:symbol "amplifier_gain" ;
		pset:value 0.7
	] .
"""

ODIN_TTL_B = """@prefix lv2: <http://lv2plug.in/ns/lv2core#> .
@prefix pset: <http://lv2plug.in/ns/ext/presets#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<>
	a pset:Preset ;
	lv2:appliesTo <https://thewavewarden.com/odin2> ;
	rdfs:label "Fresh Breeze" ;
	lv2:port [
		lv2:symbol "amplifier_gain" ;
		pset:value 0.5
	] .
"""


def _cc_msg(control: int, value: int, *, channel: int = COMMON_CHANNEL - 1):
    return mock.Mock(
        type="control_change",
        control=control,
        value=value,
        channel=channel,
    )


class CcIndexTests(unittest.TestCase):
    def test_maps_ends_and_midpoint(self) -> None:
        self.assertEqual(cc_value_to_preset_index(0, 10), 0)
        self.assertEqual(cc_value_to_preset_index(127, 10), 9)
        self.assertEqual(cc_value_to_preset_index(64, 3), 1)


class DiscoverAndParseTests(unittest.TestCase):
    def test_lists_blank_document_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bank = Path(tmp) / "Odin2_Drones.lv2"
            bank.mkdir()
            a = bank / "Circus_Horror_Show.ttl"
            b = bank / "Fresh_Breeze.ttl"
            a.write_text(ODIN_TTL, encoding="utf-8")
            b.write_text(ODIN_TTL_B, encoding="utf-8")
            old = os.environ.get("LV2_PATH")
            os.environ["LV2_PATH"] = tmp
            try:
                found = list_lv2_presets_for_plugin(
                    PLUGIN, bundles=("Odin2_Drones",)
                )
                labels = [label for label, _ in found]
                self.assertEqual(labels, ["Circus Horror Show", "Fresh Breeze"])
                self.assertTrue(found[0][1].startswith("file:"))
                self.assertTrue(found[0][1].endswith("Circus_Horror_Show.ttl"))

                scrub = parse_lv2_preset_scrub(
                    {"lv2_preset_scrub": {"bundle": "Odin2_Drones"}}, PLUGIN
                )
                assert scrub is not None
                self.assertEqual(len(scrub.presets), 2)
                self.assertEqual(scrub.presets[0].label, "Circus Horror Show")
            finally:
                if old is None:
                    os.environ.pop("LV2_PATH", None)
                else:
                    os.environ["LV2_PATH"] = old


class ScrubCcTests(unittest.TestCase):
    def test_loads_mapped_preset(self) -> None:
        uri_a = "file:///tmp/a.ttl"
        uri_b = "file:///tmp/b.ttl"
        scrub = {
            32: Lv2PresetScrubConfig(
                presets=(
                    Lv2PresetEntry("Alpha", uri_a),
                    Lv2PresetEntry("Beta", uri_b),
                    Lv2PresetEntry("Gamma", "file:///tmp/c.ttl"),
                )
            )
        }
        last_index: dict[int, int] = {}
        last_preset: dict[int, str] = {}
        with mock.patch("load_single.mod_preset_load") as load:
            handled = handle_lv2_preset_scrub_cc(
                _cc_msg(FLUIDA_PRESET_CC, 127),
                active_piano=32,
                lv2_preset_scrubs=scrub,
                last_lv2_scrub_index=last_index,
                last_lv2_preset=last_preset,
            )
            self.assertTrue(handled)
            load.assert_called_once_with(32, "file:///tmp/c.ttl")
            self.assertEqual(last_index[32], 2)
            self.assertEqual(last_preset[32], "file:///tmp/c.ttl")

    def test_process_cc_event_routes_scrub(self) -> None:
        seen: list[int] = []

        def scrub_handler(msg) -> bool:
            seen.append(msg.value)
            return True

        last_seen: dict[int, int] = {}
        _process_cc_event(
            _cc_msg(FLUIDA_PRESET_CC, 40),
            cc_mido_channel=COMMON_CHANNEL - 1,
            cc_map={},
            last_seen_midi=last_seen,
            cc_pickup={},
            applied_params={},
            active_piano=32,
            lv2_scrub_handler=scrub_handler,
        )
        self.assertEqual(seen, [40])
        self.assertEqual(last_seen[FLUIDA_PRESET_CC], 40)

    def test_seed_matches_startup_uri(self) -> None:
        uri = "file:///tmp/a.ttl"
        scrubs = {
            32: Lv2PresetScrubConfig(
                presets=(
                    Lv2PresetEntry("Alpha", uri),
                    Lv2PresetEntry("Beta", "file:///tmp/b.ttl"),
                )
            )
        }
        seeded = seed_last_lv2_scrub_indexes({}, scrubs, {32: uri})
        self.assertEqual(seeded[32], 0)


if __name__ == "__main__":
    unittest.main()
