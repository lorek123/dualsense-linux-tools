# Security

This project ships three things that touch privileged parts of the system:

* a **udev rule** (`src/dualsense_linux_tools/data/70-dualsense.rules`) that gives your logged-in user access to DualSense hidraw and USB devices;
* the **.deb** also writes a polkit rule for the user who installed it (`/etc/polkit-1/rules.d/49-dualsense-pair.rules`, from `postinst`, so that automatic USB pairing works from the `ds-power` service); installing the package therefore grants that user the passwordless helper described below. Opt out with an empty `/etc/dualsense-linux-tools/no-polkit-rule` before installing, or delete the file; `apt remove` deletes it again;
* an optional **root helper** (`/usr/local/libexec/dualsense-pair-helper`) plus a **polkit** action or rule (`dualsense-linux-tools setup --system`) that lets USB pairing install the BlueZ pairing file without a password, also for the `ds-power` service (the rule does not require a login session, because the service has none). The helper only writes a DualSense-shaped pairing file for one adapter/pad and restarts bluetoothd, and it refuses unless a DualSense with that address is attached by USB at that moment (it reads the pad's own address from the cable). **Any program running as your user can still call it** and so overwrite this adapter's pairing key for a pad that is plugged in; it cannot pair anything that is not a DualSense on a cable. Do not install it if that is not acceptable; pairing then asks for a password;
* optional **auto-pair over USB** (off by default).

The Bluetooth link key is a secret. The tools never print it; a staged copy is deleted after installing.

To report a vulnerability, please open a private security advisory on the GitHub repository (Security tab) rather than a public issue.
