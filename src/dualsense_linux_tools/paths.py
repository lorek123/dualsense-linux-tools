"""How to start our own tools: from an installed package, or straight from a source checkout (no install)."""
import os
import shlex
import sys

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(PKG_DIR, "data")
SRC_DIR = os.path.dirname(PKG_DIR)


def from_checkout():
    """True when running from a git/source checkout (src/ next to pyproject.toml) rather than an installed package."""
    return os.path.basename(SRC_DIR) == "src" and os.path.exists(os.path.join(os.path.dirname(SRC_DIR), "pyproject.toml"))


def launcher(sub, python=None):
    """Shell-quoted command line that starts `dualsense-linux-tools <sub>` with the given Python."""
    cmd = [python or sys.executable, "-m", "dualsense_linux_tools", sub]
    prefix = ["env", f"PYTHONPATH={SRC_DIR}"] if from_checkout() else []
    return " ".join(shlex.quote(c) for c in prefix + cmd)
