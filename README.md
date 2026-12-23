# Router

Headless instrument router for a custom **mod-host** + **JACK** live rig. Pedalboard layouts are defined as MOD-style JSON configs, loaded at startup, and switched at runtime via **MIDI Program Change** — no MOD UI required.

The main use case: preload many **sfizz** (SFZ) instruments plus a shared LV2 effects chain, then select the active instrument instantly from a master keyboard (e.g. Studiologic SL88) without reloading samples.

## How it works

```
┌─────────────────────────────────────────────────────────────────────────┐
│  MIDI in (@alias:SL-CTRL)                                                │
│       │                                                                 │
│       ├──► instruments 10–34  (one active, rest bypassed)              │
│       │         │                                                       │
│       │         └──► shared stereo FX bus ──► system:playback           │
│       │                                                                 │
│       └──► load_single.py listens for Program Change                    │
│                 └──► mod-host bypass commands                           │
└─────────────────────────────────────────────────────────────────────────┘
```

1. **mod-host** runs as the LV2 plugin host (TCP control on `127.0.0.1:5555` by default).
2. **`load_single.py`** reads a pedalboard JSON, loads every plugin via the mod-host text protocol, applies state/controls/bypass, and wires JACK connections.
3. A configurable JACK MIDI listener maps **Program Change N → plugin instance N** for known sampler instances.
4. Optional per-plugin top-level `gain` is applied to the shared `Gain2x2` output stage when that program is selected.
5. Switching is done with **bypass** — all instruments stay loaded in memory; only the selected one is un-bypassed.
6. On startup, the last active instrument is restored from disk and echoed back to the SL88 so keyboard and host stay in sync.

## Signal chain (`jsons/plus.json`)

`plus.json` is the full production pedalboard: many parallel instruments feeding one shared effects bus.

### Instruments (instance IDs 10–34)

All instances receive MIDI from `@alias:SL-CTRL` (SL88 control port). Audio outputs are summed into the shared bus. Only one instrument is un-bypassed at a time (default: **16 = Rhodes**).

| ID | Symbol | Instrument |
|----|--------|------------|
| 10 | sfizz-k18 | K18 Upright Piano |
| 11 | sfizz-salamander | Salamander Grand Piano |
| 12 | sfizz-cp80 | Yamaha CP80 |
| 13 | sfizz-pianet | Pianet T |
| 14 | sfizz-wurlitzer | Wurlitzer |
| 15 | sfizz-ep200 | Wurlitzer EP200 |
| 16 | sfizz-rhodes | jRhodes3d (default active) |
| 17 | sfz-electricv-le | Electric V LE (SFZ) |
| 18 | sfizz-clav | Clavinet |
| 19 | sfizz-ivy-ambient | Ivy Piano in 162 — Ambient |
| 20 | sfizz-ivy-close | Ivy Piano in 162 — Close |
| 21 | sfizz-spanish-guitar | Spanish Classical Guitar |
| 22 | sfizz-button-accordion | Button Accordion |
| 23 | sf2-westcoast-guitar | West Coast Guitar (Fluida) |
| 24 | sfizz-mdm-guitar | MDM Guitar |
| 25 | foo-yc20 | YC20 organ |
| 26 | sfizz-caveman | Caveman Cosmonaut |
| 27 | bristol-vox | Bristol Vox |
| 28 | horo-connie | Connie organ |
| 29 | sfizz-lutheal | Lutheal cimbalom |
| 30 | sf2-dance-organs | Dance Organs (Fluida) |
| 31 | mda-epiano | MDA ePiano |
| 32 | odin2 | Odin2 |
| 33–34 | PTEQ | Pianoteq presets |

Sampler plugins are mostly **sfizz** (`http://sfztools.github.io/sfizz`). SFZ file paths are set per instance via `state` (`sfzfile` patch key). Fluida, organ/synth LV2s, and MDA ePiano are also switchable once their URIs are listed in `PIANO_PLUGIN_URIS` in `load_single.py`.

### Shared FX chain (instance IDs 135–144)

All instrument stereo outputs connect into **Calf StereoTools** (135), then through a stereo effects chain:

```
Instruments (10–34)
        │
        ▼
  StereoTools (135)          mode 5, always on — summing / stereo utility
        │
   ┌────┴────┐
   ▼         ▼
 wah L (150)  wah R (151)     Guitarix switchless wah, per-channel (bypassed)
   │         │
   └────┬────┘
        ▼
  Saturator (137)             Calf — bypassed
        ▼
  Para EQ (138)               LSP x16 stereo — bypassed
        ▼
  Compressor (139)            Calf — bypassed
        ▼
  Pulsator (140)              Calf — bypassed
        ▼
  MultiChorus (141)           Calf — on
        ▼
  Reverb (142)                Calf — bypassed
        ▼
  Gain2x2 (143)               MOD gain stage — on
        ▼
  Limiter (144)               LSP stereo — bypassed
        ▼
  system:playback_1/2
```

