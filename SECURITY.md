# Security

This project ships three things that touch privileged parts of the system:

* a **udev rule** (`src/dualsense_linux_tools/data/70-dualsense.rules`) that gives your logged-in user access to DualSense hidraw and USB devices;
* an optional **root helper** (`/usr/local/libexec/dualsense-pair-helper`) plus a **polkit** action or rule (`dualsense-linux-tools setup --system`) that lets USB pairing install the BlueZ pairing file without a password. The helper only writes a DualSense-shaped pairing file for one adapter/pad and restarts bluetoothd, but **any program running as your user can call it** and so overwrite this adapter's pairing key for a controller. Do not install it if that is not acceptable; pairing then asks for a password;
* optional **auto-pair over USB** (off by default).

The Bluetooth link key is a secret. The tools never print it; a staged copy is deleted after installing.

To report a vulnerability, please open a private security advisory on the GitHub repository (Security tab) rather than a public issue.
