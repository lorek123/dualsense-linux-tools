"""dualsense-linux-tools setup: install or remove the user services, PipeWire outputs and launcher.

Dry run by default (prints what it would check, write and enable); add --apply to do it.
Standard library only, so it runs before numpy/scipy are installed and can tell you what is missing.
"""
import argparse
import ctypes.util
import importlib.util
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from .paths import DATA_DIR, launcher

CONF = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
DATA = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
UNITS = os.path.join(CONF, "systemd", "user")
PWCONF = os.path.join(CONF, "pipewire", "pipewire.conf.d")
APPCONF = os.path.join(CONF, "dualsense-linux-tools")
SERVICES = ("ds-power.service", "ds-stream.service")
HELPER = "/usr/local/libexec/dualsense-pair-helper"
PACKAGED_HELPER = "/usr/libexec/dualsense-pair-helper"      # the .deb puts the helper and the udev rule here
RULE_FILE = "/etc/polkit-1/rules.d/49-dualsense-pair.rules"
RULE_MARK = "Written by dualsense-linux-tools"              # in the rule's first line: only a file that has it is ever removed
LEGACY_ACTION = "/usr/share/polkit-1/actions/local.dualsense.pair.policy"   # older versions installed it


def legacy_action_open(path=LEGACY_ACTION):
    """True for the action file that setup/install.sh used to install: it let every local user at the console run the helper
    (allow_active=yes). The .deb's own copy asked for an admin password and is left to dpkg."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "<allow_active>yes<" in f.read()
    except OSError:
        return False

SINK = """# Virtual output "{desc}": apps play here, ds_stream sends it to the pad.
context.objects = [
    {{ factory = adapter
      args = {{
          factory.name     = support.null-audio-sink
          node.name        = {name}
          node.description = "{desc}"
          media.class      = Audio/Sink
          audio.position   = [ {pos} ]
          monitor.channel-volumes = true
      }}
    }}
]
"""
PW_FILES = {
    "51-dualsense-bt-sink.conf": SINK.format(name="dualsense_bt", desc="DualSense (Bluetooth)", pos="FL FR"),
    "52-dualsense-bt-4ch-sink.conf": SINK.format(name="dualsense_bt_4ch", desc="DualSense (Bluetooth) haptics 4ch",
                                                 pos="FL FR RL RR"),
}
DEFAULT_CONFIG = {"dim_after": 60, "off_after": 600, "haptics_max": 25, "haptics_gain": 3.0, "direct_max": 50,
                  "amp": 0.9, "headphone": False, "speaker_volume": 255,
                  "mic_muted_default": True}


class Runner:
    def __init__(self, apply):
        self.apply = apply

    def run(self, *cmd, check=True):
        print("  $", *cmd)
        if self.apply:
            r = subprocess.run(cmd)
            if check and r.returncode:
                sys.exit(f"command failed ({r.returncode}): {cmd[0]}")
            return r.returncode == 0
        return True

    def put(self, path, text, mode=0o644):
        print("  write", path)
        if self.apply:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
            os.chmod(path, mode)

    def remove(self, path):
        if os.path.exists(path):
            print("  remove", path)
            if self.apply:
                os.remove(path)


def have_session():
    """A user manager exists AND reads units from the folder we write to (a sandbox XDG dir must not touch real services)."""
    if not os.environ.get("XDG_RUNTIME_DIR") or not shutil.which("systemctl"):
        return False
    if subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode:
        return False
    out = subprocess.run(["systemctl", "--user", "show", "-p", "UnitPath", "--value"], capture_output=True, text=True).stdout
    return UNITS in out.split()


def check_dependencies():
    """Returns (required_missing, optional_missing) as human-readable lists."""
    req, opt = [], []
    for cmd, why in (("dualsensectl", "lightbar, LEDs, triggers (https://github.com/nowrep/dualsensectl)"),
                     ("pw-cat", "PipeWire tools"), ("pw-cli", "PipeWire tools"), ("wpctl", "WirePlumber"),
                     ("bluetoothctl", "BlueZ"), ("systemctl", "systemd")):
        if not shutil.which(cmd):
            req.append(f"command {cmd}: {why}")
    for mod in ("numpy", "scipy"):
        if importlib.util.find_spec(mod) is None:
            req.append(f"python module {mod} (for {sys.executable})")
    if not ctypes.util.find_library("opus"):
        req.append("library libopus.so.0 (Opus codec)")
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # noqa: F401
    except (ImportError, ValueError):
        opt.append("PyGObject with GTK 4 and libadwaita (only the settings app needs it)")
    return req, opt


SYSTEMD_PATH = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")


def service_path(which=shutil.which):
    """`Environment=PATH=...` line when dualsensectl lives where a systemd user service does not look (~/.local/bin
    on Bazzite and other rootless installs); the services run dualsensectl, and without it they fail in a loop."""
    exe = which("dualsensectl")
    d = os.path.dirname(exe) if exe else None
    if d and d not in SYSTEMD_PATH:
        return f"Environment=PATH={d}:{':'.join(SYSTEMD_PATH)}\n"
    return ""


def unit_text(desc, sub, args):
    env = service_path()
    cmd = launcher(sub)
    if cmd.startswith("env "):                       # source checkout: systemd wants Environment=, not env(1)
        parts = cmd.split(" ", 2)
        env, cmd = f"{env}Environment={parts[1]}\n", parts[2]
    return f"[Unit]\nDescription={desc}\n\n[Service]\n{env}ExecStart={cmd} {args}\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"


def desktop_entry(hidden):
    return ("[Desktop Entry]\nType=Application\nName=DualSense Control\nComment=DualSense controller settings\n"
            f"Exec={launcher('gui')}{' --hidden' if hidden else ''}\nIcon=input-gaming-symbolic\n"
            "Categories=Settings;HardwareSettings;GTK;\nTerminal=false\nStartupWMClass=local.dualsense.Control\n"
            "X-GNOME-UsesNotifications=true\n")


def udev_rule_present(dirs=("/etc/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d")):
    """Our rule, or any other rule that gives the user access to the pad (Steam's rules on Bazzite and SteamOS)."""
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            try:
                with open(os.path.join(d, n), errors="replace") as f:
                    text = f.read().lower()
            except OSError:
                continue
            if n.endswith(".rules") and "0ce6" in text and "uaccess" in text:
                return True
    return False


def polkit_rule(user, helper):
    """Approve the pairing helper for `user` without a password, also for processes outside a login session (the ds-power
    service). Safe only because the helper itself refuses anything but a DualSense that is attached by USB right now."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9._-]{0,31}\$?", user):
        sys.exit(f"refusing to write a polkit rule for the odd user name {user!r}")
    # pkexec reports the REAL path of the program to polkit (checked: a call through a symlink matches a rule for the target), and
    # /usr/local is a symlink to /var/usrlocal on Fedora Atomic/Bazzite: name both, or the rule never matches there.
    programs = ", ".join(json.dumps(p) for p in sorted({helper, os.path.realpath(helper)}))
    return (f"// {RULE_MARK} (setup --system): the pairing helper may run for this user without a password.\n"
            "polkit.addRule(function(action, subject) {\n"
            f"  if (subject.user != {json.dumps(user)}) return;\n"
            f'  if (action.id == "org.freedesktop.policykit.exec" && [{programs}].indexOf(action.lookup("program")) >= 0)\n'
            "    return polkit.Result.YES;\n"
            "});\n")


def run_root(r, priv, cmds):
    """Run the commands as root in ONE privileged call, so the user is asked for a password once, not once per command.
    They run in order and stop at the first failure."""
    for c in cmds:
        print("  # as root:", shlex.join(c))
    if r.apply and cmds:
        rc = subprocess.run([priv, "sh", "-c", " && ".join(shlex.join(c) for c in cmds)]).returncode
        if rc:
            sys.exit(f"the privileged step failed ({rc}); commands after the failing one were not run")


def polkit_rule_cmds(helper, tmp):
    """Command that installs the user's polkit rule. It is needed for the ds-power service, which has no login session (so no
    action default could approve it). The rule text goes to a temp file listed in `tmp`, which the caller removes."""
    if not os.path.isdir("/etc/polkit-1/rules.d"):
        print("   no /etc/polkit-1/rules.d: no polkit rule written; pairing from the service will need a password it cannot ask for")
        return []
    user = pwd.getpwuid(os.getuid()).pw_name           # the account that runs the services, not $USER (stale under su)
    if os.getuid() == 0 and os.environ.get("SUDO_USER"):
        user = os.environ["SUDO_USER"]                   # `sudo dualsense-linux-tools setup --system`: the rule is for the person
    text = polkit_rule(user, helper)                 # refuses an odd user name before any file exists
    print(f"   polkit rule: the helper runs for {user} without a password (it only accepts a DualSense attached by USB)")
    with tempfile.NamedTemporaryFile("w", suffix=".rules", delete=False) as t:
        t.write(text)
    tmp.append(t.name)
    return [["install", "-m", "0644", "-o", "root", "-g", "root", t.name, "/etc/polkit-1/rules.d/49-dualsense-pair.rules"]]


def install_system(r):
    """udev rule, pairing helper and the user's polkit rule: needs root once, and asks for the password once."""
    priv = shutil.which("pkexec") or shutil.which("sudo")
    if not priv:
        sys.exit("--system needs pkexec or sudo")
    tmp, cmds = [], []
    try:
        if os.path.exists(PACKAGED_HELPER):              # .deb install: do not put a second copy next to the packaged one
            print(f"-- packaged install found ({PACKAGED_HELPER}): udev rule and helper are the package's; adding only the polkit rule")
            cmds += polkit_rule_cmds(PACKAGED_HELPER, tmp)
        else:
            print("-- udev rule, pairing helper, polkit rule (one root step: the password is asked once)")
            cmds += [["install", "-m", "0644", os.path.join(DATA_DIR, "70-dualsense.rules"), "/etc/udev/rules.d/70-dualsense.rules"],
                     ["udevadm", "control", "--reload"],
                     ["udevadm", "trigger", "--subsystem-match=hidraw"],
                     ["install", "-D", "-m", "0755", "-o", "root", "-g", "root",
                      os.path.join(DATA_DIR, "dualsense-pair-helper"), HELPER]]
            cmds += polkit_rule_cmds(HELPER, tmp)
        if legacy_action_open():
            print(f"   removing {LEGACY_ACTION} (an older version installed it: it let any local user at the console run the helper)")
            cmds.append(["rm", "-f", LEGACY_ACTION])
        run_root(r, priv, cmds)
    finally:
        for t in tmp:
            os.remove(t)


