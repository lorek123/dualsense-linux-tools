#!/usr/bin/env python3
"""Compatibility wrapper: the code lives in src/dualsense_linux_tools (this runs it from a checkout without installing)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
from dualsense_linux_tools.bt_haptics_test import main  # noqa: E402

sys.exit(main())
