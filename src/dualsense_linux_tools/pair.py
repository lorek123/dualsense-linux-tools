#!/usr/bin/env python3
"""Pair a USB-connected DualSense to this PC's Bluetooth adapter, PS5 style.

Default is a dry run: reads report 0x09, saves a backup of the current host,
and shows what would be written. With --apply it writes feature report 0x0A
(adapter address + random link key) to the controller and stages a BlueZ
`info` file (0600) in ./staged/. Installing it into /var/lib/bluetooth needs
root; see the printed command.

Layout (see README notes): report 0x0A = [0x0A][adapter addr, little-endian 6]
[link key 16] (27 bytes over USB incl. 4 trailing bytes: the report's optional CRC field, sent as zero). Report 0x09 = [0x09][pad addr 6 LE]
[class 3][current host addr 6 LE].
"""
import argparse, fcntl, glob, json, os, re, shlex, subprocess, sys, time

VID, PID = "054C", "0CE6"                                  # the standard DualSense; the Edge (0DF2) is not tested and not supported
MAC = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")
HELPERS = ("/usr/libexec/dualsense-pair-helper", "/usr/local/libexec/dualsense-pair-helper")   # the .deb; setup --system / install.sh


def ioc(n, nr):  # HIDIOCSFEATURE = 0x06, HIDIOCGFEATURE = 0x07
    return (3 << 30) | (n << 16) | (ord("H") << 8) | nr


def find_usb_hidraw(want=None):
    found = []
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            u = open(p + "/device/uevent").read()
        except OSError:
            continue
        if f"HID_ID=0003:0000{VID}:0000{PID}" in u:
            found.append("/dev/" + os.path.basename(p))
    if not found:
        sys.exit("No USB DualSense (054c:0ce6) found. Plug it in with a cable.")
    if want:
        if want not in found:
            sys.exit(f"{want} is not a USB DualSense hidraw node (found: {', '.join(found)})")
        return want
    if len(found) > 1:
        sys.exit("Several USB DualSenses are attached; pairing writes to a pad, so choose one with --device: " + ", ".join(found))
    return found[0]


