#!/usr/bin/env python3
"""Unit tests for LV2 preset label → URI resolution (no mod-host required)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# load_single creates ROUTER_STATE's parent dir at import time.
os.environ.setdefault("ROUTER_STATE", "/tmp/router-test-state.json")

from load_single import (  # noqa: E402
    _preset_uri_from_ttl,
    find_lv2_preset_uri_by_label,
    resolve_lv2_preset_uri,
)

PLUGIN = "http://drobilla.net/plugins/mda/EPiano"
SAMPLE_TTL = """@prefix lv2: <http://lv2plug.in/ns/lv2core#> .
@prefix pset: <http://lv2plug.in/ns/ext/presets#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<http://drobilla.net/plugins/mda/presets#EPiano-bright>
	a pset:Preset ;
	lv2:appliesTo <http://drobilla.net/plugins/mda/EPiano> ;
	rdfs:label "Bright" ;
	lv2:port [
		lv2:symbol "hardness" ;
		pset:value 1.0
	] .

<http://drobilla.net/plugins/mda/presets#EPiano-mellow>
	a pset:Preset ;
	lv2:appliesTo <http://drobilla.net/plugins/mda/EPiano> ;
	rdfs:label "Mellow" ;
	lv2:port [
		lv2:symbol "hardness" ;
		pset:value 0.0
	] .
"""

BLANK_TTL = """@prefix lv2: <http://lv2plug.in/ns/lv2core#> .
@prefix pset: <http://lv2plug.in/ns/ext/presets#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<>
	a pset:Preset ;
	lv2:appliesTo <http://drobilla.net/plugins/mda/EPiano> ;
	rdfs:label "Blank Doc" ;
	lv2:port [
		lv2:symbol "hardness" ;
		pset:value 0.5
	] .
"""


class Lv2PresetResolveTests(unittest.TestCase):
    def test_parse_ttl_label(self) -> None:
        uri = _preset_uri_from_ttl(SAMPLE_TTL, PLUGIN, "bright")
        self.assertEqual(
            uri, "http://drobilla.net/plugins/mda/presets#EPiano-bright"
        )

    def test_blank_document_subject_uses_file_uri(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ttl = Path(tmp) / "Blank_Doc.ttl"
            ttl.write_text(BLANK_TTL, encoding="utf-8")
            uri = _preset_uri_from_ttl(BLANK_TTL, PLUGIN, "Blank Doc", ttl)
            self.assertEqual(uri, ttl.resolve().as_uri())

    def test_resolve_full_uri_passthrough(self) -> None:
        full = "http://drobilla.net/plugins/mda/presets#EPiano-tremolo"
        self.assertEqual(resolve_lv2_preset_uri(PLUGIN, full), full)

    def test_resolve_label_via_lv2_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "mda.lv2"
            bundle.mkdir()
            (bundle / "EPiano-presets.ttl").write_text(SAMPLE_TTL, encoding="utf-8")
            old = os.environ.get("LV2_PATH")
            os.environ["LV2_PATH"] = tmp
            try:
                found = find_lv2_preset_uri_by_label(PLUGIN, "Mellow")
                self.assertEqual(
                    found, "http://drobilla.net/plugins/mda/presets#EPiano-mellow"
                )
                self.assertEqual(
                    resolve_lv2_preset_uri(PLUGIN, "Mellow"),
                    "http://drobilla.net/plugins/mda/presets#EPiano-mellow",
                )
            finally:
                if old is None:
                    os.environ.pop("LV2_PATH", None)
                else:
                    os.environ["LV2_PATH"] = old


if __name__ == "__main__":
    unittest.main()
