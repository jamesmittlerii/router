#!/usr/bin/env python3
"""
Headless MOD-style pedalboard.json loader for mod-host.
(Single Client Version)

- Reads a pedalboard.json (MOD v2-ish) containing:
  - plugins: { "<id>": { "uri": "...", "controls": {...}, "state": {...} } }
  - connections: [ { "from": "...", "to": "..." }, ... ]

- Talks to mod-host over TCP (default 127.0.0.1:5555) using its text protocol.
- STARTS JACK CLIENT AFTER LOADING to listen for MIDI Program Changes.
- Switches plugins 10-16 based on Program Change 0-6.
- Syncs SL88 keyboard at startup using the SAME client.

Compatibility notes:
- In some mod-host builds, `add "<uri>" <id>` returns `resp <id>` (NOT resp 0).
- Most setters/connect return `resp 0` on success.
- Errors are typically negative (e.g. resp -101).
"""

import json
import os
import re
import socket
import sys
import time
import queue
import threading
import subprocess
import signal
import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import jack
import mido

from external_instrument import ExternalInstrument

from lcxl3 import (
    build_custom_mode_messages,
    build_global_channel_midi_messages,
    resolve_lcxl_cc_lists,
)

# ---- Configuration ----

MOD_HOST = os.environ.get("MOD_HOST", "127.0.0.1")
MOD_PORT = int(os.environ.get("MOD_PORT", "5555"))
TIMEOUT_S = float(os.environ.get("MOD_TIMEOUT", "5.0"))
COMMON_CHANNEL = 2  # User confirmed Channel 2
FLUIDA_URI = "https://github.com/brummer10/Fluida.lv2"
PIANO_PLUGIN_URIS = frozenset(
    {
        "http://sfztools.github.io/sfizz",
        FLUIDA_URI,
        "http://studionumbersix.com/foo/lv2/yc20",
        "http://bristol.sourceforge.net/lv2/vox",
        "https://ho-ro.net/connie/lv2",
        "http://drobilla.net/plugins/mda/EPiano",
         "https://thewavewarden.com/odin2",
        "https://www.modartt.com/lv2/Pianoteq9"
    }
)
SL88_TARGET_ALIAS = "SL-CTRL"
FLUIDA_PRESET_CHANNEL = int(os.environ.get("FLUIDA_PRESET_CHANNEL", "1"))  # 1-16, note channel
FLUIDA_PRESET_CC = int(os.environ.get("FLUIDA_PRESET_CC", "80"))  # CC on COMMON_CHANNEL -> preset
KILL_PC = 50 # set this to a PC to force a shutdown
OUTPUT_GAIN_URI = "http://moddevices.com/plugins/mod-devel/Gain2x2"
OUTPUT_GAIN_PARAM = "Gain"

# Configuration for State Persistence
STATE_FILE = Path(os.environ.get("ROUTER_STATE", "/var/lib/router/last_state.json"))
STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

# Which JACK MIDI source to tap for Program Changes
PROGRAM_TARGET_PORT = os.environ.get(
    "PROGRAM_TARGET_PORT", "@alias:SL-CTRL"
)
LISTEN_PROGRAM_CHANGES = os.environ.get(
    "LISTEN_PROGRAM_CHANGES", "1"
).lower() not in ("0", "false", "no", "off")
FILTER_CHANNEL = None  # Set to 0-15 to filter by channel, or None for all

# MIDI CC input defaults (1-based MIDI channel, matches controller display).
# Override with environment variables or command-line flags.
CC_TARGET_PORT = os.environ.get("CC_TARGET_PORT", "@alias:LCXL3-1-MIDI-Out")
CC_CHANNEL = int(os.environ.get("CC_CHANNEL", str(COMMON_CHANNEL)))  # 1-16
SEND_CONTROLLER_MESSAGES = os.environ.get(
    "SEND_CONTROLLER_MESSAGES", "1"
).lower() not in ("0", "false", "no", "off")
CC_SOFT_TAKEOVER = os.environ.get("CC_SOFT_TAKEOVER", "1").lower() not in (
    "0",
    "false",
    "no",
    "off",
)
CC_PICKUP_THRESHOLD = max(0, min(127, int(os.environ.get("CC_PICKUP_THRESHOLD", "1"))))
CC_STATE_SAVE_DEBOUNCE_S = float(os.environ.get("CC_STATE_SAVE_DEBOUNCE_S", "0.5"))
LCXL_DAW_IN_PORT = os.environ.get("LCXL_DAW_IN_PORT", "")
LCXL_CUSTOM_MODE_SLOT = int(os.environ.get("LCXL_CUSTOM_MODE_SLOT", "0"))

_state_save_lock = threading.Lock()
_last_state_write_mono = 0.0


stop_event = threading.Event()
_shutdown_signal: Optional[int] = None
_log_lock = threading.Lock()


def request_stop(signum, frame):
    # Only set flags here — print() is not async-signal-safe and interleaves
    # badly with main-thread output under systemd/journald.
    global _shutdown_signal
    _shutdown_signal = signum
    stop_event.set()


signal.signal(signal.SIGTERM, request_stop)
signal.signal(signal.SIGINT, request_stop)   # Ctrl-C too