def write_private(path, text, mode="w"):
    """Write a file only the user can read. A symlink at `path` is refused (O_NOFOLLOW) instead of followed, the mode is set
    even when the file already existed, and under sudo the file is handed to the user through the descriptor, not the path."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        sid = os.environ.get("SUDO_UID")
        if sid:
            os.fchown(fd, int(sid), int(os.environ.get("SUDO_GID", sid)))
        with os.fdopen(fd, mode) as f:
            fd = None
            f.write(text)
    finally:
        if fd is not None:
            os.close(fd)


def mac(b):  # little-endian wire bytes -> printable
    return ":".join(f"{x:02X}" for x in reversed(b))


def btctl(*args):
    """Output of `bluetoothctl ...`, or "" when it fails or hangs (bluetoothd down): a manual run must not hang."""
    try:
        return subprocess.run(["bluetoothctl", *args], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def adapter_addr():
    out = btctl("list")
    for line in out.splitlines():
        if line.startswith("Controller") and len(line.split()) > 1 and MAC.fullmatch(line.split()[1].upper()):
            return line.split()[1].upper()
    sys.exit("No Bluetooth adapter found via bluetoothctl.")


def parse_host_table(b):
    """Hosts in a feature report 0x0B buffer, most recently used first: [MAC, ...].
    Four entries of [rank][host address, little endian] follow the 10-byte header; an all-zero address is an empty slot."""
    entries = [(b[10 + i * 7], mac(b[11 + i * 7:17 + i * 7])) for i in range(4) if any(b[11 + i * 7:17 + i * 7])]
    order = []
    for _, m in sorted(entries):
        if m not in order:                                   # the same host can occupy two slots
            order.append(m)
    return order


SLOT_BUTTONS = ("△", "○", "✕", "□")    # with the pad off, PS + this face button connects to that slot's host


def parse_slots(b):
    """The four entries of a report 0x0B buffer in position order. The position is the slot that PS + △/○/✕/□ picks
    (checked on a pad: the rank only says which host was used last). [(rank, MAC) or None for an empty slot, ...]"""
    return [(b[10 + i * 7], mac(b[11 + i * 7:17 + i * 7])) if any(b[11 + i * 7:17 + i * 7]) else None for i in range(4)]


def order_of(slots):
    """Hosts in the slots, most recently used first (the same list parse_host_table gives)."""
    out = []
    for _, m in sorted(e for e in slots if e):
        if m not in out:
            out.append(m)
    return out


def slots_of(slots, host):
    """The face buttons whose slot holds `host` (the same host can be in two slots)."""
    return [SLOT_BUTTONS[i] for i, e in enumerate(slots or []) if e and e[1] == host]


def describe_slots(slots, adapter, names=None):
    """One line: "△ PS5 · ○ this PC (last used) · ✕ – · □ AA:BB:...". `names` maps addresses to names (config host_names)."""
    names = {k.upper(): v for k, v in (names or {}).items()}
    used = [e for e in slots if e]
    last = min(used) if used else None                       # rank 0: the host a plain PS press goes to
    out = []
    for b, e in zip(SLOT_BUTTONS, slots):
        if not e:
            out.append(f"{b} empty")
            continue
        label = "this PC" if e[1] == adapter else names.get(e[1], e[1])
        out.append(f"{b} {label}" + (" (last used)" if e == last else ""))
    return " · ".join(out)


def write_warnings(slots, adapter, cur_host):
    """What a 0x0A write for `adapter` will do to the slots, as seen on a pad: a host already in a slot keeps it (the key is
    updated in place); a new host takes the slot used longest ago when all four are in use; and while the pad is still
    connected to another device over Bluetooth it applies the write only once that link ends."""
    out = []
    if slots and not slots_of(slots, adapter) and all(slots):
        rank, host = max(slots)
        out.append(f"all four slots are in use: this write replaces {SLOT_BUTTONS[slots.index((rank, host))]} ({host}, "
                   "used longest ago)")
    if cur_host and cur_host not in (adapter, "00:00:00:00:00:00"):
        out.append(f"the pad's current host is {cur_host}: if the pad is still connected to it over Bluetooth, it applies "
                   "this write only after that link ends, and the check below fails. Disconnect it there first, or unplug "
                   "and plug the pad in and run pair --install --force again")
    return out


def read_host_report(fd):
    """Report 0x0B from a USB pad (read-only), the raw buffer."""
    b = bytearray(64)
    b[0] = 0x0B
    fcntl.ioctl(fd, ioc(len(b), 0x07), b)
    return b


def host_table(fd):
    """Hosts from report 0x0B, most recently used first (read-only)."""
    return parse_host_table(read_host_report(fd))


def host_slots(fd):
    """Report 0x0B by slot (read-only); see parse_slots."""
    return parse_slots(read_host_report(fd))


def slot_hint(slots, adapter):
    """What to press to reach this PC, or None when it is in no slot."""
    keys = slots_of(slots, adapter)
    if not keys:
        return None
    return (f"this PC is in slot {' and '.join(keys)}: with the pad off, PS + {keys[0]} connects here "
            "(a plain PS press goes to the host used last)")


def backup_host_table(fd, pad):
    """Save the pad's whole host table (report 0x0B) before anything is written to it; returns the file, or None if the pad
    does not answer. There is no report to put a table back, but the saved copy shows what was there."""
    b = bytearray(64)
    b[0] = 0x0B
    try:
        fcntl.ioctl(fd, ioc(len(b), 0x07), b)
    except OSError as e:
        print(f"host table  not readable ({e}); only the host address is backed up")
        return None
    path = os.path.join(state_dir(), f"backup-hosttable-{pad.replace(':', '')}-{int(time.time())}.json")
    write_private(path, json.dumps({"controller": pad, "report_0b": b.hex()}))
    return path


def state_dir():
    home = os.path.expanduser("~" + os.environ["SUDO_USER"]) if os.environ.get("SUDO_USER") else os.path.expanduser("~")
    d = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.join(home, ".local", "state")), "dualsense-linux-tools")
    os.makedirs(d, mode=0o700, exist_ok=True)
    if os.path.islink(d):
        sys.exit(f"refusing: {d} is a symlink")
    if os.environ.get("SUDO_UID"):                           # run through sudo: keep the folder the user's
        os.chown(d, int(os.environ["SUDO_UID"]), int(os.environ.get("SUDO_GID", os.environ["SUDO_UID"])), follow_symlinks=False)
    return d


def marker_path():
    """Where we record pairings that this tool made (the pad never reveals its key, so this is how we know ours is current)."""
    return os.path.join(state_dir(), "paired.json")


def marker_get(pad, adapter):
    try:
        with open(marker_path()) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(d, (dict, list)) and f"{pad}|{adapter}" in d


def marker_set(pad, adapter):
    p = marker_path()
    try:
        with open(p) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    d[f"{pad}|{adapter}"] = int(time.time())
    write_private(p, json.dumps(d))


def marker_clear(pad, adapter):
    """Forget that this tool's key is current (called before the pad gets a new key)."""
    p = marker_path()
    try:
        with open(p) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    if isinstance(d, dict) and d.pop(f"{pad}|{adapter}", None) is not None:
        write_private(p, json.dumps(d))


