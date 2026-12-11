# DualSense on Linux: PS5-style pairing, Bluetooth audio and haptics

Tested on one standard DualSense (054c:0ce6, firmware 110002a), Ubuntu 26.04, kernel 7.0, BlueZ, PipeWire.
Report layouts come from community sources and were verified on this controller only; a firmware update may change them.

**Docs:** [`docs/PROTOCOL.md`](docs/PROTOCOL.md) (report layouts and findings) and [`docs/DECISIONS.md`](docs/DECISIONS.md) (decisions, mistakes, and what was *not* investigated).

> **Status: experimental, tested on one standard DualSense (firmware 110002a) on Ubuntu 26.04 / GNOME.** Other firmware, DualSense Edge, KDE and other distributions are untested; [`docs/DECISIONS.md`](docs/DECISIONS.md) lists what was not investigated. Report layouts come from community projects (see Prior art) and were re-verified here.

> **Security note.** `install.sh --system` can install a small root helper (`/usr/local/libexec/dualsense-pair-helper`) plus a polkit rule/action so USB pairing needs no password. Any program running as your user can then call it and overwrite this adapter's DualSense pairing key. Skip `--system` for the pairing helper if you do not want that (pairing then asks for a password). The udev rule only gives your logged-in user access to the pad.

## Install
**As a Python package (recommended, works on immutable distributions too):**
```
pipx install --system-site-packages .      # or: uv tool install --system-site-packages .   (system site packages give it GTK/libadwaita)
dualsense-improv setup                      # dry run: shows what it would check, write and enable
dualsense-improv setup --apply --system     # --system installs the udev rule and the pairing helper (root, once)
```
The package bundles numpy/scipy in its own environment; `libopus`, `dualsensectl` (https://github.com/nowrep/dualsensectl), PipeWire, BlueZ and, for the settings app, GTK 4 + libadwaita still come from your distribution. Services run the package's own Python, so nothing depends on this folder. `dualsense-improv --help` lists all tools (`gui`, `power`, `stream`, `pair`, `speaker-test`, ...); the old `python3 pair.py`-style wrappers in the repo root still work from a checkout.

**From a checkout, without installing the package:** use `install.sh` as below (system Python with numpy/scipy; it runs the root-level wrappers in this folder).

`./install.sh` is a dry run; `./install.sh --apply` checks dependencies, writes the user services (`ds-power`, `ds-stream`), the two PipeWire outputs, the app launcher and a default config, and enables the services. Options: `--autostart` (GUI in the tray at login), `--system` (udev rule and the passwordless pairing helper, needs root once), `--install-deps` (apt), `--no-services`; `./install.sh --uninstall --apply [--purge]` removes it. The tools run from this folder. Pair the controller separately with `pair.py`.

## Tools
| File | What it does |
|---|---|
| `70-dualsense.rules` | udev `uaccess` rule so hidraw is usable without root (install to `/etc/udev/rules.d/`) |
| `pair.py` | PS5-style pairing over USB: reads report 0x09, writes 0x0A (host address + 16-byte link key), stages the BlueZ `info` file. Dry run by default, `--apply` to write |
| `bt_haptics_test.py`, `haptics_bridge.py` | Bluetooth HD haptics (report 0x32); the bridge turns system audio into haptics |
| `bt_speaker_test.py`, `bt_speaker_play.py` | Bluetooth speaker/headphone (report 0x39, Opus); play a tone or any WAV |
| `ds_stream.py` | Streams system audio to speaker/headphones **and** haptics in one process (pauses on silence) |
| `ds-stream.service` | Always-on user service: anything played to the output **"DualSense (Bluetooth)"** goes to the pad's speaker + haptics (`ds_stream.py --sink --wait`). The sink is created by `~/.config/pipewire/pipewire.conf.d/51-dualsense-bt-sink.conf` or at runtime. A second output **"DualSense (Bluetooth) haptics 4ch"** (`52-dualsense-bt-4ch-sink.conf`) works like the wired pad's USB audio: ch1/2 = speaker, ch3/4 = haptic actuators written directly (low-passed 1.2 kHz, decimated to 3 kHz, max amplitude 50); if ch3/4 are silent, haptics are derived from the audio |
| `ds_gui.py` | **DualSense Control**: GTK4/libadwaita app (Status, Audio, Controls, Power pages), tray icon (StatusNotifierItem: KDE natively, GNOME via the AppIndicator extension), notifications for connect/disconnect/low battery, autostart toggle. Settings are written to `~/.config/dualsense-improv/config.json`, which `ds_power.py` and `ds_stream.py` read at start. Run `python3 ds_gui.py` (or `--hidden` for the tray); `DS_GUI_DEBUG=1` logs every command it sends. Tray menu is a minimal dbusmenu (Open / status / Quit) |
| `kernel/` | Draft `hid-playstation` patch + commit message: ignore Bluetooth mic frames that the driver otherwise reports as phantom stick/button input |
| `bt_mic_record.py` | Records the controller mic over Bluetooth (Opus in 0x31 input reports) |
| `ds_power.py` | Idle power saving (lightbar/LEDs off, then power off) and mute-button mic toggle; runs as `ds-power.service` |
| `speechtest/` | TTS -> speaker -> mic -> STT harness used to measure audio quality objectively |

All send-capable tools are dry-run by default and need `--send` / `--run` / `--apply`.
Use `dualsensectl speaker internal|headphone` and `dualsensectl volume 200` before streaming (internal speaker is quiet; a plugged headset mutes it).

## Protocol notes (verified here)
- **USB pairing**: feature 0x09 (GET: pad MAC, host MAC), 0x0A (SET, 23 B: `0A` + host addr LE + 16-byte key). Do not send 0x08 (can drop the link).
- **BT haptics, report 0x32** (142 B): `[0]=32 [2]=91 [3]=07 [4]=FE [9]=depth [10]=counter [11]=92 [12]=40 [13..76]` 32 stereo int8 frames at 3 kHz, CRC32 LE over bytes 0..137 with 0xA2 prepended.
- **BT speaker/headphone, report 0x39** (547 B): `[1]=seq<<4 [2]=91 [3]=06 [4]=7E [5..8]=depth [9]=counter(+2) [10]=D2 [11]=40 [12..139]` 2 haptics frames, `[140]=D3 (speaker) / D6 (headphone) [141]=C8 [142..541]` 2 Opus frames of 200 B (48 kHz stereo, restricted CELT, 10 ms, CBR 160 kbit/s), CRC over 0..542. Reports must be paced at **21.333 ms**; buffer-depth byte 128 is smoothest.
- **BT mic**: enable with 0x32 `[3]=01 [4]=0b11` and **re-send it every ~2 s**, otherwise the stream dies after 7-15 s. Mic frames are 78-byte 0x31 reports with Opus TOC `0xD4` at byte 3 (identify by that byte only), 71-byte packet at 3..73.
- **0x31 audio vs state**: byte 1 low nibble is 1 for state reports and 2 for mic frames (verified: 2743 vs 400 reports in 4 s). With the mic on, stock kernel 7.0 reports phantom full-range stick motion and button presses from the audio frames; `kernel/` has the patch.
- **0x31 state report**: `[2..5]` sticks, `[6..7]` triggers, `[9..11]` buttons; mute button = byte 11 bit 2.
- Strong haptics (amplitude > ~40) make the speaker sound muffled; ds_stream defaults to max 25.

## Prior art (checked 2026-12)
Other open-source tools cover overlapping ground: [ds5bridge](https://github.com/snooptheone/ds5bridge) and [vds-mango](https://github.com/M0n7y5/vds-mango) (virtual USB DualSense via vhci_hcd so games see a wired pad; vds-mango needs a CachyOS kernel with the same audio-report fix), [mdrv-ds](https://github.com/mdrv/mdrv-ds-linux) (L2CAP proxy), [LinuxAudio4Dualsense5](https://github.com/GeorgLegato/LinuxAudio4Dualsense5) (PipeWire speaker sink + mic source), [SAxense](https://github.com/egormanga/SAxense) (BT haptics PoC). This repo differs by needing no root service, no bluetoothd override and no virtual device: it writes reports through hidraw next to the stock driver. It does not make games see a wired pad.

## USB cable
When the cable is attached, `ds_power.py` (setting `prefer_usb`, default on; GUI switch on the Power page) drops the Bluetooth link and re-probes the USB HID interface, so the pad runs over USB with no replug. The pairing is kept: unplugging turns the pad off and a PS press reconnects it over Bluetooth. The re-probe needs the second rule in `70-dualsense.rules` (user may reset the USB device; `./install.sh --system` installs it). While on USB the idle power-off does not apply. `ds_stream.py` follows the cable too: with it attached, audio played to "DualSense (Bluetooth)" / "DualSense (Bluetooth) haptics 4ch" goes into the pad's USB sound card (Pro Audio profile, set automatically) as 4 channels: ch2 = built-in speaker (mono mix; headphone route puts L/R on ch1/ch2), ch3/4 = haptic actuators (direct from the 4ch output, otherwise derived from the audio). So apps keep using the same two outputs on cable and on Bluetooth. `--no-usb` (or `prefer_usb: false`) keeps it on Bluetooth.

## Known limits
- `dualsensectl led-brightness` has no visible effect on this controller over Bluetooth (checked by eye); the GUI does not offer it. Player LEDs need `player-leds N instant`.
- Games that talk to the pad natively (Proton/libScePad) still need a virtual-USB bridge such as ds5bridge; apps that play to a PipeWire output work with `ds-stream`.
- The mute button toggles only the mute LED (state in `$XDG_RUNTIME_DIR/ds-muted`); enabling the mic stream makes the stock kernel report phantom input until the patch lands.
- Mic quality: 30-45% word error vs ~1% for a laptop mic on the same speech, for every mic mode/volume/filter tried (the controller's own processing).
- Idle saver powers the pad off after 10 min without input (streaming and recording count as activity); press PS to reconnect.
- Battery reports only 10% steps, so power savings are not measured.
- Headphone jack streaming verified clear in both ears (`--headphone --amp 0.3`, `dualsensectl speaker headphone; volume 100`).
- Steam writing its own output reports over Bluetooth was not tested (Steam not installed).

## License
MIT (see `LICENSE`). The kernel patch in `kernel/` is GPL-2.0-only (see `kernel/LICENSE`).