The wah stage splits left and right after StereoTools so each channel can be processed independently before rejoining at the saturator.

Most FX slots are present in the chain but **bypassed** in the JSON — they can be toggled live via `tools/modhost_cmd.py` without reconfiguring the pedalboard.

### M-VAVE FM-1 over USB (PC 38)

Use an SL88 program that sends MIDI program 38 (P039 if numbered from one).
Select voices on the FM-1 itself. The router sends notes, pitch bend and CCs
1, 11, 64, 120 and 123 on channel 1. It filters bank and program changes.
The one optional `external_instrument` entry in `jsons/plus.json` sets the
program, channel, MIDI alias, audio ports and shared output gain in dB.

`systemd/fm1.service` runs `zita-a2j` for stereo capture at 44.1 kHz. JACK
keeps the AIR 192|4 as master at 48 kHz, 256 frames, two periods. On this
Pi 5, use separate USB controllers for the two audio devices. We observed
USB endpoint timeouts at JACK priority 70 and successful capture at 35.

For this Pi layout, install `external_instrument.py` alongside `load_single.py`
in `/opt/router` and deploy the updated `jsons/plus.json`. Set
`JACK_PRIORITY=35` in `/etc/default/jack`. With the rig idle, run:

```sh
sudo install -m 644 systemd/fm1.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable fm1.service
sudo systemctl restart jack.service
systemctl is-active jack fm1 mod-host router-loader
jack_lsp -c
```

The bridge waits for the FM-1 when absent. PC 38 connects both capture
channels through the router's one-block fade to StereoTools 135. Selecting
a software program mutes that path and releases notes. A missing device
at selection leaves the current instrument active. Loss of a bridge link
while playing restores Rhodes (16). Re-select 38 after reconnecting.
Avoid unplugging during performance. A USB controller failure can take
the SL88 offline too. For service logs use `journalctl -b -u fm1 -u router-loader`.

### Behringer Model D (PC 39)

Plug the Model D's main output into input 3 of the audio interface, and the
SL88's DIN MIDI out into the Model D. Use an SL88 program that sends MIDI
program 39 (P040 if numbered from one) and plays the DIN zone. The router
sends no MIDI; it feeds `system:capture_3` to both inputs of StereoTools 135.

Extra hardware instruments go in the `external_instruments` list in
`jsons/plus.json`. Leave out `midi_alias` for an audio-only instrument.

### MIDI Program Change mapping

For software instruments the Program Change value **equals the mod-host instance ID**:

- PC **10** → K18 Upright
- PC **16** → Rhodes (matches SL88 patch P017 if 0-based PC)
- PC **22** → Button Accordion
- PC **31** → MDA ePiano

Only instances whose plugin URI is listed in `PIANO_PLUGIN_URIS` participate in switching. Program changes for unknown IDs are ignored.
If a selected plugin has a top-level `gain` value, that dB value is sent to the `Gain` parameter of the pedalboard's `Gain2x2` plugin, discovered by URI.

**Special:** PC **50** (`KILL_PC` in `load_single.py`) triggers `systemctl poweroff` — a foot-switch or panic patch can shut the machine down.

## Pedalboard JSON format

Configs follow MOD pedalboard v2 layout (compatible enough for headless loading):

```json
{
  "version": 2,
  "name": "...",
  "plugins": {
    "16": {
      "uri": "http://sfztools.github.io/sfizz",
      "symbol": "sfizz-rhodes",
      "bypass": false,
      "gain": 0.0,
      "state": {
        "http://sfztools.github.io/sfizz:sfzfile": "/path/to/instrument.sfz"
      },
      "controls": {
        "volume": -10.0
      }
    }
  },
  "connections": [
    { "from": "@alias:SL-CTRL", "to": "16:control" },
    { "from": "16:out_left", "to": "35:in_l" }
  ]
}
```

