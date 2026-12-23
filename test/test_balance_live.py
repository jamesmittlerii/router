import unittest
from array import array

from tools.balance_live import RATE, measure, recommendation, schedule


class BalanceTests(unittest.TestCase):
    def test_louder_program_is_attenuated(self):
        self.assertEqual(recommendation([-22]*3, [-18]*3, -6, 5), (1, "matched"))

    def test_peak_guard_rounds_down(self):
        gain, status = recommendation([-20]*3, [-25]*3, -4.4, 1)
        self.assertEqual((gain, status), (2, "limited"))

    def test_quiet_program_limits_and_silence(self):
        self.assertEqual(recommendation([-20]*3, [-40]*3, -20, 0), (6, "limited"))
        self.assertEqual(recommendation([-20]*3, [-80]*3, -75, 2)[0], 2)

    def test_notes_released(self):
        held = set()
        for frame, (kind, key, vel) in schedule():
            self.assertLess(frame, 3*RATE)
            if kind == 0x90:
                held.add(key)
            else:
                held.remove(key)
        self.assertFalse(held)

    def test_level_difference(self):
        signal = array("f", [0.25]*24 + [-0.25]*24) * 3000
        stereo = [(signal.tobytes(), signal.tobytes())]
        mono = [(signal.tobytes(), bytes(len(signal)*4))]
        ref, peak = measure(stereo)
        values, _ = measure(mono)
        self.assertAlmostEqual(peak, -12.04, places=2)
        self.assertAlmostEqual(ref[0]-values[0], 3.01, places=1)

    def test_loud_transients_take_priority(self):
        new, status = recommendation([-20]*3, [-21]*3, 9.19, 19.5)
        self.assertEqual(new, 7)
        self.assertEqual(status, "limited")

    def test_candidate_preserves_controls_and_external_gain(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from tools.balance_live import main
        source = Path(__file__).resolve().parents[1] / "jsons" / "plus.json"
        board = json.loads(source.read_text())
        rows = []
        for pc in range(10, 35):
            plugin = board["plugins"][str(pc)]
            rows.append(dict(pc=pc, symbol=plugin["symbol"], old=plugin["gain"], new=1.25))
            plugin["gain"] = 1.25
        with TemporaryDirectory() as temp:
            report = Path(temp) / "report.json"
            candidate = Path(temp) / "balanced.json"
            report.write_text(json.dumps(rows))
            with patch("sys.argv", ["tools/balance_live.py", str(source), str(report),
                                    "--apply-report", str(candidate)]):
                main()
            self.assertEqual(json.loads(candidate.read_text()), board)
