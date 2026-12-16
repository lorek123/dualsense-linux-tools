#!/usr/bin/env bash
# Rootless installer for distributions with a read-only /usr (Bazzite, Silverblue, ...): nothing here needs root
# except the optional --system step (pairing helper). Dry run by default.
#
#   ./install-user.sh                  dry run: shows what would be created
#   ./install-user.sh --apply          venv + numpy/scipy + this package, dualsensectl (built in a distrobox), user services
#   ./install-user.sh --apply --system --autostart
#   ./install-user.sh --uninstall --apply [--system]   (with --system: also remove the root helper and your polkit rule)
#
# Options: --system     also run `setup --system` (udev rule + pairing helper + polkit rule; asks for root once)
#          --autostart  start the settings app in the tray at login
#          --wheel FILE install this wheel instead of the checkout
#          --image IMG  container image for building dualsensectl (default: registry.fedoraproject.org/fedora:latest)
# Needs: python3 with venv, PipeWire, BlueZ, systemd user session; distrobox only if dualsensectl is not installed.
# Python modules gi/dbus and GTK 4 + libadwaita come from the system (the venv sees them).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPLY=0 SYSTEM=0 AUTOSTART=0 UNINSTALL=0 WHEEL="" IMAGE="registry.fedoraproject.org/fedora:latest"
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;; --system) SYSTEM=1 ;; --autostart) AUTOSTART=1 ;; --uninstall) UNINSTALL=1 ;;
    --wheel) WHEEL="${2:?--wheel needs a file}"; shift ;;
    --image) IMAGE="${2:?--image needs an image name}"; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done

DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
VENV="$DATA/dualsense-linux-tools/venv"
BIN="$HOME/.local/bin"
BOX=ds-build
# dualsensectl upstream, pinned to the commit that was built and tested (v0.7 plus 10 commits)
DSCTL_URL=https://github.com/nowrep/dualsensectl.git
DSCTL_REF=d3ae2fa272e1bf9a5c08a0ded3f374b40f7c73ac
CLI="$VENV/bin/dualsense-linux-tools"
[ $APPLY = 1 ] && echo "== APPLYING changes ==" || echo "== DRY RUN: nothing is changed (add --apply) =="

run() { echo "  \$ $*"; if [ $APPLY = 1 ]; then "$@"; fi; }

if [ $UNINSTALL = 1 ]; then
  un=(setup --uninstall)
  [ $APPLY = 1 ] && un+=(--apply)
  [ $SYSTEM = 1 ] && un+=(--system)     # removes the root helper and your polkit rule too (one password prompt)
  if [ -x "$CLI" ]; then run env PATH="$BIN:$PATH" "$CLI" "${un[@]}"; fi
  if [ -d "$VENV" ]; then run rm -r "$VENV"; fi
  echo "Left in place (remove yourself if wanted): the $BOX container ('distrobox rm $BOX'), $BIN/dualsensectl, BlueZ pairings."
  if [ $SYSTEM = 0 ] && { [ -e /usr/local/libexec/dualsense-pair-helper ] || [ -e /etc/polkit-1/rules.d/49-dualsense-pair.rules ]; }; then
    echo "The root helper and your passwordless polkit rule are still installed. Remove them: re-run with --uninstall --system --apply (before the venv is gone), or as root:"
    echo "  rm -f /usr/local/libexec/dualsense-pair-helper /etc/polkit-1/rules.d/49-dualsense-pair.rules"
  fi
  exit 0
fi

echo "-- checking prerequisites"
bad=0
for c in python3 systemctl pw-cli wpctl bluetoothctl; do
  command -v "$c" >/dev/null 2>&1 || { echo "  missing command: $c"; bad=1; }
done
python3 -c "import venv, ensurepip" 2>/dev/null || { echo "  python3 has no venv/ensurepip module"; bad=1; }
python3 -c "import gi, dbus" 2>/dev/null || echo "  note: no system gi/dbus Python modules: the settings app will not start (services are fine)"
if ! command -v dualsensectl >/dev/null 2>&1 && [ ! -x "$BIN/dualsensectl" ] && ! command -v distrobox >/dev/null 2>&1; then
  echo "  dualsensectl is missing and distrobox is not available to build it: install dualsensectl yourself"; bad=1
