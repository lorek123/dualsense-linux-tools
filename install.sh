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
#          --system       install the udev rule (hidraw access without root) with pkexec/sudo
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
put() {   # put FILE < content
  echo "  write $1"
  if [ $APPLY = 1 ]; then mkdir -p "$(dirname "$1")"; cat > "$1"; else cat > /dev/null; fi
}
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
  echo "-- udev rule (hidraw access for your user, needs root)"
  run $SUDO install -m 0644 "$DIR/src/dualsense_linux_tools/data/70-dualsense.rules" /etc/udev/rules.d/70-dualsense.rules
  run $SUDO udevadm control --reload
  run $SUDO udevadm trigger --subsystem-match=hidraw
  echo "-- pairing helper (lets pair.py --install / auto-pair install the BlueZ pairing without a password prompt)"
  run $SUDO install -D -m 0755 -o root -g root "$DIR/src/dualsense_linux_tools/data/dualsense-pair-helper" /usr/local/libexec/dualsense-pair-helper
  if [ -z "$(findmnt -no OPTIONS -T /usr/share/polkit-1/actions 2>/dev/null | tr , '\n' | grep -x ro || true)" ]; then
    run $SUDO install -m 0644 -o root -g root "$DIR/src/dualsense_linux_tools/data/local.dualsense.pair.policy" /usr/share/polkit-1/actions/local.dualsense.pair.policy
  elif [ -d /etc/polkit-1/rules.d ]; then                 # immutable /usr (Bazzite, Silverblue): use a rules file instead of an action
    echo "   /usr is read-only: using a polkit rule for user $(id -un) instead of an action file"
    RULE=$(mktemp)
    printf '%s\n' 'polkit.addRule(function(action, subject) {' \
      '  if (action.id == "org.freedesktop.policykit.exec" && action.lookup("program") == "/usr/local/libexec/dualsense-pair-helper"' \
      "      && subject.user == \"$(id -un)\" && subject.local) return polkit.Result.YES;" '});' > "$RULE"
    run $SUDO install -m 0644 -o root -g root "$RULE" /etc/polkit-1/rules.d/49-dualsense-pair.rules
    rm -f "$RULE"
  fi
elif [ ! -e /etc/udev/rules.d/70-dualsense.rules ]; then
  echo "-- note: no udev rule installed; hidraw needs root without it. Re-run with --system."
fi

# ------------------------------------------------------------------ files
echo "-- user services"
put "$UNITS/ds-power.service" <<EOF
[Unit]
Description=DualSense idle power saving and mute-button LED

[Service]
ExecStart=$PY -I $DIR/ds_power.py --run
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
put "$UNITS/ds-stream.service" <<EOF
[Unit]
Description=Stream audio played to the DualSense outputs to the pad's speaker and haptics

[Service]
ExecStart=$PY -I $DIR/ds_stream.py --send --wait --sink --sink4
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

echo "-- PipeWire outputs (created at runtime by ds_stream too; the files make them permanent at next login)"
put "$PWCONF/51-dualsense-bt-sink.conf" <<'EOF'
# Virtual output "DualSense (Bluetooth)": apps play here, ds_stream.py sends it to the pad.
context.objects = [
    { factory = adapter
      args = {
          factory.name     = support.null-audio-sink
          node.name        = dualsense_bt
          node.description = "DualSense (Bluetooth)"
          media.class      = Audio/Sink
          audio.position   = [ FL FR ]
          monitor.channel-volumes = true
      }
    }
]
EOF
put "$PWCONF/52-dualsense-bt-4ch-sink.conf" <<'EOF'
# 4-channel output like the wired DualSense's USB audio: ch1/2 = speaker, ch3/4 = haptic actuators.
context.objects = [
    { factory = adapter
      args = {
          factory.name     = support.null-audio-sink
          node.name        = dualsense_bt_4ch
          node.description = "DualSense (Bluetooth) haptics 4ch"
          media.class      = Audio/Sink
          audio.position   = [ FL FR RL RR ]
          monitor.channel-volumes = true
      }
    }
]
EOF

echo "-- app launcher and default settings"
entry() {
  cat <<EOF
[Desktop Entry]
Type=Application
Name=DualSense Control
Comment=DualSense controller settings
Exec=$PY $DIR/ds_gui.py$1
Icon=input-gaming-symbolic
Categories=Settings;HardwareSettings;GTK;
Terminal=false
StartupWMClass=local.dualsense.Control
X-GNOME-UsesNotifications=true
EOF
}
entry "" | put "$DATA/applications/local.dualsense.Control.desktop"
[ $AUTOSTART = 1 ] && entry " --hidden" | put "$CONF/autostart/dualsense-control.desktop"
if [ -e "$APPCONF/config.json" ]; then
  echo "  keep existing $APPCONF/config.json"
else
  put "$APPCONF/config.json" <<'EOF'
{
 "dim_after": 60,
 "off_after": 600,
 "haptics_max": 25,
 "haptics_gain": 3.0,
 "direct_max": 50,
 "amp": 0.9,
 "headphone": false
}
EOF
fi

# ------------------------------------------------------------------ services
if [ $SERVICES = 1 ]; then
  echo "-- enable services"
  if have_session; then
    run systemctl --user daemon-reload
    run systemctl --user enable --now ds-power.service ds-stream.service
  else
    echo "  no systemd user session here: run 'systemctl --user enable --now ds-power ds-stream' after login"
  fi
fi

cat <<EOF

Done. Next steps:
  * Pair a controller to this PC: python3 $DIR/pair.py (dry run) then --apply, with the pad on USB.
  * Open "DualSense Control" from the app grid, or: python3 $DIR/ds_gui.py
  * Pick "DualSense (Bluetooth)" or "DualSense (Bluetooth) haptics 4ch" as an audio output.
  * Speaker route and volume: dualsensectl speaker internal; dualsensectl volume 200 (a plugged headset mutes the speaker).
EOF
[ $APPLY = 1 ] || echo "(dry run only: run ./install.sh --apply to do it)"
