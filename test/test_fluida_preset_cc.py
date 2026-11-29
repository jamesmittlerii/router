#!/usr/bin/env python3
"""Unit tests for Fluida preset CC handling from the LCXL CC path."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ROUTER_STATE", "/tmp/router-test-state.json")

from load_single import (  # noqa: E402
    COMMON_CHANNEL,
    FLUIDA_PRESET_CC,
    FluidaPresetConfig,
    _process_cc_event,
    handle_fluida_preset_cc,
)


def _cc_msg(control: int, value: int, *, channel: int = COMMON_CHANNEL - 1):
    return mock.Mock(
        type="control_change",
        control=control,
        value=value,
        channel=channel,
    )


class FluidaPresetCcTests(unittest.TestCase):
    def test_handle_maps_value_to_preset(self) -> None:
        sent: list[tuple[int, int]] = []
        last: dict[int, int] = {}
        handled = handle_fluida_preset_cc(
            _cc_msg(FLUIDA_PRESET_CC, 28),
            active_piano=30,
            fluida_presets={30: FluidaPresetConfig(preset=28)},
            fluida_instance_ids={30},
            last_fluida_preset_cc=last,
            send_preset=lambda inst, preset: sent.append((inst, preset)),
        )
        self.assertTrue(handled)
        self.assertEqual(sent, [(30, 28)])
        self.assertEqual(last[30], 28)

    def test_process_cc_event_routes_fluida_before_cc_map(self) -> None:
        seen: list[int] = []

        def fluida_handler(msg) -> bool:
            seen.append(msg.value)
            return True

        last_seen: dict[int, int] = {}
        _process_cc_event(
            _cc_msg(FLUIDA_PRESET_CC, 7),
            cc_mido_channel=COMMON_CHANNEL - 1,
            cc_map={},
            last_seen_midi=last_seen,
            cc_pickup={},
            applied_params={},
            active_piano=30,
            fluida_cc_handler=fluida_handler,
        )
        self.assertEqual(seen, [7])
        self.assertEqual(last_seen[FLUIDA_PRESET_CC], 7)

    def test_falls_through_to_lv2_scrub_when_not_fluida(self) -> None:
        scrub_seen: list[int] = []

        def fluida_handler(msg) -> bool:
            return handle_fluida_preset_cc(
                msg,
                active_piano=32,
                fluida_presets={30: FluidaPresetConfig(preset=0)},
                fluida_instance_ids={30},
                last_fluida_preset_cc={},
                send_preset=lambda *_: None,
            )

        def scrub_handler(msg) -> bool:
            scrub_seen.append(msg.value)
            return True

        _process_cc_event(
            _cc_msg(FLUIDA_PRESET_CC, 11),
            cc_mido_channel=COMMON_CHANNEL - 1,
            cc_map={},
            last_seen_midi={},
            cc_pickup={},
            applied_params={},
            active_piano=32,
            fluida_cc_handler=fluida_handler,
            lv2_scrub_handler=scrub_handler,
        )
        self.assertEqual(scrub_seen, [11])


if __name__ == "__main__":
    unittest.main()