def check_root_step(helper, adapter, pad):
    """(ok, reason): would the root step go through right now? Runs the helper's own `--check` (every refusal of the real run,
    no write) through pkexec WITHOUT an authentication agent, so nothing waits for a password and the pad is not touched
    before we know. Not approved by polkit, an older helper without --check, or a helper refusal all give ok=False."""
    try:
        r = subprocess.run(["pkexec", "--disable-internal-agent", helper, "--check", adapter, pad],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e) or "timeout"
    if r.stdout.strip() == "ok":
        return True, ""
    lines = (r.stderr or r.stdout).strip().splitlines()
    return False, lines[-1] if lines else f"exit {r.returncode}"


def write_pairing(fd, host, key):
    """Write report 0x0A (host address + link key) and return the host the pad reports afterwards (read back from 0x09).
    An OSError from the write itself propagates (nothing was written); a failed read-back returns None (written, unconfirmed)."""
    rep = bytearray(27)   # the USB descriptor declares 26 payload bytes; the last 4 are the optional CRC field (public descriptor), sent as zero
    rep[0] = 0x0A
    rep[1:7] = bytes(reversed(bytes.fromhex(host.replace(":", ""))))
    rep[7:23] = key
    fcntl.ioctl(fd, ioc(len(rep), 0x06), rep)
    verify = bytearray(20)
    verify[0] = 0x09
    try:
        fcntl.ioctl(fd, ioc(20, 0x07), verify)
    except OSError:
        return None
    return mac(verify[10:16])


def bluez_info(key):
    return f"""[General]
Name=DualSense Wireless Controller
Class=0x002508
SupportedTechnologies=BR/EDR;
Trusted=true
Blocked=false
Services=00001124-0000-1000-8000-00805f9b34fb;00001200-0000-1000-8000-00805f9b34fb;

[LinkKey]
Key={key.hex().upper()}
Type=4
PINLength=0

[DeviceID]
Source=2
Vendor=1356
Product=3302
Version=256
"""


def stage_info(key, name="info"):
    """Write the BlueZ info file (it holds the link key) into the private staged folder and return its path."""
    staged_dir = os.path.join(state_dir(), "staged")
    os.makedirs(staged_dir, mode=0o700, exist_ok=True)
    if os.path.islink(staged_dir):
        sys.exit(f"refusing: {staged_dir} is a symlink")
    staged = os.path.join(staged_dir, name)
    write_private(staged, bluez_info(key))
    return staged


def manual_install_cmd(staged, adapter, pad):
    dest = f"/var/lib/bluetooth/{adapter}/{pad}"
    return "pkexec sh -c " + shlex.quote(f"mkdir -p {shlex.quote(dest)} && install -m 600 {shlex.quote(staged)} {shlex.quote(dest)}/info && systemctl restart bluetooth")


def bluez_paired(pad):
    return "Paired: yes" in btctl("info", pad)


SLOT_NAMES = {"triangle": 0, "circle": 1, "cross": 2, "square": 3, **{b: i for i, b in enumerate(("△", "○", "✕", "□"))},
              **{str(i + 1): i for i in range(4)}}
SLOT_PAIR_WAIT = 120     # s to find the pad in pairing mode


MAC_RE = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")


def bluez_pads():
    """Addresses of the DualSense pads BlueZ knows, by their USB ID (names are user aliases: "DS Black", or anything)."""
    macs = re.findall(r"Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2}) ", btctl("devices"))
    return [m for m in macs if "v054Cp0CE6" in btctl("info", m)]


