#!/usr/bin/env bash
# Installer for the DualSense tools in this folder (user-level; nothing needs root except --system / --install-deps).
#
#   ./install.sh                   dry run: shows what would be checked, written and enabled
#   ./install.sh --apply           install: units, PipeWire outputs, desktop entry, default config, services
#   ./install.sh --apply --autostart --system --install-deps
#   ./install.sh --uninstall --apply [--purge]
#
# Options: --no-services  write files but do not enable/start the services
#          --autostart    start the GUI in the tray at login
#          --system       install the udev rule (hidraw access without root), the pairing helper and a polkit rule that approves
#                         the helper for you without a password (pkexec/sudo); with --uninstall: remove the helper and the rule
#          --install-deps install missing packages with apt (Debian/Ubuntu only; pkexec/sudo)
#          --purge        with --uninstall: also delete ~/.config/dualsense-linux-tools
# The tools run from this folder, so keep it where it is (or re-run the installer after moving it).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPLY=0 SERVICES=1 AUTOSTART=0 SYSTEM=0 DEPS=0 UNINSTALL=0 PURGE=0
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;; --no-services) SERVICES=0 ;; --autostart) AUTOSTART=1 ;; --system) SYSTEM=1 ;;
    --install-deps) DEPS=1 ;; --uninstall) UNINSTALL=1 ;; --purge) PURGE=1 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option: $a (see --help)" >&2; exit 2 ;;
  esac
done

CONF="${XDG_CONFIG_HOME:-$HOME/.config}"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
UNITS="$CONF/systemd/user"
PWCONF="$CONF/pipewire/pipewire.conf.d"
APPCONF="$CONF/dualsense-linux-tools"
# system python: the services must not depend on pyenv shims or virtualenvs
if [ -x /usr/bin/python3 ]; then PY=/usr/bin/python3; else PY="$(command -v python3 || echo python3)"; fi
SUDO="$(command -v pkexec || command -v sudo || true)"
[ $APPLY = 1 ] && echo "== APPLYING changes ==" || echo "== DRY RUN: nothing is changed (add --apply) =="

run() { echo "  \$ $*"; if [ $APPLY = 1 ]; then "$@"; fi; }
have_session() {   # a user manager exists AND it reads units from the folder we write to (a sandbox XDG dir must not touch real services)
  [ -n "${XDG_RUNTIME_DIR:-}" ] && systemctl --user show-environment >/dev/null 2>&1 &&
    [ -n "$(systemctl --user show -p UnitPath --value 2>/dev/null | tr ' ' '\n' | grep -x "$UNITS" || true)" ]
}

# ------------------------------------------------------------------ uninstall
if [ $UNINSTALL = 1 ]; then
  if have_session; then
    run systemctl --user disable --now ds-power.service ds-stream.service || true
  fi
  for f in "$UNITS/ds-power.service" "$UNITS/ds-stream.service" "$PWCONF/51-dualsense-bt-sink.conf" \
           "$PWCONF/52-dualsense-bt-4ch-sink.conf" "$DATA/applications/local.dualsense.Control.desktop" \
           "$CONF/autostart/dualsense-control.desktop"; do
    [ -e "$f" ] && run rm -f "$f"
  done
  have_session && run systemctl --user daemon-reload
  [ $PURGE = 1 ] && [ -d "$APPCONF" ] && run rm -r "$APPCONF"
  if [ $SYSTEM = 1 ]; then
    python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from dualsense_linux_tools import setup_cmd as s; s.uninstall_system(s.Runner(sys.argv[2] == "1"))' "$DIR/src" "$APPLY"
  else
    echo "The root helper and your polkit rule stay (add --system to remove them)."
  fi
  echo "Left in place: /etc/udev/rules.d/70-dualsense.rules (remove it yourself if wanted), this folder, BlueZ pairing."
  echo "The virtual outputs disappear at the next PipeWire restart or login."
  exit 0
fi

