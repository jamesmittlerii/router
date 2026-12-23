"""Compare the loaded plus.json sounds with the current FM-1 voice.

Run on the idle Pi as pi. Requires the live router, 48 kHz JACK and FM-1.
The final playback links are temporarily disconnected during measurement.
Writes a report only. Use --apply-report to emit a separate reviewed board.
"""
import argparse
from contextlib import ExitStack
import json
import math
from pathlib import Path
import queue
import re
import signal
import time

RATE = 48000
REFERENCE = 38
STATE = Path("/var/lib/router/last_state.json")
# Three one-second phrases, each with a short gap before the next attack.
PHRASES = [
    (55, [(0, 48), (.10, 55), (.20, 64)]),
    (85, [(0, 53), (0, 60), (.09, 65), (.18, 69)]),
    (112, [(0, 43), (0, 55), (0, 59), (0, 62), (0, 67)]),
]


def energy(samples):
    """Mean square after the two 48 kHz K-weighting biquads."""
    x1 = x2 = y1 = y2 = z1 = z2 = total = 0.0
    for x in samples:
        y = (1.53512485958697*x - 2.69169618940638*x1 + 1.19839281085285*x2
             + 1.69065929318241*y1 - .73248077421585*y2)
        z = y - 2*y1 + y2 + 1.99004745483398*z1 - .99007225036621*z2
        x2, x1, y2, y1, z2, z1 = x1, x, y1, y, z1, z
        total += z*z
    return total / len(samples)


def measure(blocks):
    channels = [memoryview(b"".join(side)).cast("f") for side in zip(*blocks)]
    if len(channels) != 2 or len(channels[0]) < RATE * len(PHRASES):
        raise RuntimeError("Incomplete stereo capture")
    levels = []
    for i in range(len(PHRASES)):
        power = sum(energy(ch[i*RATE:i*RATE+int(.82*RATE)]) for ch in channels)
        levels.append(round(10*math.log10(max(power, 1e-12)), 2))
    peak = max(max(ch) for ch in channels)
    peak = max(peak, *(-min(ch) for ch in channels))
    return levels, round(20*math.log10(max(peak, 1e-6)), 2)


def recommendation(ref, levels, peak, old):
    if min(levels) < -65 or not all(map(math.isfinite, [*levels, peak])):
        return old, "review weak or missing audio"
    offsets = [r - s for r, s in zip(ref, levels)]
    delta = (offsets[0] + 2*offsets[1] + offsets[2]) / 4
    # Bound automatic changes and keep 3 dB sample peak margin on the test.
    change = min(delta, 6, -3 - peak)
    new = round((old + change)*2)/2
    if new - old + peak > -3:
        new -= .5
    return min(40, max(-40, new)), "limited" if change != delta else "matched"


def schedule():
    events = []
    for i, (velocity, notes) in enumerate(PHRASES):
        for delay, note in notes:
            events.append((round((i+delay)*RATE), bytes((0x90, note, velocity))))
            events.append((round((i+.63)*RATE), bytes((0x80, note, 0))))
    return sorted(events)