fi
if [ $bad = 1 ]; then echo "Cannot continue."; [ $APPLY = 1 ] && exit 1; fi

echo "-- virtual environment $VENV (system site packages: gi, dbus, GTK come from the OS)"
if [ ! -x "$VENV/bin/python" ]; then run python3 -m venv --system-site-packages "$VENV"; fi
PKG="${WHEEL:-$DIR}"
# numpy and scipy come as wheels; a checkout is built by pip from pyproject.toml
run "$VENV/bin/pip" install --quiet numpy scipy "$PKG"

echo "-- dualsensectl"
if command -v dualsensectl >/dev/null 2>&1 || [ -x "$BIN/dualsensectl" ]; then
  echo "  already installed: $(command -v dualsensectl || echo "$BIN/dualsensectl")"
else
  echo "  not found: building $DSCTL_URL at ${DSCTL_REF:0:9} in the $BOX container, exported to $BIN"
  # no `grep -q` in a pipe: with pipefail it can SIGPIPE the producer and report the container missing
  if [ -z "$(distrobox list 2>/dev/null | grep -w "$BOX" || true)" ]; then run distrobox create --yes --name "$BOX" --image "$IMAGE"; fi
  run mkdir -p "$BIN"
  # one script for the container; the container's own sudo is passwordless and has nothing to do with the host's root
  run distrobox enter "$BOX" -- bash -ec "
    sudo dnf install -y -q meson ninja-build gcc git hidapi-devel dbus-devel systemd-devel
    src=\$(mktemp -d)
    git clone -q $DSCTL_URL \$src/dualsensectl
    git -C \$src/dualsensectl checkout -q $DSCTL_REF
    meson setup \$src/b \$src/dualsensectl -Dprefix=/usr/local >/dev/null
    ninja -C \$src/b
    sudo meson install -C \$src/b >/dev/null
    rm -r \$src"
  # Run the binary on the host: a distrobox wrapper has to start the container for the services, and that start
  # can hang (two calls at once, or the container dying with the service that started it). The wrapper stays the fallback
  # for a host without hidapi.
  if [ $APPLY = 1 ]; then
    distrobox enter "$BOX" -- cat /usr/local/bin/dualsensectl > "$BIN/dualsensectl.new"
    chmod 0755 "$BIN/dualsensectl.new"
    if "$BIN/dualsensectl.new" --version >/dev/null 2>&1; then
      mv "$BIN/dualsensectl.new" "$BIN/dualsensectl"
      echo "  dualsensectl runs on the host: $BIN/dualsensectl"
    else
      rm "$BIN/dualsensectl.new"
      echo "  the host lacks a library dualsensectl needs: using the container wrapper (slower, can hang at start)"
      distrobox enter "$BOX" -- distrobox-export --bin /usr/local/bin/dualsensectl --export-path "$BIN"
    fi
  fi
fi

echo "-- services, launcher, config (setup)"
args=(setup)
[ $APPLY = 1 ] && args+=(--apply)
[ $SYSTEM = 1 ] && args+=(--system)
[ $AUTOSTART = 1 ] && args+=(--autostart)
if [ $APPLY = 1 ]; then
  echo "  \$ $CLI ${args[*]}"
  PATH="$BIN:$PATH" "$CLI" "${args[@]}"
else
  echo "  \$ $CLI ${args[*]}   (run after the steps above exist; --apply to do it)"
fi

if [ $SYSTEM = 0 ]; then
  echo
  echo "Pairing a pad over USB needs the root helper once: $CLI setup --system --apply"
  echo "(Bazzite already grants your user access to the pad; the udev rule it also installs is redundant there.)"
fi
[ $APPLY = 1 ] || echo "(dry run only: add --apply to do it)"
