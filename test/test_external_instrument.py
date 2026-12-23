import unittest
from array import array
from unittest.mock import Mock

from external_instrument import ExternalInstrument


class ExternalTest(unittest.TestCase):
    def setUp(self):
        self.ext = ExternalInstrument(dict(
            program=38, channel=1, midi_alias="FM-1", gain=0,
            capture=["a", "b"], destination=["c", "d"],
        ))
        self.ext.midi = Mock()
        self.ext.silence = bytes(16)
        self.ext.inputs = [Mock(), Mock()]
        self.ext.outputs = [Mock(), Mock()]
        for port in self.ext.inputs:
            port.get_buffer.return_value = array("f", [1] * 4).tobytes()
        for port in self.ext.outputs:
            port.get_buffer.return_value = bytearray(16)

    def test_filter_and_release(self):
        sent = []
        self.ext.midi.write_midi_event.side_effect = lambda t, msg: sent.append((t, list(msg)))
        self.ext._forward([
            (0, [0xc1, 38]), (0, [0xb1, 0, 1]), (0, [0xb1, 80, 12]),
            (1, [0x91, 60, 72]), (2, [0xb1, 64, 127]), (3, [0xe1, 0, 60])
        ])
        self.assertEqual(sent, [(1, [0x90, 60, 72]), (2, [0xb0, 64, 127]), (3, [0xe0, 0, 60])])
        self.ext._panic()
        self.assertIn((0, [0x80, 60, 0]), sent)
        self.assertIn((0, [0xb0, 64, 0]), sent)
        self.assertFalse(self.ext.notes)

    def test_gate(self):
        keyboard = Mock()
        keyboard.incoming_midi_events.return_value = []
        for enabled, expected in [
            (False, [0]*4), (True, [.25, .5, .75, 1]), (True, [1]*4),
            (False, [.75, .5, .25, 0]), (False, [0]*4),
        ]:
            self.ext.enabled = enabled
            self.ext.process(4, keyboard)
            for port in self.ext.outputs:
                self.assertEqual(list(memoryview(port.get_buffer()).cast("f")), expected)


class AudioOnlyTest(unittest.TestCase):
    def test_needs_no_midi_port(self):
        ext = ExternalInstrument(dict(
            program=39, gain=0,
            capture=["system:capture_3"] * 2, destination=["c", "d"],
        ))
        client = Mock(blocksize=4)
        client.inports.register.side_effect = lambda name: Mock(
            is_output=False, **{"is_connected_to.return_value": False})
        client.outports.register.side_effect = lambda name: Mock(
            is_output=True, **{"is_connected_to.return_value": False})
        ext.register(client)
        client.midi_outports.register.assert_not_called()
        self.assertTrue(ext.connect(client, None))
        self.assertEqual(client.connect.call_count, 4)


class RouterTest(unittest.TestCase):
    def test_sl88_reuses_sync_connection(self):
        import load_single as router
        from unittest.mock import patch
        session = Mock(active_piano=16)
        session.out_port.is_connected_to.return_value = True
        with patch.object(router, "find_midi_port_by_alias", return_value=Mock()), \
             patch.object(router, "maybe_send_fluida_preset"), \
             patch.object(router, "send_q") as queue:
            router.sync_sl88_to_active_piano(session)
            session.jack_client.connect.assert_not_called()
            queue.put.assert_called_once_with(bytes((0xC1, 16)))

    def test_unavailable_program_can_be_retried(self):
        import load_single as router
        from unittest.mock import patch
        session = Mock(active_piano=37)
        session.externals = {38: Mock()}
        msg = Mock(type="program_change", program=38, channel=1)
        state = router.MidiListenerState()
        with patch.object(router, "connect_external", side_effect=[False, True]), \
             patch.object(router, "switch_active_piano") as switch:
            router._handle_program_change_message(msg, session, {}, state, Mock())
            switch.assert_not_called()
            router._handle_program_change_message(msg, session, {}, state, Mock())
            switch.assert_called_once()