def capture(board, programs):
    import jack
    if __package__:
        from .calibrate_gain import parse_midi_targets, send_cmd
    else:
        from calibrate_gain import parse_midi_targets, send_cmd

    def current():
        return json.loads(STATE.read_text())["last_active_piano"]

    initial = current()
    targets = parse_midi_targets(board["connections"])
    targets[REFERENCE] = "Router_Loader:input"
    if initial not in targets or not set(programs) <= targets.keys():
        raise ValueError("Unknown program")
    client = jack.Client("balance_live", no_start_server=True)
    if client.samplerate != RATE:
        raise RuntimeError("Requires 48 kHz")
    pc = client.midi_outports.register("program")
    notes = client.midi_outports.register("notes")
    ins = [client.inports.register(s) for s in ("left", "right")]
    commands = queue.SimpleQueue()
    releases = queue.SimpleQueue()
    events = schedule()
    recording = None
    pos = index = 0
    collected = {}

    @client.set_process_callback
    def process(frames):
        nonlocal pos, index
        pc.clear_buffer()
        notes.clear_buffer()
        if not commands.empty():
            pc.write_midi_event(0, commands.get())
        if not releases.empty():
            for note in releases.get():
                notes.write_midi_event(0, bytes((0x80, note, 0)))
        buf = recording
        if buf is not None:
            while index < len(events) and events[index][0] < pos+frames:
                frame, data = events[index]
                notes.write_midi_event(frame-pos, data)
                index += 1
            buf.append(tuple(p.get_buffer()[:] for p in ins))
            pos += frames

    def select(n):
        commands.put(bytes((0xC1, n)))
        time.sleep(.23)
        if current() != n:
            raise RuntimeError(f"Could not select {n}")
        config = board["external_instrument"] if n == REFERENCE else board["plugins"][str(n)]
        actual = float(send_cmd("param_get 143 Gain").split()[-1])
        if abs(actual - config["gain"]) > .05:
            raise RuntimeError(f"Gain mismatch for {n}: {actual}")

    with client, ExitStack() as cleanup:
        client.connect(pc, targets[REFERENCE])
        for p, side in zip(ins, "lr"):
            src = "effect_144:out_" + side
            client.connect(src, p)
            dst = "system:playback_" + ("1" if side == "l" else "2")
            if dst not in [x.name for x in client.get_all_connections(src)]:
                raise RuntimeError("Unexpected playback wiring")
            client.disconnect(src, dst)
            cleanup.callback(client.connect, src, dst)
        try:
            for n in programs:
                select(n)
                print("Measuring", n, flush=True)
                client.connect(notes, targets[n])
                try:
                    time.sleep(.12)
                    pos = index = 0
                    recording = collected[n] = []
                    deadline = time.monotonic()+5
                    while pos < RATE*len(PHRASES):
                        if time.monotonic() > deadline:
                            raise RuntimeError("Capture timeout")
                        time.sleep(.01)
                    if current() != n:
                        raise RuntimeError("Program changed during capture")
                finally:
                    recording = None
                    releases.put(sorted({data[1] for _, data in events}))
                    time.sleep(.06)
                    client.disconnect(notes, targets[n])
        finally:
            time.sleep(.45)
            select(initial)
            print("Restored program", initial, flush=True)
    return collected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--apply-report", type=Path, metavar="NEW_BOARD")
    parser.add_argument("--programs", nargs="+", type=int, default=list(range(10,35)))
    args = parser.parse_args()
    board = json.loads(args.board.read_text())
    if args.apply_report:
        text = args.board.read_text()
        for row in json.loads(args.report.read_text()):
            if not 10 <= row["pc"] <= 34 or not -40 <= row["new"] <= 40:
                raise ValueError("Invalid program or gain")
            plugin = board["plugins"][str(row["pc"])]
            if plugin["gain"] != row["old"] or plugin["symbol"] != row["symbol"]:
                raise ValueError("Report is stale")
            plugin["gain"] = row["new"]
            # Keep the existing config formatting. Verify the entire parsed result.
            pattern = rf'(^ +"{row["pc"]}": \{{\s*"uri".*?^      "gain": )[-+.0-9eE]+'
            text = re.sub(pattern, lambda m: m[1]+str(row["new"]), text,
                          count=1, flags=re.MULTILINE | re.DOTALL)
        if json.loads(text) != board:
            raise ValueError("Could not update only the requested gain fields")
        with args.apply_report.open("x") as out:
            out.write(text)
        return
    if args.report.exists() or not all(10 <= n <= 34 for n in args.programs):
        parser.error("Use a new report path and software programs 10–34")
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    clips = capture(board, [REFERENCE, *args.programs])
    ref, peak = measure(clips.pop(REFERENCE))
    print("FM-1", ref, "peak", peak, flush=True)
    if min(ref) < -60 or peak >= 0:
        raise RuntimeError("Check FM-1 reference levels")
    rows = []
    for n, blocks in clips.items():
        plugin = board["plugins"][str(n)]
        old = plugin["gain"]
        levels, peak = measure(blocks)
        new, status = recommendation(ref, levels, peak, old)
        rows.append(dict(pc=n, symbol=plugin["symbol"], old=old, new=new,
                         levels=levels, peak=peak, reference=ref, status=status))
        print(n, plugin["symbol"], levels, peak, old, "->", new, status, flush=True)
    args.report.write_text(json.dumps(rows, indent=2)+"\n")


if __name__ == "__main__":
    main()
