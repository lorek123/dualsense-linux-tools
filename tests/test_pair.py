"""Hardware-free tests: pairing marker logic and the root helper's refusal paths."""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, fname):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MarkerTest(unittest.TestCase):
    def test_marker_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_STATE_HOME"] = d
            os.environ.pop("SUDO_USER", None)
            os.environ.pop("SUDO_UID", None)
            pair = load("pair", "pair.py")
            self.assertFalse(pair.marker_get("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"))
            pair.marker_set("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB")
            self.assertTrue(pair.marker_get("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"))
            self.assertFalse(pair.marker_get("CC:CC:CC:CC:CC:CC", "BB:BB:BB:BB:BB:BB"))


class HelperTest(unittest.TestCase):
    def run_helper(self, args, stdin=b""):
        return subprocess.run([sys.executable, "-I", os.path.join(ROOT, "pair-helper.py"), *args],
                              input=stdin, capture_output=True)

    def test_rejects_bad_macs(self):
        self.assertNotEqual(self.run_helper(["x", "y"]).returncode, 0)
        self.assertNotEqual(self.run_helper(["aa:bb:cc:dd:ee:ff", "AA:BB:CC:DD:EE:FF"]).returncode, 0)  # lower case

    def test_rejects_foreign_content(self):
        r = self.run_helper(["AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"], b"[General]\nName=Evil\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"not a DualSense pairing file", r.stderr)


if __name__ == "__main__":
    unittest.main()
