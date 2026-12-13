#!/bin/sh
# Build dualsense-linux-tools_<version>_all.deb from this checkout (no root needed). Usage: packaging/deb/build.sh [outdir]
set -eu
here=$(cd "$(dirname "$0")" && pwd)
top=$(cd "$here/../.." && pwd)
out=${1:-$top/dist}
ver=$(sed -n 's/^version = "\(.*\)"/\1/p' "$top/pyproject.toml")
[ -n "$ver" ] || { echo "cannot read the version from pyproject.toml" >&2; exit 1; }
stage=$(mktemp -d)
trap 'rm -r "$stage"' EXIT
pkg=$stage/pkg
py=$pkg/usr/lib/python3/dist-packages
data=$top/src/dualsense_linux_tools/data

mkdir -p "$py" "$pkg/usr/bin" "$pkg/usr/libexec" "$pkg/usr/lib/udev/rules.d" "$pkg/usr/lib/systemd/user" \
         "$pkg/usr/share/polkit-1/actions" "$pkg/usr/share/applications" "$pkg/usr/share/doc/dualsense-linux-tools" "$pkg/DEBIAN"
cp -R "$top/src/dualsense_linux_tools" "$py/"
find "$py" -name __pycache__ -type d -prune -exec rm -r {} +

for cmd in dualsense-linux-tools ds-tools; do
    printf '#!/bin/sh\nexec /usr/bin/python3 -m dualsense_linux_tools "$@"\n' > "$pkg/usr/bin/$cmd"
    chmod 0755 "$pkg/usr/bin/$cmd"
done

install -m 0644 "$data/70-dualsense.rules" "$pkg/usr/lib/udev/rules.d/70-dualsense.rules"
install -m 0755 "$data/dualsense-pair-helper" "$pkg/usr/libexec/dualsense-pair-helper"
# Packaged install: the helper lives in /usr/libexec and asks for a password (the passwordless variant is opt-in, see SECURITY.md).
sed -e 's#/usr/local/libexec/#/usr/libexec/#' -e 's#<allow_active>yes<#<allow_active>auth_admin_keep<#' \
    "$data/local.dualsense.pair.policy" > "$pkg/usr/share/polkit-1/actions/local.dualsense.pair.policy"
chmod 0644 "$pkg/usr/share/polkit-1/actions/local.dualsense.pair.policy"

unit() {   # name, description, subcommand and arguments
    printf '[Unit]\nDescription=%s\n\n[Service]\nExecStart=/usr/bin/python3 -m dualsense_linux_tools %s\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n' \
        "$2" "$3" > "$pkg/usr/lib/systemd/user/$1.service"
    chmod 0644 "$pkg/usr/lib/systemd/user/$1.service"
}
unit ds-power "DualSense idle power saving and mute-button LED" "power --run"
unit ds-stream "Stream audio played to the DualSense outputs to the pad's speaker and haptics" \
     "stream --send --wait --sink --sink4 --all"

printf '[Desktop Entry]\nType=Application\nName=DualSense Control\nComment=DualSense controller settings\nExec=/usr/bin/dualsense-linux-tools gui\nIcon=input-gaming-symbolic\nCategories=Settings;HardwareSettings;GTK;\nTerminal=false\nStartupWMClass=local.dualsense.Control\nX-GNOME-UsesNotifications=true\n' \
    > "$pkg/usr/share/applications/local.dualsense.Control.desktop"
chmod 0644 "$pkg/usr/share/applications/local.dualsense.Control.desktop"

cp "$top/LICENSE" "$pkg/usr/share/doc/dualsense-linux-tools/copyright"
gzip -9n -c "$top/README.md" > "$pkg/usr/share/doc/dualsense-linux-tools/README.md.gz"

for s in postinst prerm postrm; do install -m 0755 "$here/$s" "$pkg/DEBIAN/$s"; done
size=$(du -sk --exclude=DEBIAN "$pkg" | cut -f1)
sed -e "s/@VERSION@/$ver/" -e "s/@SIZE@/$size/" "$here/control" > "$pkg/DEBIAN/control"

# Normalise modes and timestamps so the build does not depend on the builder's umask or clock.
find "$pkg" -type d -exec chmod 0755 {} +
find "$py" "$pkg/usr/share/doc" -type f -exec chmod 0644 {} +
# The time comes from the commit: a fixed 1970 stamp would let Python keep a same-sized .pyc of the previous version after an upgrade.
epoch=${SOURCE_DATE_EPOCH:-$(git -C "$top" log -1 --format=%ct 2>/dev/null || echo 0)}
find "$pkg" -exec touch -h -d "@$epoch" {} +
mkdir -p "$out"
fakeroot dpkg-deb --root-owner-group -Zxz -b "$pkg" "$out/dualsense-linux-tools_${ver}_all.deb" >/dev/null
echo "$out/dualsense-linux-tools_${ver}_all.deb"