def configure_stdio() -> None:
    """Line-buffer stdout/stderr so journald receives one record per line."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(line_buffering=True, write_through=True)
        except TypeError:
            try:
                reconfigure(line_buffering=True)
            except (OSError, ValueError):
                pass
        except (OSError, ValueError):
            pass


def log(msg: str) -> None:
    """Write one line to stdout; one os.write() per call for live journalctl -f."""
    with _log_lock:
        try:
            os.write(1, (msg + "\n").encode("utf-8", errors="replace"))
        except OSError:
            print(msg, flush=True)


configure_stdio()


# ---- Helper Functions ----

def send_cmd(line: str) -> str:
    """
    Send one mod-host command, return response text (NUL bytes removed).
    """
    data = (line.rstrip("\n") + "\n").encode("utf-8", errors="replace")
    with socket.create_connection((MOD_HOST, MOD_PORT), timeout=TIMEOUT_S) as s:
        s.sendall(data)
        s.shutdown(socket.SHUT_WR)
        resp = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            resp += chunk

    # mod-host may include NUL bytes (you saw this in bash as "ignored null byte")
    resp = resp.replace(b"\x00", b"")
    return resp.decode("utf-8", errors="replace").strip()


def parse_resp(resp: str) -> Optional[int]:
    """
    Parse 'resp <int>' and return the int, else None.
    """
    r = resp.strip().replace("\x00", "")
    if not r.startswith("resp "):
        return None
    parts = r.split()
    if len(parts) < 2:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def expect_nonnegative(resp: str, what: str) -> int:
    """
    Accept any non-negative resp code as success; return code.
    """
    code = parse_resp(resp)
    if code is None:
        raise RuntimeError(f"{what} failed (unparseable): {resp}")
    if code < 0:
        raise RuntimeError(f"{what} failed: {resp}")
    return code


def expect_zero(resp: str, what: str) -> None:
    """
    Success iff resp == 0.
    """
    code = parse_resp(resp)
    if code != 0:
        raise RuntimeError(f"{what} failed: {resp}")


def mod_preload(uri: str, instance_id: int) -> None:
    resp = send_cmd(f'preload "{uri}" {instance_id}')
    code = expect_nonnegative(resp, f'add {instance_id} {uri}')
    # Many builds return the created instance id.
    if code != instance_id:
        print(f"WARNING: add requested id={instance_id} but host returned resp {code}")


def mod_bypass(inst: int, bypass_on: bool) -> None:
    # bypass_on=True  -> "bypass <inst> 1"
    # bypass_on=False -> "bypass <inst> 0"
    resp = send_cmd(f"bypass {inst} {1 if bypass_on else 0}")
    expect_zero(resp, f"bypass {inst}")

def mod_add(uri: str, instance_id: int) -> None:
    resp = send_cmd(f'add "{uri}" {instance_id}')
    code = expect_nonnegative(resp, f'add {instance_id} {uri}')
    # Many builds return the created instance id.
    if code != instance_id:
        print(f"WARNING: add requested id={instance_id} but host returned resp {code}")


def mod_param_set(instance_id: int, symbol: str, value: Any) -> None:
    # param_set expects scalar values; keep as-is (numbers ok)
    resp = send_cmd(f"param_set {instance_id} {symbol} {value}")
    expect_zero(resp, f"param_set {instance_id} {symbol}")


def mod_patch_set(instance_id: int, key: str, value: str) -> None:
    # patch_set expects quoted key and quoted value
    resp = send_cmd(f'patch_set {instance_id} "{key}" "{value}"')
    expect_zero(resp, f"patch_set {instance_id} {key}")


def mod_preset_load(instance_id: int, preset_uri: str) -> None:
    """Load an LV2 preset via mod-host preset_load."""
    resp = send_cmd(f'preset_load {instance_id} "{preset_uri}"')
    expect_zero(resp, f"preset_load {instance_id} {preset_uri}")


def mod_connect(src: str, dst: str) -> None:
    resp = send_cmd(f'connect "{src}" "{dst}"')
    expect_zero(resp, f"connect {src} -> {dst}")


def mod_disconnect_quiet(src: str, dst: str) -> None:
    try:
        send_cmd(f'disconnect "{src}" "{dst}"')
    except Exception as e:
        print(f"Failed to disconnect {src}->{dst}: {e}")


def mod_remove_quiet(instance_id: int) -> None:
    try:
        send_cmd(f"remove {instance_id}")
    except Exception as e:
        print(f"Failed to remove plugin {instance_id}: {e}")


def get_plugin_gain(p: dict[str, Any], fallback: float) -> float:
    """
    Read optional top-level plugin gain from JSON.
    """
    raw = p.get("gain", fallback)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return fallback


@dataclass(frozen=True)
class FluidaPresetConfig:
    preset: int
    bank_msb: int = 0
    bank_lsb: int = 0


@dataclass(frozen=True)
class Lv2PresetEntry:
    label: str
    uri: str


@dataclass(frozen=True)
class Lv2PresetScrubConfig:
    """Ordered LV2 presets scrubbed by CC FLUIDA_PRESET_CC (same knob as Fluida)."""

    presets: tuple[Lv2PresetEntry, ...]


def parse_fluida_preset(p: dict[str, Any]) -> Optional[FluidaPresetConfig]:
    """Read optional preset/bank for Fluida SF2 preset selection."""
    if "preset" not in p:
        return None
    try:
        preset = int(p["preset"])
    except (TypeError, ValueError):
        print(f"[Fluida] Warning: invalid preset value {p.get('preset')!r}, ignoring")
        return None
    preset = max(0, min(127, preset))
    bank_msb = 0
    bank_lsb = 0
    if "bank" in p:
        try:
            bank_msb = max(0, min(127, int(p["bank"])))
        except (TypeError, ValueError):
            print(f"[Fluida] Warning: invalid bank value {p.get('bank')!r}, using 0")
    if "bank_lsb" in p:
        try:
            bank_lsb = max(0, min(127, int(p["bank_lsb"])))
        except (TypeError, ValueError):
            print(f"[Fluida] Warning: invalid bank_lsb value {p.get('bank_lsb')!r}, using 0")
    return FluidaPresetConfig(preset=preset, bank_msb=bank_msb, bank_lsb=bank_lsb)


def _parse_scrub_bundle_filter(raw: Any) -> Optional[tuple[str, ...]]:
    if not isinstance(raw, dict):
        return None
    bundles: list[str] = []
    if "bundle" in raw:
        bundle = raw.get("bundle")
        if isinstance(bundle, str) and bundle.strip():
            bundles.append(bundle.strip())
    if "bundles" in raw:
        items = raw.get("bundles")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str) and item.strip():
                    bundles.append(item.strip())
    return tuple(bundles) if bundles else None


def parse_lv2_preset_scrub(
    p: dict[str, Any], plugin_uri: str
) -> Optional[Lv2PresetScrubConfig]:
    """
    Build an LV2 preset scrub list from plugin JSON.

    ``lv2_preset_scrub`` forms:
    - ``true`` — every preset for the plugin under LV2_PATH
    - ``[\"Label\", ...]`` — curated labels (order preserved)
    - ``{\"bundle\": \"Odin2_Drones\"}`` / ``{\"bundles\": [...]}`` — discover,
      filtered to TTL paths containing those substrings
    """
    if "lv2_preset_scrub" not in p:
        return None
    raw = p.get("lv2_preset_scrub")
    if raw is False or raw is None:
        return None

    if isinstance(raw, list):
        entries: list[Lv2PresetEntry] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                continue
            uri = resolve_lv2_preset_uri(plugin_uri, item.strip())
            if uri is None or uri in seen:
                continue
            seen.add(uri)
            entries.append(Lv2PresetEntry(label=item.strip(), uri=uri))
        if not entries:
            print(
                f"[LV2 scrub] Warning: no resolvable labels in lv2_preset_scrub "
                f"for {plugin_uri}"
            )
            return None
        return Lv2PresetScrubConfig(presets=tuple(entries))

    bundles: Optional[tuple[str, ...]] = None
    if isinstance(raw, dict):
        bundles = _parse_scrub_bundle_filter(raw)
        if bundles is None and raw:
            print(
                f"[LV2 scrub] Warning: lv2_preset_scrub object needs "
                f"'bundle'/'bundles' (got keys {sorted(raw)}); discovering all"
            )
    elif raw is not True:
        print(
            f"[LV2 scrub] Warning: invalid lv2_preset_scrub {raw!r} "
            f"for {plugin_uri}, ignoring"
        )
        return None

    discovered = list_lv2_presets_for_plugin(plugin_uri, bundles=bundles)
    if not discovered:
        scope = f" (bundles={bundles})" if bundles else ""
        print(
            f"[LV2 scrub] Warning: no presets found for {plugin_uri}{scope}"
        )
        return None
    return Lv2PresetScrubConfig(
        presets=tuple(Lv2PresetEntry(label=label, uri=uri) for label, uri in discovered)
    )


def build_fluida_preset_messages(
    config: FluidaPresetConfig,
    *,
    channel: int,
) -> list[bytes]:
    """Bank select (CC 0/32) + program change for Fluida preset selection."""
    ch = channel & 0x0F
    return [
        bytes([0xB0 | ch, 0, config.bank_msb]),
        bytes([0xB0 | ch, 32, config.bank_lsb]),
        bytes([0xC0 | ch, config.preset]),
    ]


def fluida_midi_in_port(instance: int) -> str:
    return expand_port(f"{instance}:MIDI_IN")


def sfizz_control_port(instance: int) -> str:
    return expand_port(f"{instance}:control")


def expand_port(port: str) -> str:
    """
    Convert pedalboard shorthand "40:out_left" to mod-host "effect_40:out_left".
    Leave system:*, mod-host:* etc untouched.
    """
    if ":" in port:
        left, right = port.split(":", 1)
        if left.isdigit():
            return f"effect_{left}:{right}"
    return port


@dataclass(frozen=True)
class CcParamMapping:
    instance: int
    param: str
    min_val: float = 0.0
    max_val: float = 1.0
    pass_through: bool = False
    default_midi: int = 0
    # Resolved LV2 preset URI; when set, CC selects this preset (press / high value).
    lv2_preset: Optional[str] = None


# CC value at/above which a momentary lv2_preset mapping fires (buttons send 0/127).
LV2_PRESET_CC_THRESHOLD = 64


@dataclass(frozen=True)
class ParsedMidiCcEntry:
    param: str
    min_val: float = 0.0
    max_val: float = 1.0
    pass_through: bool = False
    default_midi: int = 0
    lv2_preset: Optional[str] = None  # label or URI from JSON (unresolved)


def parse_midi_cc_entry(raw: Any) -> ParsedMidiCcEntry:
    """Parse a midi_cc map value (symbol string or mapping object)."""
    if isinstance(raw, str):
        return ParsedMidiCcEntry(param=raw)
    if isinstance(raw, dict):
        if raw.get("lv2_preset"):
            preset_ref = str(raw["lv2_preset"]).strip()
            if not preset_ref:
                raise ValueError("lv2_preset must be a non-empty string")
            label = raw.get("label") or preset_ref
            return ParsedMidiCcEntry(param=str(label), lv2_preset=preset_ref)
        if raw.get("pass_through"):
            label = raw.get("label") or raw.get("param") or raw.get("symbol")
            if not label:
                raise ValueError("pass_through midi_cc entry needs 'label'")
            try:
                default_midi = int(raw.get("default", 0))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid default in midi_cc entry: {raw}") from exc
            return ParsedMidiCcEntry(
                param=str(label),
                min_val=0.0,
                max_val=127.0,
                pass_through=True,
                default_midi=max(0, min(127, default_midi)),
            )
        param = raw.get("param") or raw.get("symbol")
        if not param:
            raise ValueError("midi_cc entry dict needs 'param', 'symbol', or 'lv2_preset'")
        try:
            min_val = float(raw.get("min", 0.0))
            max_val = float(raw.get("max", 1.0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid min/max in midi_cc entry: {raw}") from exc
        return ParsedMidiCcEntry(param=str(param), min_val=min_val, max_val=max_val)
    raise ValueError(f"unsupported midi_cc entry type: {type(raw).__name__}")


def build_cc_map(plugins: dict[str, Any]) -> dict[int, CcParamMapping]:
    """Build MIDI CC number -> plugin param mapping from plugin midi_cc sections."""
    cc_map: dict[int, CcParamMapping] = {}
    for sid, plugin in plugins.items():
        if not isinstance(plugin, dict):
            continue
        midi_cc = plugin.get("midi_cc")
        if not isinstance(midi_cc, dict) or not midi_cc:
            continue
        inst = int(sid)
        plugin_uri = plugin.get("uri") if isinstance(plugin.get("uri"), str) else ""
        for cc_key, entry in midi_cc.items():
            try:
                cc_num = int(cc_key)
                parsed = parse_midi_cc_entry(entry)
            except (TypeError, ValueError) as exc:
                print(f"Warning: skipping midi_cc {sid}[{cc_key!r}]: {exc}")
                continue
            resolved_preset: Optional[str] = None
            if parsed.lv2_preset is not None:
                if not plugin_uri:
                    print(
                        f"Warning: skipping midi_cc {sid}[{cc_key!r}]: "
                        "lv2_preset needs plugin uri"
                    )
                    continue
                resolved_preset = resolve_lv2_preset_uri(plugin_uri, parsed.lv2_preset)
                if resolved_preset is None:
                    print(
                        f"Warning: skipping midi_cc {sid}[{cc_key!r}]: "
                        f"could not resolve lv2_preset {parsed.lv2_preset!r}"
                    )
                    continue
            param = parsed.param
            if cc_num in cc_map:
                prev = cc_map[cc_num]
                print(
                    f"Warning: CC {cc_num} remapped {prev.instance}:{prev.param}"
                    f" -> {inst}:{param}"
                )
            if parsed.pass_through:
                param = cc_param_key(cc_num)
            cc_map[cc_num] = CcParamMapping(
                inst,
                param,
                parsed.min_val,
                parsed.max_val,
                pass_through=parsed.pass_through,
                default_midi=parsed.default_midi,
                lv2_preset=resolved_preset,
            )
    return cc_map


def midi_cc_to_param(midi_val: int, mapping: CcParamMapping) -> float:
    """Scale 7-bit MIDI (0-127) to plugin param range."""
    t = max(0, min(127, midi_val)) / 127.0
    return mapping.min_val + (mapping.max_val - mapping.min_val) * t


def param_to_midi(param_val: float, mapping: CcParamMapping) -> int:
    """Scale plugin param to nearest 7-bit MIDI value."""
    span = mapping.max_val - mapping.min_val
    if span <= 0.0:
        return 0
    t = (float(param_val) - mapping.min_val) / span
    return max(0, min(127, round(t * 127.0)))


@dataclass
class CcPickupState:
    armed: bool = False
    last_midi: Optional[int] = None
    target_midi: int = 0


def seed_applied_params(plugins: dict[str, Any]) -> dict[tuple[int, str], float]:
    """Collect startup control values from pedalboard JSON."""
    applied: dict[tuple[int, str], float] = {}
    for sid, plugin in plugins.items():
        if not isinstance(plugin, dict):
            continue
        inst = int(sid)
        controls = plugin.get("controls") or {}
        if isinstance(controls, dict):
            for symbol, val in controls.items():
                try:
                    applied[(inst, str(symbol))] = float(val)
                except (TypeError, ValueError):
                    continue
        midi_cc = plugin.get("midi_cc")
        if not isinstance(midi_cc, dict):
            continue
        for cc_key, entry in midi_cc.items():
            try:
                parsed = parse_midi_cc_entry(entry)
            except (TypeError, ValueError):
                continue
            if not parsed.pass_through:
                continue
            try:
                cc_num = int(cc_key)
            except (TypeError, ValueError):
                continue
            applied[(inst, cc_param_key(cc_num))] = float(parsed.default_midi)
    return applied


def cc_param_key(cc_num: int) -> str:
    return f"cc_{cc_num}"


def init_cc_pickup(
    cc_map: dict[int, CcParamMapping],
    applied_params: dict[tuple[int, str], float],
) -> dict[int, CcPickupState]:
    pickup: dict[int, CcPickupState] = {}
    for cc, mapping in cc_map.items():
        param_val = applied_params.get(
            (mapping.instance, mapping.param),
            float(mapping.default_midi) if mapping.pass_through else mapping.min_val,
        )
        pickup[cc] = CcPickupState(
            armed=False,
            target_midi=param_to_midi(param_val, mapping),
        )
    return pickup


def reset_pickup_for_instance(
    instance: int,
    cc_map: dict[int, CcParamMapping],
    applied_params: dict[tuple[int, str], float],
    cc_pickup: dict[int, CcPickupState],
) -> list[int]:
    """Re-arm soft takeover for CCs mapped to this plugin instance."""
    reset_ccs: list[int] = []
    for cc, mapping in cc_map.items():
        if mapping.instance != instance:
            continue
        if mapping.lv2_preset is not None:
            # Discrete preset pads: no soft-takeover target.
            continue
        param_val = applied_params.get(
            (mapping.instance, mapping.param),
            float(mapping.default_midi) if mapping.pass_through else mapping.min_val,
        )
        cc_pickup[cc] = CcPickupState(
            armed=False,
            target_midi=param_to_midi(param_val, mapping),
        )
        reset_ccs.append(cc)
    return reset_ccs


def pickup_should_apply(
    state: CcPickupState,
    midi_val: int,
    threshold: int = CC_PICKUP_THRESHOLD,
) -> bool:
    """Return True when the fader has caught the current param value."""
    if state.armed:
        return True

    target = state.target_midi
    if abs(midi_val - target) <= threshold:
        return True

    prev = state.last_midi
    if prev is not None and (
        (prev <= target <= midi_val) or (midi_val <= target <= prev)
    ):
        return True

    return False


def instances_with_cc_maps(cc_map: dict[int, CcParamMapping]) -> set[int]:
    return {mapping.instance for mapping in cc_map.values()}


def mapped_param_keys(cc_map: dict[int, CcParamMapping]) -> set[tuple[int, str]]:
    return {(mapping.instance, mapping.param) for mapping in cc_map.values()}


def build_plugin_controls_snapshot(
    applied_params: dict[tuple[int, str], float],
    cc_map: dict[int, CcParamMapping],
) -> dict[str, dict[str, float]]:
    """Snapshot only params referenced by midi_cc mappings."""
    snapshot: dict[str, dict[str, float]] = {}
    for mapping in cc_map.values():
        val = applied_params.get((mapping.instance, mapping.param))
        if val is None:
            continue
        inst_key = str(mapping.instance)
        snapshot.setdefault(inst_key, {})[mapping.param] = val
    return snapshot


def load_router_state() -> tuple[Optional[int], dict[str, dict[str, float]]]:
    if not STATE_FILE.exists():
        return None, {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[State] Warning: Failed to load state file: {e}")
        return None, {}
    restored = data.get("last_active_piano")
    plugin_controls = data.get("plugin_controls", {})
    if not isinstance(plugin_controls, dict):
        plugin_controls = {}
    return restored, plugin_controls


def normalize_restored_piano(
    restored: Any, piano_ids: list[int]
) -> Optional[int]:
    """Validate/coerce saved active piano against the current pedalboard."""
    if restored is None:
        return None
    try:
        inst = int(restored)
    except (TypeError, ValueError):
        print(f"[State] Warning: invalid last_active_piano {restored!r}, ignoring")
        return None
    if inst not in piano_ids:
        print(
            f"[State] Warning: last_active_piano {inst} not in current"
            f" pedalboard pianos {sorted(piano_ids)}, ignoring"
        )
        return None
    return inst


def merge_saved_plugin_controls(
    applied_params: dict[tuple[int, str], float],
    saved_controls: dict[str, Any],
    cc_map: dict[int, CcParamMapping],
) -> list[tuple[int, str, float]]:
    """Overlay saved midi_cc param values onto applied_params. Returns applied triples."""
    mapped = mapped_param_keys(cc_map)
    restored: list[tuple[int, str, float]] = []
    for inst_key, params in saved_controls.items():
        if not isinstance(params, dict):
            continue
        try:
            inst = int(inst_key)
        except (TypeError, ValueError):
            continue
        for symbol, val in params.items():
            sym = str(symbol)
            if (inst, sym) not in mapped:
                continue
            try:
                fval = float(val)
            except (TypeError, ValueError):
                continue
            applied_params[(inst, sym)] = fval
            restored.append((inst, sym, fval))
    return restored


def save_router_state(
    last_active_piano: Optional[int],
    applied_params: dict[tuple[int, str], float],
    cc_map: dict[int, CcParamMapping],
    *,
    force: bool = False,
) -> None:
    global _last_state_write_mono
    if not cc_map:
        payload: dict[str, Any] = {"last_active_piano": last_active_piano}
    else:
        payload = {
            "last_active_piano": last_active_piano,
            "plugin_controls": build_plugin_controls_snapshot(applied_params, cc_map),
        }

    now = time.monotonic()
    with _state_save_lock:
        if (
            not force
            and CC_STATE_SAVE_DEBOUNCE_S > 0
            and (now - _last_state_write_mono) < CC_STATE_SAVE_DEBOUNCE_S
        ):
            return
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps(payload), encoding="utf-8")
            _last_state_write_mono = now
        except Exception as e:
            print(f"[State] Failed to save state file: {e}")

# ---- JACK MIDI Handling ----

JACK_CLIENT_NAME = "Router_Loader"
JACK_OPEN_RETRIES = 5
JACK_OPEN_RETRY_DELAY_S = 0.5

event_q: "queue.Queue[bytes]" = queue.Queue(maxsize=2048)  # Program Change (SL88)
cc_event_q: "queue.Queue[bytes]" = queue.Queue(maxsize=2048)  # Control Change (LCXL3)
send_q: "queue.Queue[bytes]" = queue.Queue(maxsize=128)   # Outgoing (SL88 sync)
fluida_send_q: "queue.Queue[bytes]" = queue.Queue(maxsize=128)  # Outgoing (Fluida preset)
lcxl_send_q: "queue.Queue[bytes]" = queue.Queue(maxsize=64)  # Outgoing (LCXL3 SysEx)
cc_forward_q: "queue.Queue[bytes]" = queue.Queue(maxsize=256)  # Outgoing (SFZ CC pass-through)


def _enqueue_incoming_midi(
    port: jack.Port,
    target: "queue.Queue[bytes]",
) -> None:
    for _offset, data in port.incoming_midi_events():
        try:
            target.put_nowait(bytes(data))
        except queue.Full:
            pass


def _flush_outgoing_midi(
    out_port: jack.Port,
    source: "queue.Queue[bytes]",
) -> None:
    out_port.clear_buffer()
    while True:
        try:
            msg = source.get_nowait()
            out_port.write_midi_event(0, msg)
        except queue.Empty:
            break


def _jack_process(
    _frames: int,
    inp: jack.Port,
    cc_inp: jack.Port,
    outp: jack.Port,
    preset_outp: jack.Port,
    lcxl_outp: jack.Port,
    cc_forward_outp: jack.Port,
) -> None:
    _enqueue_incoming_midi(inp, event_q)
    _enqueue_incoming_midi(cc_inp, cc_event_q)
    _flush_outgoing_midi(outp, send_q)
    _flush_outgoing_midi(preset_outp, fluida_send_q)
    _flush_outgoing_midi(lcxl_outp, lcxl_send_q)
    _flush_outgoing_midi(cc_forward_outp, cc_forward_q)


def _open_jack_client_once(externals=()) -> tuple[
    jack.Client,
    jack.Port,
    jack.Port,
    jack.Port,
    jack.Port,
    jack.Port,
    jack.Port,
]:
    c = jack.Client(JACK_CLIENT_NAME, no_start_server=True)
    inp = c.midi_inports.register("input")
    cc_inp = c.midi_inports.register("cc_input")
    outp = c.midi_outports.register("output")
    preset_outp = c.midi_outports.register("preset_out")
    lcxl_outp = c.midi_outports.register("lcxl_out")
    cc_forward_outp = c.midi_outports.register("cc_forward_out")

    for external in externals:
        external.register(c)

    @c.set_process_callback
    def process(frames):
        for external in externals:
            external.process(frames, inp)
        _jack_process(
            frames,
            inp,
            cc_inp,
            outp,
            preset_outp,
            lcxl_outp,
            cc_forward_outp,
        )

    return c, inp, cc_inp, outp, preset_outp, lcxl_outp, cc_forward_outp


def _log_jack_open_retry(attempt: int, exc: Exception) -> None:
    print(
        f"JACK client '{JACK_CLIENT_NAME}' unavailable"
        f" (attempt {attempt}/{JACK_OPEN_RETRIES}): {exc}"
    )
    time.sleep(JACK_OPEN_RETRY_DELAY_S)


def create_jack_client(externals=()) -> tuple[
    jack.Client,
    jack.Port,
    jack.Port,
    jack.Port,
    jack.Port,
    jack.Port,
    jack.Port,
]:
    """Open the router JACK MIDI client (retries if a stale client name lingers)."""
    last_err: Optional[Exception] = None
    for attempt in range(1, JACK_OPEN_RETRIES + 1):
        try:
            return _open_jack_client_once(externals)
        except jack.JackOpenError as exc:
            last_err = exc
            if attempt < JACK_OPEN_RETRIES:
                _log_jack_open_retry(attempt, exc)
    raise RuntimeError(
        f"Could not open JACK client '{JACK_CLIENT_NAME}' after"
        f" {JACK_OPEN_RETRIES} attempts: {last_err}"
    ) from last_err


def decode_mido(event_bytes: bytes):
    """Decode raw MIDI bytes into a mido Message if possible."""
    try:
        return mido.Message.from_bytes(event_bytes)
    except ValueError:
        return None


def send_fluida_preset(
    jack_client: jack.Client,
    preset_out: jack.Port,
    instance: int,
    config: FluidaPresetConfig,
    jack_midi_connections: list[tuple[jack.Port, jack.Port]],
    *,
    channel: int = FLUIDA_PRESET_CHANNEL,
) -> None:
    """Connect preset_out to Fluida MIDI_IN and queue bank select + program change."""
    dest_name = fluida_midi_in_port(instance)
    dest = jack_client.get_port_by_name(dest_name)
    if dest is None:
        print(f"[Fluida] Warning: port '{dest_name}' not found; preset not sent")
        return

    for src, dst in reversed(jack_midi_connections):
        if src is preset_out:
            try:
                jack_client.disconnect(src, dst)
                jack_midi_connections.remove((src, dst))
            except jack.JackError as e:
                print(f"[Fluida] Failed to disconnect {src.name}->{dst.name}: {e}")

    try:
        jack_client.connect(preset_out, dest)
        jack_midi_connections.append((preset_out, dest))
    except jack.JackError as e:
        print(f"[Fluida] Failed to connect {preset_out.name} -> {dest_name}: {e}")
        return

    mido_ch = channel - 1
    for msg_bytes in build_fluida_preset_messages(config, channel=mido_ch):
        fluida_send_q.put(msg_bytes)
    bank_note = f", bank MSB={config.bank_msb}" if config.bank_msb else ""
    if config.bank_lsb:
        bank_note += f" LSB={config.bank_lsb}"
    print(
        f"[Fluida] Queued preset {config.preset}{bank_note}"
        f" on ch{channel} -> instance {instance}"
    )


def connect_jack_midi_source(
    jack_client: jack.Client,
    port_spec: str,
    dest_port: jack.Port,
    jack_midi_connections: list[tuple[jack.Port, jack.Port]],
) -> None:
    """Connect a JACK MIDI capture port to one of our input ports."""
    try:
        if port_spec.startswith("@alias:"):
            alias = port_spec[len("@alias:") :].strip()
            src_port = (
                find_midi_port_by_alias(jack_client, alias, is_output=True)
                if alias
                else None
            )
        else:
            src_port = jack_client.get_port_by_name(port_spec)
        if src_port:
            jack_client.connect(src_port, dest_port)
            jack_midi_connections.append((src_port, dest_port))
            print(f"Connected {port_spec} ({src_port.name}) -> {dest_port.name}")
        else:
            print(f"Warning: Could not find MIDI source '{port_spec}'")
    except jack.JackError as e:
        print(f"Connection error ({port_spec}): {e}")


def find_midi_port_by_alias(
    jack_client: jack.Client,
    needle: str,
    *,
    is_output: Optional[bool] = None,
) -> Optional[jack.Port]:
    needle_lower = needle.lower()
    for entry in jack_client.get_ports():
        port = (
            jack_client.get_port_by_name(entry)
            if isinstance(entry, str)
            else entry
        )
        if port is None:
            continue
        if is_output is not None and bool(port.is_output) != is_output:
            continue
        for alias in port.aliases:
            if needle_lower in alias.lower():
                return port
    return None


def resolve_lcxl_daw_in_port(jack_client: jack.Client) -> Optional[jack.Port]:
    if LCXL_DAW_IN_PORT:
        return jack_client.get_port_by_name(LCXL_DAW_IN_PORT)
    return find_midi_port_by_alias(jack_client, "DAW-In")


def connect_lcxl_daw_in(
    jack_client: jack.Client,
    lcxl_out: jack.Port,
    jack_midi_connections: list[tuple[jack.Port, jack.Port]],
) -> None:
    dest = resolve_lcxl_daw_in_port(jack_client)
    if dest is None:
        print(
            "[LCXL3] Warning: DAW-In port not found;"
            " set LCXL_DAW_IN_PORT or connect lcxl_out manually"
        )
        return
    try:
        jack_client.connect(lcxl_out, dest)
        jack_midi_connections.append((lcxl_out, dest))
        print(f"[LCXL3] Connected {lcxl_out.name} -> {dest.name}")
    except jack.JackError as e:
        print(f"[LCXL3] Failed to connect {lcxl_out.name} -> {dest.name}: {e}")


def queue_lcxl_sysex(payload: bytes, label: str) -> None:
    lcxl_send_q.put(payload)
    print(f"[LCXL3] Queued {label} ({len(payload)} bytes)")


def connect_cc_forward_target(
    jack_client: jack.Client,
    cc_forward_out: jack.Port,
    instance: int,
    jack_midi_connections: list[tuple[jack.Port, jack.Port]],
) -> None:
    dest_name = sfizz_control_port(instance)
    dest = jack_client.get_port_by_name(dest_name)
    if dest is None:
        print(f"[SFZ CC] Warning: port '{dest_name}' not found; CC not forwarded")
        return

    for src, dst in reversed(jack_midi_connections):
        if src is cc_forward_out:
            try:
                jack_client.disconnect(src, dst)
                jack_midi_connections.remove((src, dst))
            except jack.JackError as e:
                print(
                    f"[SFZ CC] Failed to disconnect {src.name}->{dst.name}: {e}"
                )

    try:
        jack_client.connect(cc_forward_out, dest)
        jack_midi_connections.append((cc_forward_out, dest))
        print(f"[SFZ CC] Connected {cc_forward_out.name} -> {dest_name}")
    except jack.JackError as e:
        print(f"[SFZ CC] Failed to connect {cc_forward_out.name} -> {dest_name}: {e}")


def queue_cc_forward(
    cc_num: int,
    midi_val: int,
    *,
    channel: int = COMMON_CHANNEL,
) -> None:
    status = 0xB0 | (channel - 1)
    cc_forward_q.put(bytes([status, cc_num & 0x7F, midi_val & 0x7F]))


def send_initial_sfz_cc_values(
    instance: int,
    plugin: dict[str, Any],
    applied_params: dict[tuple[int, str], float],
) -> None:
    midi_cc = plugin.get("midi_cc")
    if not isinstance(midi_cc, dict):
        return
    for cc_key, entry in midi_cc.items():
        try:
            cc_num = int(cc_key)
            parsed = parse_midi_cc_entry(entry)
        except (TypeError, ValueError):
            continue
        if not parsed.pass_through:
            continue
        saved = applied_params.get((instance, cc_param_key(cc_num)))
        midi_val = int(saved) if saved is not None else parsed.default_midi
        midi_val = max(0, min(127, midi_val))
        queue_cc_forward(cc_num, midi_val)
        print(
            f"[SFZ CC] Queued initial CC {cc_num}={midi_val} -> instance {instance}"
        )


def configure_lcxl_for_plugin(
    session: "RouterSession",
    instance: int,
) -> None:
    if session.jack_client is None or session.lcxl_out_port is None:
        return

    plugin = session.plugins.get(str(instance))
    if not isinstance(plugin, dict):
        return
    if not isinstance(plugin.get("lcxl"), dict):
        return

    symbol = plugin.get("symbol") or str(instance)
    name = str(symbol)[:14]
    labels: dict[int, str] = {}
    midi_cc = plugin.get("midi_cc")
    if isinstance(midi_cc, dict):
        for cc_key, entry in midi_cc.items():
            try:
                cc_num = int(cc_key)
            except (TypeError, ValueError):
                continue
            if isinstance(entry, dict):
                label = (
                    entry.get("label")
                    or entry.get("lv2_preset")
                    or entry.get("param")
                    or entry.get("symbol")
                )
                if label:
                    labels[cc_num] = str(label)
            elif isinstance(entry, str):
                labels[cc_num] = entry

    # Preset scrub knob (CC FLUIDA_PRESET_CC) — Fluida SF2 or LV2 preset list.
    if instance in session.fluida_presets or instance in session.lv2_preset_scrubs:
        labels.setdefault(FLUIDA_PRESET_CC, "Preset")

    faders, flat_encoders, buttons = resolve_lcxl_cc_lists(plugin.get("lcxl"))

    messages = build_custom_mode_messages(
        name,
        faders=faders,
        encoders=flat_encoders,
        buttons=buttons,
        channel=COMMON_CHANNEL,
        slot=LCXL_CUSTOM_MODE_SLOT,
        labels=labels,
    )
    for page_idx, sysex in enumerate(messages):
        queue_lcxl_sysex(sysex, f"custom mode page {page_idx} for {symbol}")
    for idx, msg in enumerate(build_global_channel_midi_messages(COMMON_CHANNEL)):
        queue_lcxl_sysex(msg, f"LCXL3 global MIDI channel {COMMON_CHANNEL} ({idx + 1})")

    uri = plugin.get("uri")
    if uri == "http://sfztools.github.io/sfizz":
        if session.cc_forward_out_port is not None:
            connect_cc_forward_target(
                session.jack_client,
                session.cc_forward_out_port,
                instance,
                session.jack_midi_connections,
            )
        send_initial_sfz_cc_values(instance, plugin, session.applied_params)


def disconnect_jack_midi_connections(
    jack_client: jack.Client,
    jack_midi_connections: list[tuple[jack.Port, jack.Port]],
) -> None:
    for src, dst in reversed(jack_midi_connections):
        try:
            jack_client.disconnect(src, dst)
            log(f"Disconnected JACK {src.name} -> {dst.name}")
        except jack.JackError as e:
            print(f"Failed to disconnect JACK {src.name}->{dst.name}: {e}")


def close_jack_client(jack_client: Optional[jack.Client], activated: bool) -> None:
    if jack_client is None:
        return
    if activated:
        try:
            jack_client.deactivate()
        except Exception as e:
            print(f"JACK deactivate failed: {e}")
    try:
        jack_client.close()
    except Exception as e:
        print(f"JACK close failed: {e}")


def sweep_stale_plugins(plugin_ids: list[int]) -> None:
    """Remove leftover mod-host instances from an unclean prior run."""
    if not plugin_ids:
        return
    print("== Sweeping stale mod-host plugins ==")
    for inst in reversed(plugin_ids):
        try:
            resp = send_cmd(f"remove {inst}")
            code = parse_resp(resp)
            if code is not None and code >= 0:
                print(f"  Removed stale plugin {inst}")
        except Exception:
            pass


def cleanup_session(
    *,
    loaded_ids: list[int],
    active_connections: list[tuple[str, str]],
    jack_midi_connections: list[tuple[jack.Port, jack.Port]],
    jack_client: Optional[jack.Client],
    jack_activated: bool,
    persist_state_fn: Optional[Callable[..., None]] = None,
) -> None:
    log("== Cleaning Up Session ==")

    if persist_state_fn is not None:
        try:
            persist_state_fn(force=True)
        except Exception:
            pass

    if jack_client is not None:
        disconnect_jack_midi_connections(jack_client, jack_midi_connections)
        close_jack_client(jack_client, jack_activated)

    for src, dst in reversed(active_connections):
        log(f"Disconnecting {src} -> {dst}")
        mod_disconnect_quiet(src, dst)

    for inst in reversed(loaded_ids):
        log(f"Removing plugin {inst}")
        mod_remove_quiet(inst)


def _pop_cc_event() -> Optional[bytes]:
    try:
        return cc_event_q.get_nowait()
    except queue.Empty:
        return None


def _is_cc_channel_control_change(msg, cc_mido_channel: int) -> bool:
    return (
        msg is not None
        and msg.type == "control_change"
        and msg.channel == cc_mido_channel
    )


def _get_or_create_cc_pickup(
    cc_pickup: dict[int, CcPickupState], control: int
) -> CcPickupState:
    state = cc_pickup.get(control)
    if state is None:
        state = CcPickupState()
        cc_pickup[control] = state
    return state


def _cc_soft_takeover_allows(
    state: CcPickupState,
    control: int,
    midi_val: int,
    cc_channel: int,
) -> bool:
    """Return False when soft takeover blocks applying this CC."""
    if not CC_SOFT_TAKEOVER:
        return True
    if not pickup_should_apply(state, midi_val):
        state.last_midi = midi_val
        return False
    if not state.armed:
        state.armed = True
        print(
            f"🎚️  CC ch{cc_channel} cc={control} pickup"
            f" (target={state.target_midi}, fader={midi_val})"
        )
    return True


def _apply_lv2_preset_cc(
    control: int,
    mapping: CcParamMapping,
    midi_val: int,
    cc_channel: int,
    last_lv2_preset: dict[int, str],
) -> None:
    """Load an LV2 preset from a high CC value (button press / fader up)."""
    assert mapping.lv2_preset is not None
    if midi_val < LV2_PRESET_CC_THRESHOLD:
        return
    if last_lv2_preset.get(mapping.instance) == mapping.lv2_preset:
        return
    try:
        mod_preset_load(mapping.instance, mapping.lv2_preset)
    except Exception as e:
        print(
            f"Failed CC ch{cc_channel} cc={control}"
            f" -> preset_load {mapping.instance} {mapping.lv2_preset}: {e}"
        )
        return
    last_lv2_preset[mapping.instance] = mapping.lv2_preset
    print(
        f"🎹  CC ch{cc_channel} cc={control}"
        f" -> preset_load {mapping.instance} {mapping.param}"
        f" ({mapping.lv2_preset})"
    )


def _apply_cc_to_plugin(
    control: int,
    mapping: CcParamMapping,
    midi_val: int,
    state: CcPickupState,
    applied_params: dict[tuple[int, str], float],
    cc_channel: int,
    persist_state: Optional[Callable[..., None]] = None,
    last_lv2_preset: Optional[dict[int, str]] = None,
) -> None:
    if mapping.lv2_preset is not None:
        if last_lv2_preset is None:
            last_lv2_preset = {}
        _apply_lv2_preset_cc(
            control, mapping, midi_val, cc_channel, last_lv2_preset
        )
        return

    if mapping.pass_through:
        queue_cc_forward(control, midi_val)
        applied_params[(mapping.instance, mapping.param)] = float(midi_val)
        state.target_midi = midi_val
        print(
            f"🎚️  CC ch{cc_channel} cc={control}"
            f" -> sfizz {mapping.instance} CC {control}={midi_val}"
        )
        if persist_state is not None:
            persist_state()
        return

    param_val = midi_cc_to_param(midi_val, mapping)
    try:
        mod_param_set(mapping.instance, mapping.param, param_val)
    except Exception as e:
        print(
            f"Failed CC ch{cc_channel} cc={control}"
            f" -> {mapping.instance}:{mapping.param}: {e}"
        )
        return

    applied_params[(mapping.instance, mapping.param)] = param_val
    state.target_midi = midi_val

    print(
        f"🎚️  CC ch{cc_channel} cc={control}"
        f" -> {mapping.instance}:{mapping.param}={param_val:.3f}"
    )
    if persist_state is not None:
        persist_state()


def _process_cc_event(
    msg,
    *,
    cc_mido_channel: int,
    cc_map: dict[int, CcParamMapping],
    last_seen_midi: dict[int, int],
    cc_pickup: dict[int, CcPickupState],
    applied_params: dict[tuple[int, str], float],
    active_piano: Optional[int],
    persist_state: Optional[Callable[..., None]] = None,
    last_lv2_preset: Optional[dict[int, str]] = None,
    fluida_cc_handler: Optional[Callable[[Any], bool]] = None,
    lv2_scrub_handler: Optional[Callable[[Any], bool]] = None,
) -> None:
    if not _is_cc_channel_control_change(msg, cc_mido_channel):
        return

    # Preset scrub CC (Fluida SF2 or LV2 preset_load) must run before cc_map:
    # CC 80 is usually unmapped, and draining the queue would otherwise drop it.
    if msg.control == FLUIDA_PRESET_CC and (
        fluida_cc_handler is not None or lv2_scrub_handler is not None
    ):
        if last_seen_midi.get(msg.control) == msg.value:
            return
        last_seen_midi[msg.control] = msg.value
        if fluida_cc_handler is not None and fluida_cc_handler(msg):
            return
        if lv2_scrub_handler is not None and lv2_scrub_handler(msg):
            return
        return

    mapping = cc_map.get(msg.control)
    if mapping is None:
        return
    if active_piano is not None and mapping.instance != active_piano:
        return
    if last_seen_midi.get(msg.control) == msg.value:
        return

    last_seen_midi[msg.control] = msg.value
    state = _get_or_create_cc_pickup(cc_pickup, msg.control)
    display_channel = cc_mido_channel + 1
    if mapping.lv2_preset is None and not _cc_soft_takeover_allows(
        state, msg.control, msg.value, display_channel
    ):
        return

    state.last_midi = msg.value
    _apply_cc_to_plugin(
        msg.control,
        mapping,
        msg.value,
        state,
        applied_params,
        display_channel,
        persist_state,
        last_lv2_preset,
    )


def drain_cc_events(
    last_seen_midi: dict[int, int],
    cc_map: dict[int, CcParamMapping],
    applied_params: dict[tuple[int, str], float],
    cc_pickup: dict[int, CcPickupState],
    active_piano: Optional[int],
    persist_state: Optional[Callable[..., None]] = None,
    *,
    cc_channel: int = CC_CHANNEL,
    last_lv2_preset: Optional[dict[int, str]] = None,
    fluida_cc_handler: Optional[Callable[[Any], bool]] = None,
    lv2_scrub_handler: Optional[Callable[[Any], bool]] = None,
) -> None:
    """Apply control changes on the configured MIDI channel via mod-host."""
    if (
        not cc_map
        and fluida_cc_handler is None
        and lv2_scrub_handler is None
    ):
        return

    cc_mido_channel = cc_channel - 1
    while True:
        data = _pop_cc_event()
        if data is None:
            break
        _process_cc_event(
            decode_mido(data),
            cc_mido_channel=cc_mido_channel,
            cc_map=cc_map,
            last_seen_midi=last_seen_midi,
            cc_pickup=cc_pickup,
            applied_params=applied_params,
            active_piano=active_piano,
            persist_state=persist_state,
            last_lv2_preset=last_lv2_preset,
            fluida_cc_handler=fluida_cc_handler,
            lv2_scrub_handler=lv2_scrub_handler,
        )


def handle_fluida_preset_cc(
    msg,
    *,
    active_piano: Optional[int],
    fluida_presets: dict[int, FluidaPresetConfig],
    fluida_instance_ids: set[int],
    last_fluida_preset_cc: dict[int, int],
    send_preset: Callable[[int, int], None],
    source: str = "input",
) -> bool:
    """Apply a COMMON_CHANNEL CC as a Fluida preset change. Returns True if handled."""
    if msg.type != "control_change":
        return False
    if msg.control != FLUIDA_PRESET_CC:
        return False

    ch = msg.channel + 1
    print(
        f"[Fluida CC] CC{FLUIDA_PRESET_CC} value={msg.value} on ch{ch}"
        f" ({source})"
    )

    if msg.channel != COMMON_CHANNEL - 1:
        print(f"[Fluida CC] Ignoring: expected ch{COMMON_CHANNEL}")
        return True

    if active_piano is None:
        print("[Fluida CC] Ignoring: no active piano")
        return False

    if active_piano not in fluida_instance_ids:
        # Let LV2 preset scrub (same CC) claim this when configured.
        return False

    if active_piano not in fluida_presets:
        print(
            f"[Fluida CC] Ignoring: Fluida instance {active_piano}"
            " has no preset config in pedalboard"
        )
        return True

    preset = max(0, min(127, msg.value))
    if last_fluida_preset_cc.get(active_piano) == preset:
        print(
            f"[Fluida CC] Preset {preset} unchanged for instance"
            f" {active_piano}, skipping"
        )
        return True

    last_fluida_preset_cc[active_piano] = preset
    send_preset(active_piano, preset)
    print(
        f"🎹 FLUIDA PRESET CC ch{COMMON_CHANNEL} cc={FLUIDA_PRESET_CC}"
        f" -> instance {active_piano} preset={preset}"
    )
    return True


def handle_lv2_preset_scrub_cc(
    msg,
    *,
    active_piano: Optional[int],
    lv2_preset_scrubs: dict[int, Lv2PresetScrubConfig],
    last_lv2_scrub_index: dict[int, int],
    last_lv2_preset: Optional[dict[int, str]] = None,
    source: str = "input",
) -> bool:
    """Map COMMON_CHANNEL CC to an LV2 preset_load index. Returns True if handled."""
    if msg.type != "control_change":
        return False
    if msg.control != FLUIDA_PRESET_CC:
        return False

    ch = msg.channel + 1
    print(
        f"[LV2 scrub] CC{FLUIDA_PRESET_CC} value={msg.value} on ch{ch}"
        f" ({source})"
    )

    if msg.channel != COMMON_CHANNEL - 1:
        print(f"[LV2 scrub] Ignoring: expected ch{COMMON_CHANNEL}")
        return True

    if active_piano is None:
        print("[LV2 scrub] Ignoring: no active piano")
        return False

    scrub = lv2_preset_scrubs.get(active_piano)
    if scrub is None or not scrub.presets:
        return False

    index = cc_value_to_preset_index(msg.value, len(scrub.presets))
    if last_lv2_scrub_index.get(active_piano) == index:
        print(
            f"[LV2 scrub] Index {index} unchanged for instance"
            f" {active_piano}, skipping"
        )
        return True

    entry = scrub.presets[index]
    try:
        mod_preset_load(active_piano, entry.uri)
    except Exception as e:
        print(
            f"[LV2 scrub] preset_load {active_piano} {entry.label!r} failed: {e}"
        )
        return True

    last_lv2_scrub_index[active_piano] = index
    if last_lv2_preset is not None:
        last_lv2_preset[active_piano] = entry.uri
    print(
        f"🎹 LV2 PRESET SCRUB ch{COMMON_CHANNEL} cc={FLUIDA_PRESET_CC}"
        f" -> instance {active_piano} [{index + 1}/{len(scrub.presets)}] "
        f"{entry.label}"
    )
    return True


def drain_fluida_preset_cc_events(
    event_queue: "queue.Queue[bytes]",
    *,
    source: str,
    active_piano: Optional[int],
    fluida_presets: dict[int, FluidaPresetConfig],
    fluida_instance_ids: set[int],
    last_fluida_preset_cc: dict[int, int],
    send_preset: Callable[[int, int], None],
) -> None:
    """Check a JACK MIDI queue for Fluida preset CC messages."""
    while True:
        try:
            data = event_queue.get_nowait()
        except queue.Empty:
            break

        msg = decode_mido(data)
        if msg is None:
            continue

        handle_fluida_preset_cc(
            msg,
            active_piano=active_piano,
            fluida_presets=fluida_presets,
            fluida_instance_ids=fluida_instance_ids,
            last_fluida_preset_cc=last_fluida_preset_cc,
            send_preset=send_preset,
            source=source,
        )

# ---- Main ----

@dataclass
class RouterSession:
    plugins: dict[str, Any]
    connections: list[dict[str, str]]
    cc_map: dict[int, CcParamMapping]
    applied_params: dict[tuple[int, str], float]
    restored_piano: Optional[int]
    cc_mapped_instances: set[int]
    plugin_ids: list[int]
    program_target_port: str = PROGRAM_TARGET_PORT
    listen_program_changes: bool = LISTEN_PROGRAM_CHANGES
    cc_target_port: str = CC_TARGET_PORT
    cc_channel: int = CC_CHANNEL
    send_controller_messages: bool = SEND_CONTROLLER_MESSAGES
    piano_ids: list[int] = field(default_factory=list)
    active_piano: Optional[int] = None
    program_gains: dict[int, float] = field(default_factory=dict)
    fluida_presets: dict[int, FluidaPresetConfig] = field(default_factory=dict)
    fluida_instance_ids: set[int] = field(default_factory=set)
    lv2_preset_scrubs: dict[int, Lv2PresetScrubConfig] = field(default_factory=dict)
    output_gain_instance: Optional[int] = None
    output_gain_default: float = 0.0
    loaded_ids: list[int] = field(default_factory=list)
    active_connections: list[tuple[str, str]] = field(default_factory=list)
    jack_midi_connections: list[tuple[jack.Port, jack.Port]] = field(
        default_factory=list
    )
    jack_client: Optional[jack.Client] = None
    jack_activated: bool = False
    in_port: Optional[jack.Port] = None
    cc_in_port: Optional[jack.Port] = None
    out_port: Optional[jack.Port] = None
    preset_out_port: Optional[jack.Port] = None
    lcxl_out_port: Optional[jack.Port] = None
    cc_forward_out_port: Optional[jack.Port] = None
    no_midi_connect: bool = False
    externals: dict[int, ExternalInstrument] = field(default_factory=dict)
    fallback_piano: Optional[int] = None


@dataclass
class MidiListenerState:
    last_prog: Optional[int] = None
    last_seen_midi: dict[int, int] = field(default_factory=dict)
    last_fluida_preset_cc: dict[int, int] = field(default_factory=dict)
    last_lv2_scrub_index: dict[int, int] = field(default_factory=dict)
    last_lv2_preset: dict[int, str] = field(default_factory=dict)


def midi_channel_arg(value: str) -> int:
    try:
        channel = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer from 1 to 16") from exc
    if not 1 <= channel <= 16:
        raise argparse.ArgumentTypeError("must be between 1 and 16")
    return channel


def load_pedalboard_from_argv() -> tuple[
    dict[str, Any], bool, bool, str, bool, str, int, bool
]:
    parser = argparse.ArgumentParser(
        description="Load a pedalboard.json into mod-host."
    )
    parser.add_argument(
        "--no-midi-connect",
        action="store_true",
        help=(
            "Do not auto-connect JACK MIDI ports or sync the SL88. "
            "The loader will keep running with MIDI wiring left manual."
        ),
    )
    parser.add_argument(
        "--skip-state",
        action="store_true",
        help="Do not load the saved router state from ROUTER_STATE for this run.",
    )
    parser.add_argument(
        "--program-source",
        default=PROGRAM_TARGET_PORT,
        help=(
            "JACK MIDI source for Program Change messages. Accepts a full port"
            " name or @alias:text. Default: PROGRAM_TARGET_PORT or"
            " @alias:SL-CTRL."
        ),
    )
    program_group = parser.add_mutually_exclusive_group()
    program_group.add_argument(
        "--program-changes",
        dest="listen_program_changes",
        action="store_true",
        help="Enable the Program Change listener.",
    )
    program_group.add_argument(
        "--no-program-changes",
        dest="listen_program_changes",
        action="store_false",
        help="Disable the Program Change listener and its JACK connection.",
    )
    parser.set_defaults(listen_program_changes=LISTEN_PROGRAM_CHANGES)
    parser.add_argument(
        "--cc-source",
        default=CC_TARGET_PORT,
        help=(
            "JACK MIDI source for mapped CC messages. Accepts a full port name"
            " or @alias:text. Default: CC_TARGET_PORT or"
            " @alias:LCXL3-1-MIDI-Out."
        ),
    )
    parser.add_argument(
        "--cc-channel",
        type=midi_channel_arg,
        default=CC_CHANNEL,
        help="MIDI channel for mapped CC messages (1-16). Default: CC_CHANNEL or 2.",
    )
    controller_group = parser.add_mutually_exclusive_group()
    controller_group.add_argument(
        "--send-controller-messages",
        dest="send_controller_messages",
        action="store_true",
        help="Enable outbound SL88 sync and LCXL setup messages.",
    )
    controller_group.add_argument(
        "--no-controller-messages",
        dest="send_controller_messages",
        action="store_false",
        help="Disable outbound SL88 sync and LCXL setup messages.",
    )
    parser.set_defaults(send_controller_messages=SEND_CONTROLLER_MESSAGES)
    parser.add_argument("pedalboard_json", help="Path to pedalboard.json")
    args = parser.parse_args()

    pb_path = Path(args.pedalboard_json)
    try:
        program_source = args.program_source.strip()
        if not program_source:
            parser.error("--program-source must not be empty")
        cc_source = args.cc_source.strip()
        if not cc_source:
            parser.error("--cc-source must not be empty")
        return (
            json.loads(pb_path.read_text(encoding="utf-8")),
            args.no_midi_connect,
            args.skip_state,
            program_source,
            args.listen_program_changes,
            cc_source,
            args.cc_channel,
            args.send_controller_messages,
        )
    except FileNotFoundError:
        print(f"Error: File not found: {pb_path}")
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"Error: Invalid JSON in {pb_path}: {e}")
        sys.exit(1)


def init_router_session(
    pb: dict[str, Any],
    *,
    skip_state: bool = False,
    program_target_port: str = PROGRAM_TARGET_PORT,
    listen_program_changes: bool = LISTEN_PROGRAM_CHANGES,
    cc_target_port: str = CC_TARGET_PORT,
    cc_channel: int = CC_CHANNEL,
    send_controller_messages: bool = SEND_CONTROLLER_MESSAGES,
) -> tuple[RouterSession, list[tuple[int, str, float]]]:
    plugins: dict[str, Any] = pb.get("plugins", {})
    connections: list[dict[str, str]] = pb.get("connections", [])
    if not program_target_port:
        raise ValueError("Program Change source must not be empty")
    if not cc_target_port:
        raise ValueError("CC source must not be empty")
    if not 1 <= cc_channel <= 16:
        raise ValueError("CC channel must be between 1 and 16")
    cc_map = build_cc_map(plugins)
    applied_params = seed_applied_params(plugins)
    if skip_state:
        print("[State] Skipping saved router state")
        restored_piano, saved_plugin_controls = None, {}
    else:
        restored_piano, saved_plugin_controls = load_router_state()
    restored_cc = merge_saved_plugin_controls(
        applied_params, saved_plugin_controls, cc_map
    )
    session = RouterSession(
        plugins=plugins,
        connections=connections,
        cc_map=cc_map,
        applied_params=applied_params,
        restored_piano=restored_piano,
        cc_mapped_instances=instances_with_cc_maps(cc_map),
        plugin_ids=sorted(int(sid) for sid in plugins.keys()),
        program_target_port=program_target_port,
        listen_program_changes=listen_program_changes,
        cc_target_port=cc_target_port,
        cc_channel=cc_channel,
        send_controller_messages=send_controller_messages,
    )
    configs = list(pb.get("external_instruments", []))
    if pb.get("external_instrument"):
        configs.insert(0, pb["external_instrument"])
    for config in configs:
        external = ExternalInstrument(config)
        if external.program in (*session.plugin_ids, *session.externals, KILL_PC):
            raise ValueError(f"External program {external.program} is already in use")
        session.externals[external.program] = external
        session.program_gains[external.program] = external.gain
    return session, restored_cc


def find_output_gain_config(plugins: dict[str, Any]) -> tuple[Optional[int], float]:
    for sid, plugin in plugins.items():
        if not isinstance(plugin, dict):
            continue
        if plugin.get("uri") != OUTPUT_GAIN_URI:
            continue

        default = 0.0
        out_controls = plugin.get("controls", {})
        if isinstance(out_controls, dict):
            try:
                default = float(out_controls.get(OUTPUT_GAIN_PARAM, 0.0))
            except (TypeError, ValueError):
                default = 0.0
        return int(sid), default
    return None, 0.0


def load_pedalboard_plugins(session: RouterSession) -> None:
    for sid in sorted(session.plugins.keys(), key=lambda x: int(x)):
        p = session.plugins[sid]
        raw_uri = p.get("uri", "")
        uri = raw_uri.strip() if isinstance(raw_uri, str) else raw_uri
        if isinstance(raw_uri, str) and uri != raw_uri:
            p["uri"] = uri
            print(f"Warning: trimmed whitespace from plugin {sid} uri")
        inst = int(sid)
        if uri in PIANO_PLUGIN_URIS:
            session.piano_ids.append(inst)
            session.program_gains[inst] = get_plugin_gain(
                p, session.output_gain_default
            )

        if uri == FLUIDA_URI:
            session.fluida_instance_ids.add(inst)
            preset_cfg = parse_fluida_preset(p)
            if preset_cfg is not None:
                session.fluida_presets[inst] = preset_cfg

        if isinstance(uri, str) and uri:
            scrub_cfg = parse_lv2_preset_scrub(p, uri)
            if scrub_cfg is not None:
                session.lv2_preset_scrubs[inst] = scrub_cfg
                print(
                    f"[LV2 scrub] Instance {inst}: {len(scrub_cfg.presets)} presets "
                    f"on CC {FLUIDA_PRESET_CC}"
                )

        print(f"== add {inst} {uri}")
        try:
            mod_add(uri, inst)
            session.loaded_ids.append(inst)
        except Exception as e:
            print(f"Failed to add plugin {inst}: {e}")


def _apply_plugin_patch_state(inst: int, state: dict[str, Any]) -> None:
    for key, val in state.items():
        print(f"== patch_set {inst} {key} = {val}")
        try:
            mod_patch_set(inst, key, str(val))
        except Exception as e:
            print(f"Failed patch_set {inst} {key}: {e}")


def _looks_like_uri(value: str) -> bool:
    return "://" in value or value.startswith("file:") or value.startswith("urn:")


def lv2_search_paths() -> list[Path]:
    """Directories that may contain LV2 bundles (same defaults as most hosts)."""
    raw = os.environ.get("LV2_PATH", "").strip()
    parts = [p for p in raw.split(os.pathsep) if p] if raw else [
        "/usr/lib/lv2",
        "/usr/local/lib/lv2",
        str(Path.home() / ".lv2"),
    ]
    return [Path(p).expanduser() for p in parts]


_PRESET_BLOCK_RE = re.compile(
    # Subject may be <> (blank document URI, common in Zynthian/Odin banks).
    r"<([^>]*)>\s*"
    r"(?:a|rdf:type)\s+[^;]*pset:Preset[^;]*;"
    r"(.*?)"
    r"(?=\n\s*<|\Z)",
    re.DOTALL,
)
_APPLIES_TO_RE = re.compile(r"lv2:appliesTo\s+<([^>\s]+)>")
_LABEL_RE = re.compile(r'(?:rdfs:label|doap:name)\s+"([^"]+)"')


def _preset_subject_uri(subject: str, ttl_path: Optional[Path]) -> Optional[str]:
    """Resolve a TTL preset subject; blank <> becomes the file:// document URI."""
    cleaned = subject.strip()
    if cleaned:
        return cleaned
    if ttl_path is None:
        return None
    try:
        return ttl_path.resolve().as_uri()
    except OSError:
        return None


def _iter_presets_in_ttl(
    text: str, plugin_uri: str, ttl_path: Optional[Path] = None
) -> list[tuple[str, str]]:
    """Return (label, preset_uri) pairs in *text* that apply to *plugin_uri*."""
    found: list[tuple[str, str]] = []
    for match in _PRESET_BLOCK_RE.finditer(text):
        preset_uri = _preset_subject_uri(match.group(1), ttl_path)
        if preset_uri is None:
            continue
        body = match.group(2)
        applies = _APPLIES_TO_RE.search(body)
        if applies is None or applies.group(1) != plugin_uri:
            continue
        label_m = _LABEL_RE.search(body)
        if label_m is None:
            continue
        found.append((label_m.group(1), preset_uri))
    return found


def _preset_uri_from_ttl(
    text: str,
    plugin_uri: str,
    label: str,
    ttl_path: Optional[Path] = None,
) -> Optional[str]:
    """Return preset URI whose label matches (case-insensitive) for plugin_uri."""
    wanted = label.casefold()
    for preset_label, preset_uri in _iter_presets_in_ttl(text, plugin_uri, ttl_path):
        if preset_label.casefold() == wanted:
            return preset_uri
    return None


def _ttl_matches_bundle_filter(ttl: Path, bundles: Optional[tuple[str, ...]]) -> bool:
    if not bundles:
        return True
    path_str = str(ttl)
    return any(bundle in path_str for bundle in bundles)


def find_lv2_preset_uri_by_label(plugin_uri: str, label: str) -> Optional[str]:
    """Scan LV2_PATH bundles for a pset:Preset with matching rdfs:label."""
    for root in lv2_search_paths():
        if not root.is_dir():
            continue
        try:
            ttl_files = root.rglob("*.ttl")
        except OSError:
            continue
        for ttl in ttl_files:
            try:
                text = ttl.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "pset:Preset" not in text or plugin_uri not in text:
                continue
            found = _preset_uri_from_ttl(text, plugin_uri, label, ttl)
            if found is not None:
                return found
    return None


def list_lv2_presets_for_plugin(
    plugin_uri: str,
    *,
    bundles: Optional[tuple[str, ...]] = None,
) -> list[tuple[str, str]]:
    """
    Discover all LV2 presets for *plugin_uri* under LV2_PATH.

    Returns (label, uri) sorted by label (case-insensitive). Optional *bundles*
    restricts matches to TTL paths containing any of the given substrings
    (e.g. ``(\"Odin2_Drones\",)``).
    """
    by_uri: dict[str, str] = {}
    for root in lv2_search_paths():
        if not root.is_dir():
            continue
        try:
            ttl_files = root.rglob("*.ttl")
        except OSError:
            continue
        for ttl in ttl_files:
            if not _ttl_matches_bundle_filter(ttl, bundles):
                continue
            try:
                text = ttl.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "pset:Preset" not in text or plugin_uri not in text:
                continue
            for label, uri in _iter_presets_in_ttl(text, plugin_uri, ttl):
                by_uri.setdefault(uri, label)
    return sorted(
        ((label, uri) for uri, label in by_uri.items()),
        key=lambda item: item[0].casefold(),
    )


def cc_value_to_preset_index(value: int, count: int) -> int:
    """Map MIDI CC 0–127 onto a preset list index."""
    if count <= 0:
        return 0
    if count == 1:
        return 0
    clamped = max(0, min(127, int(value)))
    return int(round(clamped * (count - 1) / 127))


def resolve_lv2_preset_uri(plugin_uri: str, preset_ref: Any) -> Optional[str]:
    """
    Resolve a pedalboard lv2_preset value to a full preset URI.

    Accepts a full URI or a preset label as shown by `lv2info` (e.g. \"Bright\").
    """
    if preset_ref is None:
        return None
    if not isinstance(preset_ref, str):
        print(
            f"[LV2 preset] Warning: lv2_preset must be a string "
            f"(got {type(preset_ref).__name__}), ignoring"
        )
        return None
    ref = preset_ref.strip()
    if not ref:
        return None
    if _looks_like_uri(ref):
        return ref
    found = find_lv2_preset_uri_by_label(plugin_uri, ref)
    if found is None:
        print(
            f"[LV2 preset] Could not resolve label {ref!r} for {plugin_uri}; "
            "use a full preset URI from the plugin's presets.ttl / lv2info"
        )
        return None
    return found


def parse_lv2_preset(p: dict[str, Any]) -> Optional[str]:
    """Read optional top-level lv2_preset (URI or label) from a plugin entry."""
    if "lv2_preset" not in p:
        return None
    uri = p.get("uri", "")
    plugin_uri = uri.strip() if isinstance(uri, str) else ""
    if not plugin_uri:
        print("[LV2 preset] Warning: lv2_preset set but plugin uri missing")
        return None
    return resolve_lv2_preset_uri(plugin_uri, p.get("lv2_preset"))


def _apply_plugin_lv2_preset(inst: int, plugin: dict[str, Any]) -> None:
    preset_uri = parse_lv2_preset(plugin)
    if preset_uri is None:
        return
    print(f"== preset_load {inst} {preset_uri}")
    try:
        mod_preset_load(inst, preset_uri)
    except Exception as e:
        print(f"Failed preset_load {inst} {preset_uri}: {e}")


def _apply_plugin_controls(
    inst: int,
    controls: dict[str, Any],
    applied_params: dict[tuple[int, str], float],
) -> None:
    for symbol, val in controls.items():
        sym = str(symbol)
        effective = applied_params.get((inst, sym), val)
        print(f"== param_set {inst} {sym} {effective}")
        try:
            mod_param_set(inst, sym, effective)
            try:
                applied_params[(inst, sym)] = float(effective)
            except (TypeError, ValueError):
                pass
        except Exception as e:
            print(f"Failed param_set {inst} {sym}: {e}")


def _resolve_bypass_for_piano(
    inst: int,
    bypass_on: bool,
    restored_piano: Optional[int],
    piano_ids: list[int],
) -> bool:
    if restored_piano is None or inst not in piano_ids:
        return bypass_on
    return inst != restored_piano


def _apply_plugin_bypass(
    inst: int,
    bypass_on: bool,
    piano_ids: list[int],
) -> bool:
    """Apply bypass and return True if this instance became the active piano."""
    print(f"== bypass {inst} {1 if bypass_on else 0}")
    try:
        mod_bypass(inst, bypass_on)
    except Exception as e:
        print(f"Failed bypass {inst}: {e}")
        return False
    return not bypass_on and inst in piano_ids


def apply_pedalboard_state(session: RouterSession) -> None:
    print("== Applying State & Controls ==")
    for sid in sorted(session.plugins.keys(), key=lambda x: int(x)):
        p = session.plugins[sid]
        inst = int(sid)

        state = p.get("state", {}) or {}
        _apply_plugin_patch_state(inst, state)

        # LV2 factory/user presets first; optional controls can override after.
        _apply_plugin_lv2_preset(inst, p)

        controls = p.get("controls", {}) or {}
        _apply_plugin_controls(inst, controls, session.applied_params)

        if "bypass" not in p:
            continue

        bypass_on = _resolve_bypass_for_piano(
            inst,
            bool(p["bypass"]),
            session.restored_piano,
            session.piano_ids,
        )
        if _apply_plugin_bypass(inst, bypass_on, session.piano_ids):
            session.active_piano = inst


def print_restored_state(
    restored_piano: Optional[int],
    restored_cc: list[tuple[int, str, float]],
) -> None:
    if restored_piano is not None:
        print(f"[State] Restored last active piano: {restored_piano}")
    for inst, symbol, fval in restored_cc:
        print(f"[State] Restored CC param {inst}:{symbol}={fval}")


def print_startup_piano_status(active_piano: Optional[int]) -> None:
    if active_piano is not None:
        print(f"[Startup] Active piano: {active_piano}")
        return
    print(
        "[Startup] Warning: No active piano (all pianos bypassed)."
        " Send a Program Change to select one."
    )


def apply_startup_output_gain(session: RouterSession) -> None:
    if session.output_gain_instance is None or session.active_piano is None:
        return
    startup_gain = session.program_gains.get(
        session.active_piano, session.output_gain_default
    )
    print(f"== output gain for {session.active_piano}: {startup_gain} dB")
    try:
        mod_param_set(
            session.output_gain_instance, OUTPUT_GAIN_PARAM, startup_gain
        )
    except Exception as e:
        print(f"Failed output gain set for {session.active_piano}: {e}")


def connect_pedalboard_ports(
    connections: list[dict[str, str]],
    jack_client: Optional[jack.Client] = None,
) -> list[tuple[str, str]]:
    active_connections: list[tuple[str, str]] = []
    print("== Connecting Ports ==")
    for c in connections:
        src = resolve_connection_port(c["from"], jack_client)
        dst = resolve_connection_port(c["to"], jack_client)
        print(f"== connect {src} -> {dst}")
        try:
            mod_connect(src, dst)
            active_connections.append((src, dst))
        except Exception as e:
            print(f"Failed connect {src}->{dst}: {e}")
    return active_connections


def resolve_connection_port(port: str, jack_client: Optional[jack.Client]) -> str:
    if not port.startswith("@alias:"):
        return expand_port(port)
    if jack_client is None:
        raise RuntimeError(f"cannot resolve JACK alias without a JACK client: {port}")

    alias = port[len("@alias:") :].strip()
    if not alias:
        raise ValueError("empty JACK alias in pedalboard connection")

    resolved = find_midi_port_by_alias(jack_client, alias)
    if resolved is None:
        raise RuntimeError(f"could not resolve JACK alias '{alias}'")

    aliases = ", ".join(resolved.aliases)
    print(f"Resolved {port} -> {resolved.name} ({aliases})")
    return resolved.name


def maybe_send_fluida_preset(
    session: RouterSession,
    instance: int,
    preset: Optional[int] = None,
) -> None:
    if session.jack_client is None or session.preset_out_port is None:
        return
    base = session.fluida_presets.get(instance)
    if base is None:
        for src, dst in reversed(session.jack_midi_connections):
            if src is not session.preset_out_port:
                continue
            try:
                session.jack_client.disconnect(src, dst)
                session.jack_midi_connections.remove((src, dst))
            except jack.JackError:
                pass
        return
    config = FluidaPresetConfig(
        preset=base.preset if preset is None else preset,
        bank_msb=base.bank_msb,
        bank_lsb=base.bank_lsb,
    )
    send_fluida_preset(
        session.jack_client,
        session.preset_out_port,
        instance,
        config,
        session.jack_midi_connections,
    )


def sync_sl88_to_active_piano(session: RouterSession) -> None:
    if session.active_piano is None:
        return
    if (
        session.jack_client is None
        or session.out_port is None
        or session.in_port is None
    ):
        return

    print(
        f"[SL88 Sync] Attempting to sync SL88 to active piano"
        f" {session.active_piano}..."
    )
    src_name = session.out_port.name
    sl_dest = find_midi_port_by_alias(
        session.jack_client, SL88_TARGET_ALIAS, is_output=False
    )
    if sl_dest is None:
        print("[SL88 Sync] SL-CTRL destination unavailable")
        maybe_send_fluida_preset(session, session.active_piano)
        return
    dst_name = sl_dest.name

    if dst_name == session.in_port.name:
        print(
            f"[SL88 Sync] ERROR: Refusing to connect {src_name} -> {dst_name}"
            " (self-loop)"
        )
        maybe_send_fluida_preset(session, session.active_piano)
        return

    try:
        if not session.out_port.is_connected_to(sl_dest):
            session.jack_client.connect(session.out_port, sl_dest)
            session.jack_midi_connections.append((session.out_port, sl_dest))
            print(f"[SL88 Sync] Connected {src_name} -> {dst_name}")

        status = 0xC0 | (COMMON_CHANNEL - 1)
        msg_bytes = bytes([status, session.active_piano])
        send_q.put(msg_bytes)
        print(
            f"[SL88 Sync] Queued ONE-SHOT Program Change: {session.active_piano}"
            f" on Ch{COMMON_CHANNEL} (Hex: {msg_bytes.hex()})"
        )
    except Exception as e:
        print(f"[SL88 Sync] Failed: {e}")

    maybe_send_fluida_preset(session, session.active_piano)


def setup_midi_input_listeners(session: RouterSession) -> None:
    if session.jack_client is None or session.in_port is None:
        return

    if session.listen_program_changes:
        print("Starting JACK MIDI listener for Program Changes...")
        print(f"Program Change source: {session.program_target_port}")
        print(f"Listening on: {session.jack_client.name}:input")
        connect_jack_midi_source(
            session.jack_client,
            session.program_target_port,
            session.in_port,
            session.jack_midi_connections,
        )
    else:
        print("Program Change listener disabled")

    print(
        f"Listening for Control Changes from {session.cc_target_port}"
        f" on ch{session.cc_channel}..."
    )
    print(f"Listening on: {session.jack_client.name}:cc_input")
    if session.cc_map:
        for cc_num in sorted(session.cc_map):
            m = session.cc_map[cc_num]
            kind = "pass-through" if m.pass_through else "param"
            print(f"  CC {cc_num} -> {m.instance}:{m.param} ({kind})")
        takeover = "on" if CC_SOFT_TAKEOVER else "off"
        print(f"  Soft takeover: {takeover} (threshold={CC_PICKUP_THRESHOLD})")
        connect_jack_midi_source(
            session.jack_client,
            session.cc_target_port,
            session.cc_in_port,
            session.jack_midi_connections,
        )
    else:
        print("  (no plugin midi_cc mappings in pedalboard)")

    has_lcxl_config = any(
        isinstance(plugin, dict) and isinstance(plugin.get("lcxl"), dict)
        for plugin in session.plugins.values()
    )
    if (
        session.send_controller_messages
        and has_lcxl_config
        and session.lcxl_out_port is not None
    ):
        connect_lcxl_daw_in(
            session.jack_client,
            session.lcxl_out_port,
            session.jack_midi_connections,
        )

    if session.send_controller_messages and session.active_piano is not None:
        configure_lcxl_for_plugin(session, session.active_piano)

    if session.fluida_presets:
        print(
            f"Listening for Fluida preset CC {FLUIDA_PRESET_CC}"
            f" on ch{COMMON_CHANNEL} (input + cc_input ports)"
        )
    if session.lv2_preset_scrubs:
        scrub_bits = ", ".join(
            f"{inst}:{len(cfg.presets)}"
            for inst, cfg in sorted(session.lv2_preset_scrubs.items())
        )
        print(
            f"Listening for LV2 preset scrub CC {FLUIDA_PRESET_CC}"
            f" on ch{COMMON_CHANNEL} (instances {scrub_bits})"
        )

    print("Listening for MIDI events... (Ctrl+C to stop)")
    print(
        "Mapping: Program Change X -> Piano Instance X."
        f" Detected Pianos: {sorted(session.piano_ids)}"
    )


def arm_cc_soft_takeover(
    active_piano: Optional[int],
    cc_map: dict[int, CcParamMapping],
    applied_params: dict[tuple[int, str], float],
    cc_pickup: dict[int, CcPickupState],
    cc_mapped_instances: set[int],
    *,
    prefix: str = "[CC]",
) -> None:
    if not CC_SOFT_TAKEOVER or active_piano not in cc_mapped_instances:
        return
    reset_ccs = reset_pickup_for_instance(
        active_piano, cc_map, applied_params, cc_pickup
    )
    if reset_ccs:
        print(
            f"{prefix} Soft takeover armed for instance {active_piano}"
            f" (CCs {reset_ccs})"
        )


def _drain_aux_midi_queues(
    session: RouterSession,
    cc_pickup: dict[int, CcPickupState],
    listener_state: MidiListenerState,
    persist_state_fn: Callable[..., None],
) -> None:
    def _fluida_from_cc_input(msg) -> bool:
        return handle_fluida_preset_cc(
            msg,
            active_piano=session.active_piano,
            fluida_presets=session.fluida_presets,
            fluida_instance_ids=session.fluida_instance_ids,
            last_fluida_preset_cc=listener_state.last_fluida_preset_cc,
            send_preset=lambda inst, preset: maybe_send_fluida_preset(
                session, inst, preset
            ),
            source="cc_input",
        )

    def _lv2_scrub_from_cc_input(msg) -> bool:
        return handle_lv2_preset_scrub_cc(
            msg,
            active_piano=session.active_piano,
            lv2_preset_scrubs=session.lv2_preset_scrubs,
            last_lv2_scrub_index=listener_state.last_lv2_scrub_index,
            last_lv2_preset=listener_state.last_lv2_preset,
            source="cc_input",
        )

    drain_cc_events(
        listener_state.last_seen_midi,
        session.cc_map,
        session.applied_params,
        cc_pickup,
        session.active_piano,
        persist_state_fn,
        cc_channel=session.cc_channel,
        last_lv2_preset=listener_state.last_lv2_preset,
        fluida_cc_handler=(
            _fluida_from_cc_input if session.fluida_presets else None
        ),
        lv2_scrub_handler=(
            _lv2_scrub_from_cc_input if session.lv2_preset_scrubs else None
        ),
    )


def _warn_undecodable_program_change(data: bytes) -> None:
    if data and len(data) >= 2 and (data[0] & 0xF0) == 0xC0:
        print(f"[MIDI] Warning: undecodable program change: {data.hex()}")


def _should_ignore_program_change(msg, last_prog: Optional[int]) -> bool:
    if msg.type != "program_change":
        return True
    if FILTER_CHANNEL is not None and msg.channel != FILTER_CHANNEL:
        return True
    return msg.program == last_prog


def _set_piano_bypass_states(piano_ids: list[int], active_inst: int) -> None:
    for inst in piano_ids:
        bypass_val = inst != active_inst
        try:
            mod_bypass(inst, bypass_val)
        except Exception as e:
            print(f"   Failed to set bypass for {inst}: {e}")


def _apply_output_gain_for_piano(session: RouterSession, prog: int) -> None:
    if session.output_gain_instance is None:
        return
    switch_gain = session.program_gains.get(prog, session.output_gain_default)
    print(f"   Setting output gain to {switch_gain} dB")
    try:
        mod_param_set(session.output_gain_instance, OUTPUT_GAIN_PARAM, switch_gain)
    except Exception as e:
        print(f"   Failed output gain set for {prog}: {e}")


def connect_external(session: RouterSession, prog: int) -> bool:
    external = session.externals.get(prog)
    if not external or not session.jack_client:
        return False
    try:
        target = None
        if external.alias:
            target = find_midi_port_by_alias(
                session.jack_client, external.alias, is_output=False
            )
        if external.connect(session.jack_client, target):
            return True
    except jack.JackError as exc:
        print(f"[External] JACK connection failed: {exc}")
    print(f"[External] {external.name} unavailable, keeping software instrument")
    return False


def switch_active_piano(
    session: RouterSession,
    prog: int,
    cc_pickup: dict[int, CcPickupState],
    persist_state_fn: Callable[..., None],
) -> None:
    print(f"   Selecting Piano {prog}...")
    for program, external in session.externals.items():
        if external.enabled and program != prog:
            external.release()
    _set_piano_bypass_states(session.piano_ids, prog)
    arm_cc_soft_takeover(
        prog,
        session.cc_map,
        session.applied_params,
        cc_pickup,
        session.cc_mapped_instances,
        prefix="   [CC]",
    )
    _apply_output_gain_for_piano(session, prog)
    session.active_piano = prog
    if prog in session.externals:
        session.externals[prog].enabled = True
    maybe_send_fluida_preset(session, prog)
    if session.send_controller_messages:
        configure_lcxl_for_plugin(session, prog)
    try:
        persist_state_fn(force=True)
        print(f"   [State] Saved active piano {prog} to {STATE_FILE}")
    except Exception as e:
        print(f"   [State] Failed to save state: {e}")


def _handle_program_change_message(
    msg,
    session: RouterSession,
    cc_pickup: dict[int, CcPickupState],
    listener_state: MidiListenerState,
    persist_state_fn: Callable[..., None],
) -> bool:
    """Process a program change. Returns True when the listener loop should stop."""
    if _should_ignore_program_change(msg, listener_state.last_prog):
        return False

    prog = msg.program
    listener_state.last_prog = prog

    if prog == KILL_PC:
        print("[midi-shutdown] Shutdown via Program Change")
        subprocess.run(["sudo", "/bin/systemctl", "poweroff"])
        return True

    print(f"🎹 PROGRAM CHANGE -> program={prog}, channel={msg.channel}")
    if prog in session.externals:
        if not connect_external(session, prog):
            listener_state.last_prog = None
            return False
    elif prog not in session.piano_ids:
        print(f"   (Program {prog} is unknown, ignoring switch)")
        return False
    switch_active_piano(session, prog, cc_pickup, persist_state_fn)
    return False


def _process_incoming_midi_event(
    data: bytes,
    session: RouterSession,
    cc_pickup: dict[int, CcPickupState],
    listener_state: MidiListenerState,
    persist_state_fn: Callable[..., None],
) -> bool:
    """Handle one queued MIDI event. Returns True when the listener loop should stop."""
    _drain_aux_midi_queues(session, cc_pickup, listener_state, persist_state_fn)

    msg = decode_mido(data)
    if msg is None:
        _warn_undecodable_program_change(data)
        return False

    if handle_fluida_preset_cc(
        msg,
        active_piano=session.active_piano,
        fluida_presets=session.fluida_presets,
        fluida_instance_ids=session.fluida_instance_ids,
        last_fluida_preset_cc=listener_state.last_fluida_preset_cc,
        send_preset=lambda inst, preset: maybe_send_fluida_preset(
            session, inst, preset
        ),
        source="input",
    ):
        return False

    if handle_lv2_preset_scrub_cc(
        msg,
        active_piano=session.active_piano,
        lv2_preset_scrubs=session.lv2_preset_scrubs,
        last_lv2_scrub_index=listener_state.last_lv2_scrub_index,
        last_lv2_preset=listener_state.last_lv2_preset,
        source="input",
    ):
        return False

    return _handle_program_change_message(
        msg, session, cc_pickup, listener_state, persist_state_fn
    )


def seed_last_lv2_presets(plugins: dict[str, Any]) -> dict[int, str]:
    """Record startup lv2_preset URIs so CC pads skip redundant reloads."""
    seeded: dict[int, str] = {}
    for sid, plugin in plugins.items():
        if not isinstance(plugin, dict):
            continue
        preset_uri = parse_lv2_preset(plugin)
        if preset_uri is None:
            continue
        try:
            seeded[int(sid)] = preset_uri
        except (TypeError, ValueError):
            continue
    return seeded


def seed_last_lv2_scrub_indexes(
    plugins: dict[str, Any],
    lv2_preset_scrubs: dict[int, Lv2PresetScrubConfig],
    last_lv2_preset: dict[int, str],
) -> dict[int, int]:
    """Align scrub index with the startup lv2_preset URI when possible."""
    seeded: dict[int, int] = {}
    for inst, scrub in lv2_preset_scrubs.items():
        uri = last_lv2_preset.get(inst)
        if uri is None:
            plugin = plugins.get(str(inst))
            if isinstance(plugin, dict):
                uri = parse_lv2_preset(plugin)
        if uri is None:
            continue
        for index, entry in enumerate(scrub.presets):
            if entry.uri == uri:
                seeded[inst] = index
                break
    return seeded


def run_midi_event_loop(
    session: RouterSession,
    cc_pickup: dict[int, CcPickupState],
    persist_state_fn: Callable[..., None],
) -> None:
    last_lv2_preset = seed_last_lv2_presets(session.plugins)
    listener_state = MidiListenerState(
        last_lv2_preset=last_lv2_preset,
        last_lv2_scrub_index=seed_last_lv2_scrub_indexes(
            session.plugins, session.lv2_preset_scrubs, last_lv2_preset
        ),
    )
    arm_cc_soft_takeover(
        session.active_piano,
        session.cc_map,
        session.applied_params,
        cc_pickup,
        session.cc_mapped_instances,
    )

    while not stop_event.is_set():
        if any(e.lost_connection() for e in session.externals.values()):
            print("[External] Connection lost, restoring software instrument")
            listener_state.last_prog = None
            switch_active_piano(session, session.fallback_piano, cc_pickup, persist_state_fn)
            if session.send_controller_messages:
                sync_sl88_to_active_piano(session)
        try:
            data = event_q.get(timeout=0.25)
        except queue.Empty:
            _drain_aux_midi_queues(
                session, cc_pickup, listener_state, persist_state_fn
            )
            continue

        if _process_incoming_midi_event(
            data, session, cc_pickup, listener_state, persist_state_fn
        ):
            break


def run_idle_until_stopped() -> None:
    print(
        "MIDI auto-connect disabled; leaving MIDI ports unconnected."
        " Press Ctrl+C to stop."
    )
    while not stop_event.is_set():
        time.sleep(0.25)


def run_loader_session(
    session: RouterSession,
    restored_cc: list[tuple[int, str, float]],
    persist_state_fn: Callable[..., None],
) -> None:
    sweep_stale_plugins(session.plugin_ids)

    (
        session.jack_client,
        session.in_port,
        session.cc_in_port,
        session.out_port,
        session.preset_out_port,
        session.lcxl_out_port,
        session.cc_forward_out_port,
    ) = create_jack_client(list(session.externals.values()))
    print(f"Opened JACK client: {session.jack_client.name}")

    session.output_gain_instance, session.output_gain_default = find_output_gain_config(
        session.plugins
    )
    load_pedalboard_plugins(session)

    restore_external = None
    if session.restored_piano in session.externals:
        restore_external = session.restored_piano
        session.restored_piano = None
    session.restored_piano = normalize_restored_piano(
        session.restored_piano, session.piano_ids
    )
    print_restored_state(session.restored_piano, restored_cc)
    apply_pedalboard_state(session)
    if session.externals:
        session.fallback_piano = next(
            (i for i in session.piano_ids if not session.plugins[str(i)].get("bypass", False)),
            None,
        )
        if session.fallback_piano is None:
            raise ValueError("External instrument requires a default software instrument")

    cc_pickup = init_cc_pickup(session.cc_map, session.applied_params)
    print_startup_piano_status(session.active_piano)
    apply_startup_output_gain(session)

    time.sleep(0.2)
    session.active_connections = connect_pedalboard_ports(
        session.connections, session.jack_client
    )

    print("== done loading ==")
    print("---------------------------------------------------")

    session.jack_client.activate()
    session.jack_activated = True
    print(f"Activated JACK client: {session.jack_client.name}")

    if session.no_midi_connect:
        run_idle_until_stopped()
    else:
        for program, external in session.externals.items():
            print(f"[External] Program {program} -> {external.name}")
        if restore_external is not None and connect_external(session, restore_external):
            switch_active_piano(session, restore_external, cc_pickup, persist_state_fn)
        if session.send_controller_messages:
            sync_sl88_to_active_piano(session)
        elif session.active_piano is not None:
            maybe_send_fluida_preset(session, session.active_piano)
        setup_midi_input_listeners(session)
        run_midi_event_loop(session, cc_pickup, persist_state_fn)

    if _shutdown_signal is not None:
        log(f"Received signal {_shutdown_signal}, stopping...")


def main() -> None:
    (
        pb,
        no_midi_connect,
        skip_state,
        program_target_port,
        listen_program_changes,
        cc_target_port,
        cc_channel,
        send_controller_messages,
    ) = load_pedalboard_from_argv()
    session, restored_cc = init_router_session(
        pb,
        skip_state=skip_state,
        program_target_port=program_target_port,
        listen_program_changes=listen_program_changes,
        cc_target_port=cc_target_port,
        cc_channel=cc_channel,
        send_controller_messages=send_controller_messages,
    )
    session.no_midi_connect = no_midi_connect

    print("== Loading Plugins == ")

    def persist_state(force: bool = False) -> None:
        save_router_state(
            session.active_piano, session.applied_params, session.cc_map, force=force
        )

    try:
        run_loader_session(session, restored_cc, persist_state)
    except KeyboardInterrupt:
        log("Stopping...")
    except Exception as e:
        log(f"Session error: {e}")
        raise
    finally:
        for external in session.externals.values():
            external.release()
        cleanup_session(
            loaded_ids=session.loaded_ids,
            active_connections=session.active_connections,
            jack_midi_connections=session.jack_midi_connections,
            jack_client=session.jack_client,
            jack_activated=session.jack_activated,
            persist_state_fn=persist_state,
        )


if __name__ == "__main__":
    main()
  