# ------------------------------------------------------------------ dependency check
echo "-- checking dependencies"
missing=()      # apt package names
need_cmd() { command -v "$1" >/dev/null 2>&1 || { echo "  missing command: $1"; missing+=("$2"); }; }
need_cmd python3 python3
need_cmd dualsensectl dualsensectl
need_cmd pw-cat pipewire-bin
need_cmd pw-cli pipewire-bin
need_cmd wpctl wireplumber
need_cmd bluetoothctl bluez
need_cmd systemctl systemd
"$PY" - <<'EOF' 2>/dev/null || missing+=(python3-gi gir1.2-gtk-4.0 gir1.2-adw-1)
import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw
EOF
"$PY" -c "import numpy, scipy" 2>/dev/null || { echo "  missing python modules: numpy, scipy"; missing+=(python3-numpy python3-scipy); }
# no `grep -q` here: with pipefail it SIGPIPEs ldconfig and reports the library missing although it is present
[ -n "$(ldconfig -p 2>/dev/null | grep "libopus.so.0" || true)" ] || { echo "  missing library: libopus.so.0"; missing+=(libopus0); }
if [ ${#missing[@]} -gt 0 ]; then
  uniq_missing="$(printf '%s\n' "${missing[@]}" | sort -u | tr '\n' ' ')"
  echo "  packages needed (Debian/Ubuntu names; other distributions need the equivalents): $uniq_missing"
  if [ $DEPS = 1 ] && command -v apt-get >/dev/null; then
    # shellcheck disable=SC2086  # intentional word splitting: a list of package names
    run $SUDO apt-get install -y $uniq_missing
  else
    echo "  install them (e.g. sudo apt install $uniq_missing) or re-run with --install-deps"
    [ $APPLY = 1 ] && { echo "Refusing to install with missing dependencies."; exit 1; }
  fi
else
  echo "  all dependencies present"
fi

# ------------------------------------------------------------------ udev rule
if [ $SYSTEM = 1 ]; then
  HELPER=/usr/local/libexec/dualsense-pair-helper
  if [ -x /usr/libexec/dualsense-pair-helper ]; then   # the .deb is installed: its udev rule and helper are used, only the polkit rule is added
    HELPER=/usr/libexec/dualsense-pair-helper
    echo "-- packaged install found ($HELPER): using its udev rule and helper"
  else
    echo "-- udev rule (hidraw access for your user, needs root)"
    run $SUDO install -m 0644 "$DIR/src/dualsense_linux_tools/data/70-dualsense.rules" /etc/udev/rules.d/70-dualsense.rules
    run $SUDO udevadm control --reload
    run $SUDO udevadm trigger --subsystem-match=hidraw
    echo "-- pairing helper (lets "pair --install" and auto-pair install the BlueZ pairing without a password prompt)"
    run $SUDO install -D -m 0755 -o root -g root "$DIR/src/dualsense_linux_tools/data/dualsense-pair-helper" "$HELPER"
  fi
  if [ -d /etc/polkit-1/rules.d ]; then   # approve the helper for this user, also for the ds-power service (it has no login session)
    echo "   polkit rule: the helper runs for $(id -un) without a password (it only accepts a DualSense attached by USB)"
    RULE=$(mktemp)
    python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from dualsense_linux_tools import setup_cmd as s; sys.stdout.write(s.polkit_rule(sys.argv[2], sys.argv[3]))' \
      "$DIR/src" "$(id -un)" "$HELPER" > "$RULE"
    run $SUDO install -m 0644 -o root -g root "$RULE" /etc/polkit-1/rules.d/49-dualsense-pair.rules
    rm -f "$RULE"
  fi
  if grep -qs '<allow_active>yes<' /usr/share/polkit-1/actions/local.dualsense.pair.policy; then   # older versions: any local user could run the helper
    echo "   removing the polkit action file an older version installed (it let any local user at the console run the helper)"
    run $SUDO rm -f /usr/share/polkit-1/actions/local.dualsense.pair.policy
  fi
elif [ ! -e /etc/udev/rules.d/70-dualsense.rules ]; then
  echo "-- note: no udev rule installed; hidraw needs root without it. Re-run with --system."
fi

# ------------------------------------------------------------------ services, launcher, config
# `setup` writes the user services, the launcher and the default settings (the same code the packaged install uses).
echo "-- services, launcher, config (setup)"
args=(setup --ignore-missing)    # the dependency check above already ran
[ $APPLY = 1 ] && args+=(--apply)
[ $AUTOSTART = 1 ] && args+=(--autostart)
[ $SERVICES = 0 ] && args+=(--no-services)
PYTHONPATH="$DIR/src" "$PY" -m dualsense_linux_tools "${args[@]}"
