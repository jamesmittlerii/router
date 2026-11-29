#!/usr/bin/env python3
"""Unit tests for LCXL layout parsing (encoder-only, etc.)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lcxl3 import parse_lcxl_layout, resolve_lcxl_cc_lists  # noqa: E402


class LcxlLayoutTests(unittest.TestCase):
    def test_encoder_only_keeps_cc_80(self) -> None:
        """Odin-style lcxl: encoder only must not fall back to factory CCs."""
        raw = {"encoder": [[80]]}
        layout = parse_lcxl_layout(raw)
        self.assertIsNotNone(layout)
        assert layout is not None
        self.assertEqual(layout["encoders"], [[80]])
        self.assertEqual(layout["faders"], [])

        faders, encoders, buttons = resolve_lcxl_cc_lists(raw)
        self.assertEqual(encoders, [80])
        # Empty fader/button groups still fill from factory defaults.
        self.assertEqual(faders, list(range(13, 21)))
        self.assertEqual(buttons, [])

    def test_fader_and_encoder(self) -> None:
        faders, encoders, _buttons = resolve_lcxl_cc_lists(
            {"fader": [13], "encoder": [[80]]}
        )
        self.assertEqual(faders, [13])
        self.assertEqual(encoders, [80])

    def test_empty_object_is_invalid(self) -> None:
        self.assertIsNone(parse_lcxl_layout({}))
        # Missing lcxl -> full factory defaults via resolve.
        faders, encoders, buttons = resolve_lcxl_cc_lists(None)
        self.assertEqual(faders[0], 13)
        self.assertEqual(encoders[0], 21)
        self.assertEqual(buttons, [])


if __name__ == "__main__":
    unittest.main()
