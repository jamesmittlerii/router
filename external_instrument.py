"""Optional hardware instruments on a JACK pedalboard."""

import time


class ExternalInstrument:
    def __init__(self, config):
        self.program = int(config["program"])
        self.name = config.get("name", f"program {self.program}")
        # No midi_alias: audio only, the keyboard reaches the instrument directly.
        self.alias = config.get("midi_alias")
        self.channel = int(config.get("channel", 1)) - 1
        if not 0 <= self.channel < 16 or not 0 <= self.program < 128:
            raise ValueError("Invalid external instrument MIDI channel or program")
        self.sources = config["capture"]
        self.targets = config["destination"]
        if len(self.sources) != 2 or len(self.targets) != 2:
            raise ValueError("External instrument requires two capture and destination ports")
        self.gain = float(config["gain"])
        self.midi = None
        self.enabled = False
        self.playing = False
        self.notes = set()
        self.links = []
        self.next_check = 0.0

    def register(self, client):
        prefix = f"external{self.program}_"
        if self.alias:
            self.midi = client.midi_outports.register(prefix + "midi")
        self.inputs = [client.inports.register(prefix + "in_" + side) for side in "lr"]
        self.outputs = [client.outports.register(prefix + "out_" + side) for side in "lr"]
        self.silence = bytes(client.blocksize * 4)

    def connect(self, client, midi_target):
        links = []
        if self.alias:
            if midi_target is None:
                return False
            links.append((self.midi, midi_target.name))
        for own, name in zip(self.inputs, self.sources):
            links.append((own, name))
        for own, name in zip(self.outputs, self.targets):
            links.append((own, name))
        for own, name in links:
            if not own.is_connected_to(name):
                if own.is_output:
                    client.connect(own, name)
                else:
                    client.connect(name, own)
        self.links = links
        self.next_check = time.monotonic() + 0.5
        return True

    def lost_connection(self):
        if not self.enabled or time.monotonic() < self.next_check:
            return False
        self.next_check = time.monotonic() + 0.5
        return any(not port.is_connected_to(name) for port, name in self.links)

    def release(self):
        self.enabled = False
        # Allow the callback to emit releases and fade out before changing gain.
        deadline = time.monotonic() + 0.05
        while self.playing and time.monotonic() < deadline:
            time.sleep(0.001)

    def _panic(self):
        cc = 0xB0 | self.channel
        self.midi.write_midi_event(0, bytes((cc, 64, 0)))
        for note in self.notes:
            self.midi.write_midi_event(0, bytes((0x80 | self.channel, note, 0)))
        self.notes.clear()
        self.midi.write_midi_event(0, bytes((cc, 123, 0)))
        self.midi.write_midi_event(0, bytes((0xE0 | self.channel, 0, 64)))

    def _forward(self, events):
        for offset, raw in events:
            if len(raw) != 3:
                continue
            status, key, value = bytes(raw)
            kind = status & 0xF0
            if kind in (0x80, 0x90):
                if kind == 0x90 and value:
                    self.notes.add(key)
                else:
                    self.notes.discard(key)
            elif kind == 0xB0:
                if key not in (1, 11, 64, 120, 123):
                    continue
            elif kind != 0xE0:
                continue
            self.midi.write_midi_event(offset, bytes((kind | self.channel, key, value)))

    def process(self, frames, keyboard):
        enabled = self.enabled
        if self.midi:
            self.midi.clear_buffer()
            if enabled:
                self._forward(keyboard.incoming_midi_events())
            elif self.playing:
                self._panic()

        # Bulk copy in steady state. Only the transition block needs a ramp.
        for source, target in zip(self.inputs, self.outputs):
            out = target.get_buffer()
            if self.playing != enabled:
                src = memoryview(source.get_buffer()).cast("f")
                dst = memoryview(out).cast("f")
                for i in range(frames):
                    gain = (i + 1) / frames
                    dst[i] = src[i] * (gain if enabled else 1 - gain)
            elif enabled:
                out[:] = source.get_buffer()[:]
            else:
                if len(self.silence) != len(out):
                    self.silence = bytes(len(out))
                out[:] = self.silence
        self.playing = enabled