def pair_slot(pad, slot, apply, wait=SLOT_PAIR_WAIT):
    """Pair from this PC over Bluetooth while the pad is in pairing mode for one slot (PS + that button held > 5 s).
    BlueZ's old pairing for the pad is removed first (it keeps one key per device). Without an agent in the same
    bluetoothctl session BlueZ pairs but does not bond, and then refuses the pad's HID connection."""
    button = SLOT_BUTTONS[slot]
    print(f"controller   {pad}")
    print(f"slot         {button} (PS + {button})")
    print(f"plan         remove BlueZ's pairing for {pad}, find the pad in pairing mode, pair with an agent, trust")
    print("note: the pad replaces what slot " + button + " holds; if this PC is in other slots too, only this one keeps a key "
          "BlueZ has (PS + the other buttons will not connect here until they are paired again)")
    if not apply:
        print("\nDry run only. Re-run with --apply.")
        return True
    adapter = adapter_addr()
    if adapter:
        marker_clear(pad, adapter)                           # BlueZ's key will come from this pairing, not from a USB write
    btctl("remove", pad)
    if "Paired: yes" in btctl("info", pad):                 # the old bond is still there: a "success" later would mean nothing
        print(f"could not remove BlueZ's pairing for {pad}; nothing paired")
        return False
    print(f"Switch the pad off (hold PS ~10 s), then hold PS + {button} until the lightbar flashes quickly...", flush=True)
    p = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)

    def send(cmd):
        p.stdin.write(cmd + "\n")
        p.stdin.flush()

    try:
        send("agent NoInputNoOutput")
        send("default-agent")
        send("scan on")
        end = time.monotonic() + wait
        while pad not in btctl("devices") and time.monotonic() < end:
            time.sleep(1)
        send("scan off")
        if pad not in btctl("devices"):
            print(f"pad not found within {wait} s; nothing paired (BlueZ's old pairing for it is gone: pair again)")
            return False
        print("found; pairing", flush=True)
        send(f"pair {pad}")
        end = time.monotonic() + 30
        while time.monotonic() < end:
            info = btctl("info", pad)
            if "Paired: yes" in info and "Bonded: no" not in info:
                break
            time.sleep(1)
        send(f"trust {pad}")
        time.sleep(1)
        send("quit")
        p.wait(5)
    except (OSError, subprocess.TimeoutExpired):
        p.kill()
    info = btctl("info", pad)
    if "Paired: yes" in info and "Bonded: no" not in info:
        if adapter:
            marker_set(pad, adapter)                         # BlueZ's key and the pad's agree: a cable plug must not re-key
        print(f"Paired into slot {button}. Press PS + {button} to connect.")
        return True
    print("pairing did not complete (no bond). Run it again, or pair over the cable with pair --install --force.")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually write to the controller")
    ap.add_argument("--force", action="store_true", help="re-pair with a fresh key even if the pad already reports this adapter as host")
    ap.add_argument("--device", help="hidraw node of the USB pad to pair (needed when several pads are on cables)")
    ap.add_argument("--no-prompt", action="store_true",
                    help="with --install: nobody can answer a password prompt (a service); check that the root step is approved BEFORE "
                         "the pad is written, and stop if it is not")
    ap.add_argument("--install", action="store_true",
                    help="with --apply: also install the BlueZ pairing file with pkexec and delete the staged copy (used by ds_power auto-pairing)")
    ap.add_argument("--slot", choices=sorted(SLOT_NAMES),
                    help="pair over Bluetooth into this PS + button slot (triangle/circle/cross/square or 1-4) instead of "
                         "over USB: the pad must be in pairing mode for it (PS + the button held over 5 s); with --apply")
    ap.add_argument("--pad", help="with --slot: the pad's Bluetooth address (default: the pad on the cable, or the only "
                                  "DualSense BlueZ knows)")
    a = ap.parse_args()
    if a.slot:
        pad = (a.pad or "").upper()
        if pad and not MAC_RE.fullmatch(pad):
            sys.exit(f"--pad {a.pad!r} is not a Bluetooth address (AA:BB:CC:DD:EE:FF)")
        if not pad:
            try:
                fd = os.open(find_usb_hidraw(a.device), os.O_RDWR)
                info = bytearray(20)
                info[0] = 0x09
                fcntl.ioctl(fd, ioc(20, 0x07), info)
                os.close(fd)
                pad = mac(info[1:7])
            except (OSError, SystemExit):
                known = bluez_pads()
                if len(known) != 1:
                    sys.exit(f"give the pad's address with --pad (BlueZ knows {len(known)} DualSense pads, none on a cable)")
                pad = known[0]
        sys.exit(0 if pair_slot(pad, SLOT_NAMES[a.slot], a.apply) else 1)
    if a.install:
        a.apply = True

    dev = find_usb_hidraw(a.device)
    fd = os.open(dev, os.O_RDWR)
    info = bytearray(20)
    info[0] = 0x09
    fcntl.ioctl(fd, ioc(20, 0x07), info)
    pad, cur_host = mac(info[1:7]), mac(info[10:16])
    adapter = adapter_addr()
    print(f"device       {dev}")
    print(f"controller   {pad}")
    print(f"current host {cur_host}")
    print(f"this adapter {adapter}")
    try:
        slots = host_slots(fd)                               # read-only; PS + △/○/✕/□ picks a slot
        print(f"slots        {describe_slots(slots, adapter)}")
    except OSError:
        slots = None

    # The pad reports only the host *address*, never the key. So "already paired" needs more evidence:
    # we made this pairing ourselves (marker) and BlueZ still has the bond. Otherwise the key may be stale: re-key.
    if cur_host == adapter and not a.force:
        if marker_get(pad, adapter) and bluez_paired(pad):
            print("Already paired to this adapter with a key made by this tool; nothing to do.")
            return
        print("Pad reports this adapter as host, but the key is not known to be current "
              f"({'no BlueZ bond' if not bluez_paired(pad) else 'not paired by this tool'}): re-pairing with a fresh key.")

    helper = next((h for h in HELPERS if os.access(h, os.X_OK)), None)
    if a.apply and a.install and a.no_prompt:                # a service: find out BEFORE the pad is written whether the root step works
        ok, why = check_root_step(helper, adapter, pad) if helper else (False, "no pairing helper installed")
        if not ok:
            sys.exit(f"pkexec step would fail ({why}): the pad was NOT written. If it is not approved without a password, run "
                     "`dualsense-linux-tools setup --system --apply` once, or pair by hand with --install.")
    for line in write_warnings(slots, adapter, cur_host):
        print(f"note: {line}")
    backup = os.path.join(state_dir(), f"backup-{pad.replace(':', '')}-{int(time.time())}.json")
    write_private(backup, json.dumps({"controller": pad, "previous_host": cur_host, "report_09": info.hex()}))
    print(f"backup       {backup}")
    if a.apply:                                              # a dry run writes nothing, so it needs no table backup
        table = backup_host_table(fd, pad)
        if table:
            print(f"host table   {table}")

    key = os.urandom(16)
    print(f"report 0x0A  27 bytes: id=0A host(LE)={bytes(reversed(bytes.fromhex(adapter.replace(':', '')))).hex()} key=<16 random bytes, hidden>")

    if not a.apply:
        print("\nDry run only. Re-run with --apply to write to the controller.")
        return

    marker_clear(pad, adapter)                               # the pad's key changes now: an old marker would later say "nothing to do"
    now_host = write_pairing(fd, adapter, key)
    try:
        b = read_host_report(fd)
        hosts, slots = parse_host_table(b), parse_slots(b)
    except OSError:
        hosts, slots = [], None
    print(f"written. report 0x09 now reports host {now_host}; host table {', '.join(hosts) or 'unreadable'}")
    if slots:
        print(f"slots        {describe_slots(slots, adapter)}")
        hint = slot_hint(slots, adapter)
        if hint:
            print(hint)
    # 0x09 alone is not enough: it read all zero once after a good write, and on one pad kept naming the previous host.
    if now_host != adapter and adapter not in hosts:
        sys.exit(f"neither report 0x09 nor the host table lists {adapter} after the write: not installing the BlueZ pairing "
                 "(nothing was staged). The pad may hold the new key, so an existing pairing with this PC may stop working: "
                 "unplug the pad, plug it in again and run pair --install --force.")
    if now_host != adapter:
        print(f"note: report 0x09 names {now_host}, but the host table lists this adapter: taking the write as done.")

    staged = stage_info(key)
    if a.install:
        if helper:
            with open(staged, "rb") as f:
                r = subprocess.run(["pkexec", helper, adapter, pad], stdin=f)
        else:
            r = subprocess.run(shlex.split(manual_install_cmd(staged, adapter, pad)))
        if r.returncode == 0:
            os.remove(staged)                                    # holds the link key: do not leave it around
            marker_set(pad, adapter)
            print("Installed. Unplug the cable and press the PS button.")
        else:
            print(f"pkexec failed ({r.returncode}); pairing NOT completed. The controller already has the new key, so re-run or install {staged} manually.")
            sys.exit(1)
        return
    print(f"\nStaged BlueZ info at {staged}. Install it and restart bluetoothd:")
    print("  " + manual_install_cmd(staged, adapter, pad))
    print("Then unplug the cable and press the PS button.")


if __name__ == "__main__":
    main()