def uninstall_system(r):
    """Remove what --system put in place as root (one privileged call): the user's polkit rule if it is ours, the helper, and the
    action file older versions installed. The udev rule stays: it is what gives the user access to the pad."""
    priv = shutil.which("pkexec") or shutil.which("sudo")
    cmds = []
    try:
        with open(RULE_FILE, encoding="utf-8", errors="replace") as f:
            if RULE_MARK in f.read():
                cmds.append(["rm", "-f", RULE_FILE])
            else:
                print(f"   {RULE_FILE} is not ours: left alone")
    except OSError:
        pass
    cmds += [["rm", "-f", f] for f in (HELPER, LEGACY_ACTION if legacy_action_open() else None) if f and os.path.exists(f)]
    if cmds and not priv and r.apply:
        sys.exit("--uninstall --system needs pkexec or sudo")
    run_root(r, priv, cmds)
    if os.path.exists(PACKAGED_HELPER):
        print(f"The package's helper {PACKAGED_HELPER} stays: remove it with the package (apt remove dualsense-linux-tools).")


def migrate_old_names(r):
    """The project used to be called dualsense-improv: move its config and state folders to the new names."""
    state = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    for base in (CONF, state):
        old, new = os.path.join(base, "dualsense-improv"), os.path.join(base, "dualsense-linux-tools")
        if os.path.isdir(old) and not os.path.exists(new):
            print(f"  move {old} -> {new}")
            if r.apply:
                os.rename(old, new)


