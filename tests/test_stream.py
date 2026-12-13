import os
import sys
import unittest

try:
    import numpy as np
except ImportError:
    raise unittest.SkipTest("numpy/scipy not installed") from None

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from dualsense_linux_tools import ds_stream as S  # noqa: E402


class PeakTests(unittest.TestCase):
    def test_int16_peak_without_conversion(self):
        x = np.zeros((8, 2), dtype=np.int16)
        self.assertEqual(S.block_peak(x), 0.0)
        x[3, 1] = -32768                 # abs() of int16 -32768 overflows; peak must not
        self.assertEqual(S.block_peak(x), 1.0)
        x[3, 1], x[5, 0] = 0, 16384
        self.assertEqual(S.block_peak(x), 0.5)

    def test_float_blocks_pass_through(self):
        x = np.array([[0.25, -0.75]])
        self.assertEqual(S.block_peak(x), 0.75)
        self.assertIs(S.to_float(x), x)

    def test_to_float_scales_int16(self):
        x = np.array([[16384, -32768]], dtype=np.int16)
        self.assertEqual(S.to_float(x).tolist(), [[0.5, -1.0]])


if __name__ == "__main__":
    unittest.main()
