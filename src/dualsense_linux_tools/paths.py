"""How to start our own tools: from an installed package, or straight from a source checkout (no install)."""
import os
import shlex
import stat
import sys
import tempfile

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(PKG_DIR, "data")
SRC_DIR = os.path.dirname(PKG_DIR)


def runtime_dir():
    """Where the services keep small state files (mute LED, busy flag): $XDG_RUNTIME_DIR, which only the user can write.
    Without it (no login session, a bare `python -m`), a private 0700 directory of ours in /tmp, never /tmp itself, where
    another local user could plant a symlink or a file with the same name."""
    d = os.environ.get("XDG_RUNTIME_DIR")
    if d:
        return d
    d = os.path.join(tempfile.gettempdir(), f"dualsense-linux-tools-{os.getuid()}")
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return tempfile.mkdtemp(prefix="dualsense-linux-tools-")
    st = os.lstat(d)
    if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077:
        return d
    return tempfile.mkdtemp(prefix="dualsense-linux-tools-")     # somebody else's directory: do not share state through it


def from_checkout():
    """True when running from a git/source checkout (src/ next to pyproject.toml) rather than an installed package."""
    return os.path.basename(SRC_DIR) == "src" and os.path.exists(os.path.join(os.path.dirname(SRC_DIR), "pyproject.toml"))


def launcher(sub, python=None):
    """Shell-quoted command line that starts `dualsense-linux-tools <sub>` with the given Python."""
    cmd = [python or sys.executable, "-m", "dualsense_linux_tools", sub]
    prefix = ["env", f"PYTHONPATH={SRC_DIR}"] if from_checkout() else []
    return " ".join(shlex.quote(c) for c in prefix + cmd)