def uninstall(r, purge):
    if have_session():
        r.run("systemctl", "--user", "disable", "--now", *SERVICES, check=False)
    for f in [os.path.join(UNITS, s) for s in SERVICES] + [os.path.join(PWCONF, n) for n in PW_FILES] + [
            os.path.join(DATA, "applications", "local.dualsense.Control.desktop"),
            os.path.join(CONF, "autostart", "dualsense-control.desktop")]:
        r.remove(f)
    if have_session():
        r.run("systemctl", "--user", "daemon-reload")
    if purge and os.path.isdir(APPCONF):
        print("  remove", APPCONF)
        if r.apply:
            shutil.rmtree(APPCONF)
    print("Left in place: /etc/udev/rules.d/70-dualsense.rules, BlueZ pairing, and the root helper with its polkit rule "
          "(add --system to remove those).")
    print("The virtual outputs disappear at the next PipeWire restart or login.")


def main():
    ap = argparse.ArgumentParser(prog="dualsense-linux-tools setup", description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="really do it (default: dry run)")
    ap.add_argument("--no-services", action="store_true", help="write files but do not enable/start the services")
    ap.add_argument("--autostart", action="store_true", help="start the settings app in the tray at login")
    ap.add_argument("--system", action="store_true", help="install the udev rule, pairing helper and your polkit rule (root, once); with --uninstall: remove the helper and the rule")
    ap.add_argument("--ignore-missing", action="store_true", help="continue although required dependencies are missing")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--purge", action="store_true", help="with --uninstall: also delete ~/.config/dualsense-linux-tools")
    a = ap.parse_args()
    r = Runner(a.apply)
    print("== APPLYING changes ==" if a.apply else "== DRY RUN: nothing is changed (add --apply) ==")
    if a.uninstall:
        uninstall(r, a.purge)
        if a.system:
            uninstall_system(r)
        return 0

    print("-- checking dependencies")
    req, opt = check_dependencies()
    for m in req:
        print("  missing:", m)
    for m in opt:
        print("  optional, missing:", m)
    if req:
        print("  Install these with your distribution's package manager (names differ per distribution).")
        if a.apply and not a.ignore_missing:
            print("Refusing to install with missing dependencies (override with --ignore-missing).")
            return 1
    else:
        print("  all required dependencies present")

    if a.system:
        install_system(r)
    elif not udev_rule_present():
        print("-- note: no udev rule gives your user access to the pad; hidraw needs root without it. Re-run with --system.")

    migrate_old_names(r)
    print("-- user services")
    r.put(os.path.join(UNITS, "ds-power.service"),
          unit_text("DualSense idle power saving and mute-button LED", "power", "--run"))
    r.put(os.path.join(UNITS, "ds-stream.service"),
          unit_text("Stream audio played to the DualSense outputs to the pad's speaker and haptics", "stream",
                    "--send --wait --sink --sink4 --all"))
    print("-- PipeWire outputs: one per connected pad, created at runtime by the stream service (no files)")
    for name in PW_FILES:                                   # older versions wrote one fixed output for a single pad
        r.remove(os.path.join(PWCONF, name))
    print("-- app launcher and default settings")
    r.put(os.path.join(DATA, "applications", "local.dualsense.Control.desktop"), desktop_entry(False))
    if a.autostart:
        r.put(os.path.join(CONF, "autostart", "dualsense-control.desktop"), desktop_entry(True))
    cfg = os.path.join(APPCONF, "config.json")
    if os.path.exists(cfg):
        print("  keep existing", cfg)
    else:
        r.put(cfg, json.dumps(DEFAULT_CONFIG, indent=1) + "\n")

    if not a.no_services:
        print("-- enable services")
        if have_session():
            r.run("systemctl", "--user", "daemon-reload")
            r.run("systemctl", "--user", "enable", "--now", *SERVICES)
        else:
            print("  no systemd user session here: run 'systemctl --user enable --now ds-power ds-stream' after login")
    print("\nDone. Next steps:\n"
          "  * Pair a controller to this PC with the pad on USB: dualsense-linux-tools pair (dry run), then --install\n"
          "  * Open \"DualSense Control\" from the app grid, or: dualsense-linux-tools gui\n"
          "  * Pick \"DualSense <address>\" or \"DualSense <address> haptics 4ch\" as an audio output (one pair per connected pad).\n"
          "  * Speaker route and volume: dualsensectl speaker internal; dualsensectl volume 200")
    if not a.apply:
        print("(dry run only: add --apply to do it)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