- **Plugin IDs** are numeric strings used as mod-host instance IDs and as the Program Change mapping.
- **`bypass`** sets initial bypass state at load time.
- **`gain`** (optional, dB) sets shared output trim for that program selection.
- **`state`** → mod-host `patch_set` (LV2 patch properties, e.g. SFZ file path).
- **`lv2_preset`** (optional) → mod-host `preset_load`. Use a full preset URI or the label shown by `lv2info` (e.g. `"Bright"`, `"Mellow"` for MDA ePiano). Labels are resolved by scanning `LV2_PATH` preset TTL files. Applied after `state` and before `controls`, so `controls` can still override individual ports.
- **`controls`** → mod-host `param_set` (plugin parameters).
- **`preset` / `bank`** (Fluida only) → MIDI bank select + program change after the instance is live; not the same as `lv2_preset`.
- **Connections** use shorthand port names (`16:out_left`); the loader expands these to `effect_16:out_left` for mod-host. `system:*` ports are passed through unchanged.

Example — MDA ePiano factory preset by `lv2info` label:

```json
"31": {
  "uri": "http://drobilla.net/plugins/mda/EPiano",
  "symbol": "mda-epiano",
  "bypass": true,
  "gain": 10.0,
  "lv2_preset": "Bright"
}
```

Equivalent full URI form: `"lv2_preset": "http://drobilla.net/plugins/mda/presets#EPiano-bright"`. Labels for this plugin: Default, Bright, Mellow, Autopan, Tremolo.

Per-CC LV2 preset pads (e.g. Launch Control XL) use a `midi_cc` entry with `lv2_preset` (label or URI). Values ≥ 64 load that preset on the active instance — suited to LCXL fader buttons (0/127) or raising a labeled fader. Example for program 31 in `plus.json`: five pads Default / Bright / Mellow / Autopan / Tremolo on CCs 13–17 with matching `lcxl` fader + button layout.

Fluida SF2 programs (e.g. Dance Organs, program 30) use a different path: **CC 80** on channel 2 selects preset 0–127. Program 30’s `lcxl` maps the first encoder to CC 80 (label `Preset`); turning it while 30 is active sends bank/program changes into Fluida.

LV2 plugins with many factory presets (e.g. Odin 2, program 32) can scrub the same way via **`lv2_preset_scrub`** + LCXL encoder CC **80**. Forms:

- `true` — discover every preset for the plugin under `LV2_PATH`
- `{"bundle": "Odin2_Drones"}` / `{"bundles": [...]}` — discover, filtered to TTL paths containing those substrings
- `["Label A", "Label B"]` — curated ordered list (labels or full URIs)

CC 0–127 maps across the list (scaled). Blank-document TTL presets (`<>` subjects, common for Odin/Zynthian banks) resolve to `file://` URIs automatically.

### Config variants (`jsons/`)

| File | Purpose |
|------|---------|
| `plus.json` | Full rig — all instruments + complete FX chain |
| `default.json` | Core keyboards + FX; includes Fluida SF2 clav option |
| `all.json` | Extended instrument set (subset of plus) |
| `rhodes.json`, `ep.json`, `clav.json`, `ivy.json` | Single-instrument or focused setups |
| `wah.json`, `wah2.json`, `rhodes_wah.json` | Wah / Rhodes experiments |
| `test.json` | Minimal test pedalboard |

## Scripts

### `load_single.py` — main loader / router

```bash
python3 load_single.py jsons/plus.json
```

**Requires:** running mod-host, JACK, and Python packages `jack` (python-jack-client), `mido`.

#### Runtime MIDI configuration

Program Change input, mapped CC input, and outbound controller setup are independent:

- **Program Change input** selects the active plugin. On the Pi this normally comes from the SL88.
- **CC input** applies plugin `midi_cc` mappings. On the Pi this normally comes from the Launch Control XL3; on Windows it can come from the MiniLab 3.
- **Controller messages** cover outbound SL88 synchronization and LCXL setup/SysEx. They can be disabled for input-only controllers.

Command-line options override environment variables, which override the built-in Raspberry Pi defaults.

| Command-line option | Environment variable | Default | Description |
|---------------------|----------------------|---------|-------------|
| `--program-source PORT` | `PROGRAM_TARGET_PORT` | `@alias:SL-CTRL` | JACK source for Program Change messages |
| `--program-changes` / `--no-program-changes` | `LISTEN_PROGRAM_CHANGES` | enabled | Enable or completely disable Program Change listening |
| `--cc-source PORT` | `CC_TARGET_PORT` | `@alias:LCXL3-1-MIDI-Out` | JACK source for mapped CC messages |
| `--cc-channel N` | `CC_CHANNEL` | `2` | MIDI channel for mapped CC messages, 1–16 |
| `--send-controller-messages` / `--no-controller-messages` | `SEND_CONTROLLER_MESSAGES` | enabled | Enable or disable SL88 sync and LCXL setup messages |
| `--no-midi-connect` | — | disabled | Disable all automatic MIDI wiring and leave the loader idle |

