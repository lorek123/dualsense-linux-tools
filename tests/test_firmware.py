import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from dualsense_linux_tools import firmware as F  # noqa: E402

# report 0x20 as read from a pad (type 0004, update version 0x0630)
REPORT = bytes.fromhex(
    "204a756c20203420323032353130 3a31"
    "303a333203000400130500002a001001"
    "50380000000000000000000030060000"
    "380001000a0002000600000000000000".replace(" ", ""))
LIST = {"ApplicationLatestVersion": "2.2.1.2", "FwUpdate0004LatestVersion": "0x0630",
        "FwUpdate000BLatestVersion": "0x0630", "FwUpdate000ELatestVersion": "0x0641",
        "FwUpdate0044LatestVersion": "0x0217"}


class FirmwareTest(unittest.TestCase):
    def test_parse_report(self):
        i = F.parse_info(REPORT)
        self.assertEqual(i, {"build": "Jul  4 2025 10:10:32", "type": 0x0004, "hardware": 0x0513,
                             "firmware": 0x0110002A, "update": 0x0630})

    def test_parse_rejects_other_reports(self):
        with self.assertRaises(ValueError):
            F.parse_info(b"\x09" + bytes(63))

    def test_parse_sony_list(self):
        self.assertEqual(F.parse_latest(LIST), {0x0004: 0x0630, 0x000B: 0x0630, 0x000E: 0x0641, 0x0044: 0x0217})
        self.assertEqual(F.parse_latest({"FwUpdateXYZLatestVersion": "0x1"}), {})
        for odd in ([], "x", None, 3):                      # not the format we know: no list, no crash
            self.assertEqual(F.parse_latest(odd), {})

    def test_verdicts(self):
        latest = F.parse_latest(LIST)
        info = F.parse_info(REPORT)
        self.assertEqual(F.verdict(info, latest), "up to date")
        self.assertIn("update available: 0x0641", F.verdict(dict(info, type=0x000E), latest))
        self.assertIn("not in Sony's list", F.verdict(dict(info, type=0x0007), latest))
        self.assertIn("could not be fetched", F.verdict(info, None))


if __name__ == "__main__":
    unittest.main()
