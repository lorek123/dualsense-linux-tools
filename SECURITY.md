# Security

This project ships these things that touch privileged parts of the system:

* a **udev rule** (`src/dualsense_linux_tools/data/70-dualsense.rules`) that gives your logged-in user access to DualSense hidraw and USB devices;
* a **root helper** (`/usr/libexec/dualsense-pair-helper` from the .deb, `/usr/local/libexec/...` from `setup --system`) that installs the BlueZ pairing file for a pad and restarts bluetoothd. By default it runs through `pkexec` and asks for the administrator's password;
* **opt-in:** `dualsense-linux-tools setup --system` (or `install.sh --system`) also writes a **polkit rule** (`/etc/polkit-1/rules.d/49-dualsense-pair.rules`) that approves that helper for your user without a password, so automatic USB pairing works from the `ds-power` service (it has no login session, so it cannot answer a prompt). Nothing installs the rule unasked: not the .deb, not an upgrade. `setup --uninstall --system` and `apt remove` remove it again (only a file that carries our marker);
* optional **auto-pair over USB** (off by default). It checks that the root step is approved before it writes anything to the pad.

What the helper accepts, because a rule may approve it without a password: only a pairing file of exactly the shape `pair.py` generates; only for a pad that is attached by USB right now and looks like a DualSense (HID name, USB ids, the two USB strings, and its own report 0x09 naming the address; a device made through `uhid` has no USB parent and is refused); and never over an existing pairing that is not a DualSense, so the address of a keyboard or phone cannot be taken over. The DualSense Edge is not accepted yet.

**What this does not protect against.** Any program running as your user can call the helper, and a USB device built to imitate a DualSense passes the checks. With the rule installed, either can therefore write a new link key for an address that is unpaired or already a DualSense, and that restarts bluetoothd (a brief disconnect of every Bluetooth device). A radio that knows the key and spoofs that address would then be a *trusted* Bluetooth device for this PC; it presents itself as a DualSense (a game controller); whether BlueZ would accept other device descriptors from it was not verified, so treat it as potentially able to type. This is why the rule is opt-in. Do not install it on a shared or untrusted machine; without it, pairing asks for a password every time.

The Bluetooth link key is a secret. The tools never print it, pass it to the helper on stdin (never on a command line), and write it only to files that only you can read (mode 0600, symlinks are refused). The staged copy is deleted after a successful install; after a failed one it stays so that the install can be retried, and you should delete `~/.local/state/dualsense-linux-tools/staged/` yourself if you give up.

To report a vulnerability, please open a private security advisory on the GitHub repository (Security tab) rather than a public issue.