Both source options accept either a full JACK port name or a case-insensitive JACK alias substring:

```bash
--program-source "@alias:SL-CTRL"
--program-source system:midi_capture_1

--cc-source "@alias:LCXL3-1-MIDI-Out"
--cc-source system:midi_capture_4
```

Use `jack_lsp -A` to inspect aliases. Choose alias text that uniquely identifies the desired MIDI source port. Defaults use aliases so port indices can change across reboots without reconfiguration.

Explicit Raspberry Pi configuration (same as defaults):

```bash
python3 load_single.py \
  --program-changes \
  --program-source "@alias:SL-CTRL" \
  --cc-source "@alias:LCXL3-1-MIDI-Out" \
  --cc-channel 2 \
  --send-controller-messages \
  jsons/plus.json
```

**Environment variables:**

| Variable | Default | Description |
|----------|---------|-------------|
| `MOD_HOST` | `127.0.0.1` | mod-host TCP address |
| `MOD_PORT` | `5555` | mod-host TCP port |
| `MOD_TIMEOUT` | `5.0` | Socket timeout (seconds) |
| `ROUTER_STATE` | `/var/lib/router/last_state.json` | Persisted last active instrument |
| `PROGRAM_TARGET_PORT` | `@alias:SL-CTRL` | JACK source for Program Change messages; accepts `@alias:text` |
| `LISTEN_PROGRAM_CHANGES` | `1` | Enable Program Change input; set to `0` to disable |
| `CC_TARGET_PORT` | `@alias:LCXL3-1-MIDI-Out` | JACK source for mapped CC messages; accepts `@alias:text` |
| `CC_CHANNEL` | `2` | MIDI channel for mapped CC messages (1–16) |
| `SEND_CONTROLLER_MESSAGES` | `1` | Send SL88 sync and LCXL setup; set to `0` to disable |

On exit (Ctrl+C / SIGTERM), the loader disconnects ports and removes loaded plugins from mod-host.

**SL88 sync:** After load, if an active piano is known, the loader sends a one-shot Program Change on **MIDI channel 2** (`COMMON_CHANNEL`) to the JACK MIDI destination matching `SL-CTRL` so the keyboard display matches the host.

### `tools/modhost_cmd.py` — ad-hoc mod-host control

```bash
python3 tools/modhost_cmd.py list
python3 tools/modhost_cmd.py "bypass 142 0"      # enable reverb
python3 tools/modhost_cmd.py "param_set 143 Gain -3.0"
```

### Launch Control XL3

Plugins with an `lcxl` section in the pedalboard JSON get a custom-mode SysEx upload on program change (fader/encoder CC maps and labels). Pedalboards without any `lcxl` sections do not connect the LCXL output or send controller setup messages. See **[docs/lcxl3-sysex.md](docs/lcxl3-sysex.md)** for the reverse-engineered format, common wrong assumptions, and test commands.

```bash
python diagnostics/lcxl3_setup_plugin.py 26 --listen 150   # Caveman (SFZ pass-through)
python diagnostics/lcxl3_setup_plugin.py 28 --listen 150   # Connie (CC → LV2 params)
python diagnostics/lcxl3_setup_plugin.py 30 --listen 150   # Dance Organs (encoder CC80 → Fluida preset)
python diagnostics/lcxl3_setup_plugin.py 31 --listen 150   # MDA ePiano (CC → lv2_preset)
python diagnostics/lcxl3_setup_plugin.py 32 --listen 150   # Odin 2 (encoder CC80 → LV2 preset scrub)
```

### Repository layout

- The root Python modules run the router and handle external instruments and the Launch Control XL.
- `tools/` contains mod-host control and gain calibration commands. Use `balance_live.py` with the running FM-1 rig. Run the older `calibrate_gain.py` with the router stopped.
- `diagnostics/` contains manual hardware probes and experimental scripts.
- `test/` contains automated tests and fixtures. Run `python3 -m unittest discover -s test` from the repository root with the JACK Python bindings and Mido installed.

### Manual diagnostics

Shell scripts (`jalv_chain*.sh`, `vanilla.sh`, `teardown.sh`) exercise individual LV2 chains with `jalv`. Python helpers send test Program Changes (`pc.py`, `pc2.py`), probe MIDI (`listen3.py`), or run earlier loader iterations (`load.py`).

## Typical startup

1. Start JACK.
2. Start mod-host (listening on port 5555).
3. Run the loader:

   ```bash
   python3 load_single.py jsons/plus.json
   ```

4. Play — use Program Change on the master keyboard to switch instruments. The loader debounces repeated PCs and saves the selection to `ROUTER_STATE`.

## Windows UCRT64 startup

Run this workflow from an **MSYS2 UCRT64** shell so JACK, mod-host, LV2 plugins, and Python all resolve from the same environment.

Use a locally patched JACK build. If you want it installed system-wide in the UCRT64 prefix, deploy the patch through the local `MINGW-packages/mingw-w64-jack2` package and install that package with `pacman`; otherwise make sure the patched `jackd.exe` and JACK DLLs are first on `PATH`.

Start JACK with the Windows WinMME MIDI backend and PortAudio audio backend:

```bash
jackd -S -X winmme -d portaudio -r 48000 -p 512
```

In another UCRT64 shell, add your user LV2 bundle directory to the LV2 search path, then start the local `mod-host.exe` without auto-connecting ports:

```bash
export LV2_PATH="$HOME/.lv2${LV2_PATH:+:$LV2_PATH}"
mod-host -n
```

In a third UCRT64 shell, set up Python from the router checkout. Use MSYS2's packaged `cffi` and `packaging`; pip currently tries to compile `cffi` on UCRT64/Python 3.14 and can fail. The virtualenv is created with `--system-site-packages` so those UCRT64 packages are visible inside `.venv`.

First-time setup:

```bash
cd /c/Users/chica/git/router
pacman -S --needed mingw-w64-ucrt-x86_64-python-cffi mingw-w64-ucrt-x86_64-python-packaging
python -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install --no-deps JACK-Client mido
```

If `.venv` already exists and was created without `--system-site-packages`, remove it and recreate it with the commands above.

For later runs, activate the venv from UCRT64/bash with:

```bash
source .venv/bin/activate
```

This UCRT64 venv uses `.venv/bin`, not `.venv/Scripts`.

Then load the Windows pedalboard:

```bash
python load_single.py --skip-state \
  --no-program-changes \
  --cc-source "@alias:Minilab3 MIDI" \
  --cc-channel 1 \
  --no-controller-messages \
  jsons/windows.json
```

This disables Program Change input, listens for MiniLab mapped CC messages on MIDI channel 1, and avoids sending SL88 sync or LCXL setup messages. Ordinary note connections remain defined in `windows.json`.

## Design notes

- **Preload vs switch:** All samplers are instantiated at boot so switching is bypass-only — fast and glitch-free compared to loading SFZs on demand.
- **Parallel MIDI:** Every instrument receives the same MIDI stream; bypass ensures only one produces audio (others are silent but still receive note-off etc. if not fully bypassed at the plugin level — verify sfizz bypass behavior for your use case).
- **Summing bus:** StereoTools acts as the mix point where all instrument outputs meet before FX.
- **Headless MOD JSON:** Layout metadata (`x`, `y`, `width`, `height`, `symbol`) is preserved for compatibility with MOD pedalboard exports but is not used by the loader.

## Dependencies

- [mod-host](https://github.com/moddevices/mod-host) — LV2 host with TCP control interface
- JACK audio/MIDI
- Python 3 with `jack` and `mido`
- LV2 plugins as referenced in your JSON (sfizz, Calf, LSP, Guitarix, MOD Gain2x2, Fluida, etc.)
- SFZ/SF2 sample libraries at the paths configured in your JSON

### Balance software instruments against the FM-1

On the Pi, leave the live router running with `plus.json`, the FM-1 on
your reference sound, and the keys and pedals released. Use the following
commands in `/opt/router` with fresh output file names.

```sh
python3 tools/balance_live.py jsons/plus.json levels.json
# Inspect levels.json and edit any recommended "new" values before applying.
python3 tools/balance_live.py jsons/plus.json levels.json --apply-report plus-balanced.json
diff -u jsons/plus.json plus-balanced.json
```

The first command temporarily disconnects the two effect 144 playback
links. It selects each software instrument through the router, measures
the stereo signal after the shared effects, then restores the starting
program and playback. Avoid playing or switching programs during the run.
The FM-1's onboard speaker may still sound. Use `--programs 16 33 34`
to measure a subset. The second command writes a separate candidate config.
Deploy it to the configured board path and restart `router-loader` to use it.

The report compares relative K-weighted stereo levels for three phrases
at velocities 55, 85 and 112. The middle phrase counts twice. Gains are
rounded to half-decibels, with a 6 dB boost limit and a target of 3 dB
sample peak headroom on the test. Larger chords, different patches and
other effects may produce higher peaks. This adjusts fixed program gains
and leaves velocity response intact.
