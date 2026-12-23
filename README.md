# dualsense-linux-tools: pair a DualSense over USB, like a PS5

Plug a DualSense into a Linux PC, run one command, unplug it and press PS: it connects over Bluetooth with no pairing dialog. Around that, a set of tools for the rest of the pad on Linux: audio and haptics over Bluetooth, idle power saving, and a settings app.

> **Status: experimental.** Tested on **two standard DualSense pads** (firmware details were read from one, `110002a`) and **two PCs**: Ubuntu 26.04 / GNOME / PipeWire, and Fedora-based Bazzite (pairing, auto-pair and the rootless installer). Report layouts come from community projects and may change with other firmware. DualSense Edge, KDE and most distributions are untested; [`docs/DECISIONS.md`](docs/DECISIONS.md) lists what was *not* investigated.

*Not affiliated with or endorsed by Sony. "DualSense" and "PlayStation" are trademarks of Sony Interactive Entertainment. The command is `dualsense-linux-tools`, with the short alias `ds-tools`.*

## What is new here
- **PS5-style USB pairing for Linux.** The pad's pairing reports (0x09 read, 0x0A write: host address plus a 16-byte link key, documented by [others](https://gist.github.com/dogtopus/894da226d73afb3bdd195df41b3a26aa)) are written over USB, and the matching BlueZ pairing file is installed, which BlueZ has no API for. An optional root helper makes that passwordless. We found one earlier Linux implementation of the same idea, [WizGery/ps5-mediatek-fixes](https://github.com/WizGery/ps5-mediatek-fixes) (`vincular.py` plus a root udev rule, aimed at PS5 consoles running Linux); this repo adds the optional passwordless helper, stale-key handling and a GUI switch around it. We found no general-purpose Linux tool for it (searched GitHub and the web; absence of evidence, not proof).
- **A kernel bug write-up.** With the Bluetooth microphone on, the stock `hid-playstation` driver reports the audio frames as phantom stick and button input. `docs/PROTOCOL.md` has the evidence; a fix has been posted to linux-input by someone else (see there).
- **Verified protocol notes** for what we touched, including findings that cost time: the Bluetooth mic needs a keepalive about every 2 s, speaker reports must be paced at 21.333 ms, and pairing a pad that is still connected to another host leaves a half-written pairing.

## What builds on other projects
Bluetooth speaker and haptics, LED/trigger control and PipeWire sinks already exist in other open-source tools (see Prior art); this repo reimplements and verifies them and packages them together without a root service:
- **Audio to the pad:** two PipeWire outputs per connected pad, "DualSense AA:BB:CC" (last three bytes of its address) and "DualSense AA:BB:CC haptics 4ch", that play to that pad's speaker, headphone jack and haptic actuators. Several pads at once each get their own outputs; they appear when the pad connects and are removed about 10 s after it disconnects or powers off. They follow the cable: over USB the same outputs feed the pad's USB sound card. To use your own name, set `"pad_names": {"AA:BB:CC:11:22:33": "Living-room pad"}` in the config file and restart `ds-stream`.
- **Cable preference:** use USB when it is attached, fall back to the kept Bluetooth pairing when it is unplugged. Works with several pads on cables at once: each one is identified from its own USB device, only its Bluetooth link is dropped, and it gets its own USB sound card.
- **Power saving:** lightbar and LEDs off after idle, power-off after a longer idle; microphone off by default.
- **Lightbar colour at connect:** a pad gets the colour saved for it as soon as it connects (Bluetooth or cable), not only after idle dimming. The pad's own blue still shows for about 2.7 s before the PC has a link to it; that part cannot be shortened from software.
- **Host slots:** the pad keeps up to four hosts, one per face button. With the pad off, PS + △, ○, ✕ or □ connects to that slot's device (a PS5 feature since 2025, in the pad's firmware, so it works with any host); a plain PS press goes to the host used last, and if that one is off the pad does not try the others. The Status page shows the slots (read from the pad over the cable; the last value is shown otherwise), for example `△ PS5 · ○ this PC (last used) · ✕ empty · □ empty`, and which button reaches this PC; `pair` prints them too. A USB pairing write updates this PC's slot in place, or takes the oldest one when this PC has none (`pair` says which before it writes). To choose the slot, pair over Bluetooth instead: `dualsense-linux-tools pair --slot cross --apply` (triangle, circle, cross or square), then switch the pad off and hold PS + that button until the lightbar flashes quickly. BlueZ keeps one key per pad, so if this PC is in other slots too, only the newest pairing connects. Name hosts with `host_names` (see Settings).
- **Settings app** (GTK4/libadwaita, tray icon): lightbar, player LEDs, adaptive triggers (through `dualsensectl`), route and volume, power options. With several pads connected, a dropdown in the header picks the pad that Status, lightbar, LEDs, triggers and power-off act on; the lightbar colour is saved per pad.
- **Not included:** making games see a wired pad (see Prior art), firmware updates, the DualSense Edge.

## Install
**Ubuntu / Debian: the .deb from the [latest release](https://github.com/lorek123/dualsense-linux-tools/releases/latest):**
```
sudo apt install ./dualsense-linux-tools_*_all.deb    # pulls in numpy, scipy, dualsensectl, PipeWire tools, BlueZ; GTK 4 + libadwaita are recommended
# needs a release that has the `pkexec` and `dualsensectl` packages (Ubuntu 26.04 does); on older ones use pipx and build dualsensectl yourself
```
It installs the udev rule, the pairing helper (`/usr/libexec`; it asks for the administrator's password) and both user services (enabled for every user; they start at your next login, or run `systemctl --user start ds-power ds-stream`). `apt remove dualsense-linux-tools` takes it all out again; your settings in `~/.config/dualsense-linux-tools` stay. Build it yourself with `packaging/deb/build.sh`. Pairing by hand asks for that password. **Automatic pairing from the background service is opt-in**: the service cannot answer a password prompt, so run `dualsense-linux-tools setup --system --apply` once as your user. It detects the packaged helper and adds only a polkit rule for you, with a single password prompt; `setup --uninstall --system --apply` takes the rule away again, and `apt remove` deletes it if it carries our marker. The helper still refuses anything but a DualSense attached by USB.

**As a Python package (works on immutable distributions too):**
```
pipx install --system-site-packages .       # or: uv tool install --system-site-packages .
dualsense-linux-tools setup                       # dry run: shows what it would check, write and enable
dualsense-linux-tools setup --apply --system      # --system installs the udev rule and the pairing helper (root, once)
```
`--system-site-packages` lets the package use the distribution's GTK 4 / libadwaita for the settings app (numpy and scipy are bundled).

**Still needed from your distribution:** `libopus`, [`dualsensectl`](https://github.com/nowrep/dualsensectl), PipeWire with the `pw-cat`/`pw-cli`/`wpctl` tools, BlueZ, systemd (user session), and for the app GTK 4 + libadwaita (PyGObject). `setup` lists whatever is missing and refuses to apply without `--ignore-missing`. Options: `--autostart` (app in the tray at login), `--no-services`, `--uninstall [--purge]`. Services run the package's own Python, so nothing depends on where this folder is.

**Immutable distributions without `pipx` or `dualsensectl` (Bazzite, Silverblue):** `./install-user.sh` (dry run by default, then `--apply`) needs no root. It creates a venv with numpy and scipy (the OS provides GTK and `gi`), builds `dualsensectl` at a pinned upstream commit inside a `distrobox` container and copies the binary to `~/.local/bin` (it runs on the host; a container wrapper is only the fallback, because a service that calls through the container can hang when the container has to start), then runs `setup --apply`. Only USB pairing needs root, once: `dualsense-linux-tools setup --system --apply` (on Bazzite Steam's udev rules already give your user access to the pad). `--uninstall --apply` removes the venv and the services. Tested on a Bazzite machine with a pad on a cable: install, both services, the per-pad outputs and `dualsensectl` calls (the host-binary install step itself was done by hand there, not by the script); pairing, the settings app and Bluetooth there were not tested.

**From a checkout without installing the package:** `./install.sh` (dry run by default; `--apply`, `--autostart`, `--system`, `--install-deps` for apt, `--uninstall --apply [--purge]`). It uses system Python with numpy/scipy and runs the code from this folder's `src/` (the services get `PYTHONPATH`; it hands the files and services to `dualsense-linux-tools setup`).

> **Security note.** `--system` installs a small root helper (`/usr/local/libexec/dualsense-pair-helper`) and a polkit rule that approves the helper for your user without a password, also for the `ds-power` service (it has no login session, so a prompt could never be answered). Any program running as your user can therefore call the helper, but the helper only installs a DualSense pairing file, only for a pad that is attached by USB at that moment and shows the DualSense's USB identity (it reads the pad's own address over the cable), and never over a pairing that is something other than a DualSense. Skip `--system` if that is not acceptable (the udev rule is then missing too, so install `70-dualsense.rules` yourself and pair with the password prompt). See [`SECURITY.md`](SECURITY.md).

## Quick start
```
dualsense-linux-tools pair                        # pad on USB: dry run, shows controller, current host, this adapter
dualsense-linux-tools pair --install              # write the pairing to the pad and to BlueZ (add --force to re-key)
dualsense-linux-tools firmware                    # each pad's firmware, and whether Sony has a newer one (read only)
```
Before it writes anything, `pair` saves the pad's host table (report 0x0B) to `~/.local/state/dualsense-linux-tools/`. Then unplug the cable and press the PS button. If a pad is connected to another computer over Bluetooth, disconnect or remove it there first, or the pairing can end up half-written (see `docs/PROTOCOL.md`). Open "DualSense Control" from the app grid (or `dualsense-linux-tools gui`), and pick "DualSense <address>" (the last three bytes of the pad's address) as an audio output. The built-in speaker is quiet: the app's volume slider (default 255) is saved and re-sent at every connect; over USB the streamer also raises the pad's USB hardware volume to 100%. A plugged headset mutes the speaker.

## Commands
`dualsense-linux-tools --help` lists them; each has `-h`. Anything that sends to the pad is a dry run until you pass `--send` / `--run` / `--apply` / `--install`.

| Command | What it does |
|---|---|
| `setup` | install/uninstall the user services, launcher and default config (the PipeWire outputs are created at runtime, one pair per pad) |
| `pair` | PS5-style USB pairing (feature reports 0x09/0x0A) and BlueZ pairing file |
| `firmware` | reads feature report 0x20 and Sony's version list; never writes to the pad |
| `gui` | settings app; `--hidden` starts in the tray |
| `power` | service: idle dim/power-off, USB preference, mute LED, mic off at connect, optional auto-pair |
| `stream` | service: audio from the two PipeWire outputs to the pad (Bluetooth reports or USB sound card) |
| `speaker-test`, `speaker-play` | Bluetooth speaker/headphone test tone and WAV player |
| `haptics-test`, `haptics-bridge` | Bluetooth haptics test patterns; system audio to haptics |
| `mic-record` | record the pad's microphone over Bluetooth |

## Settings
Written by the app to `~/.config/dualsense-linux-tools/config.json` and read by the services at start (command-line flags win).

| Key | Default | Meaning |
|---|---|---|
| `dim_after`, `off_after` | 60, 600 s | idle seconds before LEDs go off / the pad powers off (0 = never) |
| `prefer_usb` | true | when the cable is attached, drop Bluetooth and use USB |
| `auto_pair_usb` | false | pair a not-yet-paired pad automatically when it is plugged in |
| `mic_muted_default` | true | mic stream off and mute LED lit at connect; over USB the sound card's capture is switched off |
| `speaker_volume` | 255 | 0-255, sent to the pad at every connect |
| `rumble_attenuation`, `trigger_attenuation` | 0 | vibration strength, 0 = full to 7 = weakest (rumble and haptics; trigger vibration), sent at every connect |
| `led_brightness` | 0 | player and mute LEDs: 0 bright, 1 medium, 2 dim; sent at every connect |
| `speaker_gain` | 2 | the pad's speaker preamp, 0-7, sent at every connect (2 is what the kernel uses on USB; over Bluetooth nothing set it before) |
| `route_auto` | true | follow the pad's headphone jack (speaker when nothing is plugged in), on Bluetooth too |
| `headphone` | false | with `route_auto` false: route audio to the headphone jack instead of the speaker |
| `amp`, `haptics_gain`, `haptics_max`, `direct_max` | 0.9, 3.0, 25, 50 | audio level and haptics strength |
| `haptics_cutoff` | 130 | Hz: haptics derived from the audio take only what is below this (the actuators are strongest at the low end) |
| `lightbars` | unset | `{"AA:BB:...": [R, G, B, brightness]}` per pad (lower-case address), applied when the pad connects and restored after idle dimming; `lightbar` is the fallback for pads without an entry |
| `lightbars_off` | unset | `["aa:bb:...", ...]`: pads whose lightbar is switched off in the app; kept off at connect and after idle dimming |
| `player_leds` | unset | `{"aa:bb:...": N}` per pad, 0 = off, 1-7 = pattern, applied like the lightbar colour; without an entry the pad keeps the pattern the kernel gives it |
| `host_names` | unset | `{"AA:BB:...": "PS5"}`: names for the hosts in the Status page's slots (this PC is always "this PC"); also set from the app: open the "Bluetooth hosts" row |

## Prior art (checked 2026-12)
Other open-source tools cover overlapping ground: [ds5bridge](https://github.com/snooptheone/ds5bridge) and [vds-mango](https://github.com/M0n7y5/vds-mango) (virtual USB DualSense via vhci_hcd so games see a wired pad; vds-mango needs a CachyOS kernel with the same audio-report fix), [mdrv-ds](https://github.com/mdrv/mdrv-ds-linux) (L2CAP proxy), [LinuxAudio4Dualsense5](https://github.com/GeorgLegato/LinuxAudio4Dualsense5) (PipeWire speaker sink + mic source), [SAxense](https://github.com/egormanga/SAxense) (BT haptics PoC), and [dualsensectl](https://github.com/nowrep/dualsensectl), which this project calls for LEDs, triggers and volume. More Bluetooth audio/haptics implementations: [DS5Dongle](https://github.com/loteran/DS5Dongle), [awalol/dualsense-bt-haptics](https://github.com/awalol/dualsense-bt-haptics), [Gcsman110/dualsense-bluetooth-audio](https://github.com/Gcsman110/dualsense-bluetooth-audio), [sendement/dualsense-haptics](https://github.com/sendement/dualsense-haptics). Reports 0x09/0x0A are documented in [this gist](https://gist.github.com/dogtopus/894da226d73afb3bdd195df41b3a26aa). Protocol references: [eddeeh/dualsense-ps5-mitm](https://github.com/eddeeh/dualsense-ps5-mitm) (host table, command channel framing) and [nondebug/dualsense](https://github.com/nondebug/dualsense) (HID report descriptors, WebHID haptics). [ulti/dualsense-bluetooth-audio-haptics-demo](https://github.com/ulti/dualsense-bluetooth-audio-haptics-demo) (browser demo of the same 0x32/0x39 Bluetooth reports; no licence, read for comparison only, nothing copied). Audio and haptics here are therefore not new; the combination without a root service is. This repo differs by needing no root service, no bluetoothd override and no virtual device: it writes reports through hidraw next to the stock driver. It does not make games see a wired pad.

## Known limits
- Tested on two standard DualSense pads (firmware details were read from one) and two PCs (Ubuntu 26.04 on GNOME/Wayland, Bazzite); behaviour elsewhere is unknown. Power savings were never measured (the pad reports battery in 10% steps).
- Games that talk to the pad natively (Proton/libScePad) still need a virtual-USB bridge such as ds5bridge; apps that play to a PipeWire output work.
- Over Bluetooth the mute button toggles only the mute LED; over a cable it also switches the pad's sound card capture off and on (and re-sends the pad's own mute bit after the kernel's), so the LED says what the mic is doing. Enabling the Bluetooth mic stream makes the stock kernel report phantom stick, button and touchpad input (the touchpad is the one a desktop may treat as a mouse); see `docs/PROTOCOL.md` for the kernel side.
- Bluetooth mic quality is poor (30-45% word error vs ~1% for a laptop mic on the same speech) for every mode and volume tried.
- `dualsensectl led-brightness` has no visible effect on this pad; the app does not offer it. Steam writing its own output reports over Bluetooth was not tested.
- The passwordless rule needs polkit 0.106 or newer (JavaScript rules): on Debian 11, Ubuntu 22.04 and older it is ignored, pairing then asks for a password, and auto-pair stops with "pkexec step would fail" before it writes the pad.
- The DualSense Edge is not supported yet (the helper and `pair.py` accept only the standard pad, ID 054C:0CE6); it could not be tested, so it is left for after the release.
- Auto-pair was run end to end on two PCs (Ubuntu 26.04 with the `.deb`, Bazzite with `install-user.sh`) with one of the two pads: plugged into a PC that is not its first host, the pad is paired to it with no prompt, and a PS press then connects it there. The first attempt (polkit approval that needed a login session) hung in the root step and its retry wrote a second key; that is fixed (rule without a session requirement, timeout handled, helper limited to a pad on a cable). The other pad was only paired by hand, and the DualSense Edge, Steam's own input handling and wake from sleep were not tested. The mute LED was watched on both transports; the microphone itself was never recorded.

More in [`docs/PROTOCOL.md`](docs/PROTOCOL.md) (report layouts and findings, written down as verified here) and [`docs/DECISIONS.md`](docs/DECISIONS.md) (decisions, mistakes, what was not investigated).

## Development
```
python3 -m unittest discover -s tests      # hardware-free tests
uvx ruff check . ; uvx --from shellcheck-py shellcheck -x install.sh install-user.sh
pre-commit install                          # ruff, shellcheck, codespell, gitleaks on every commit
```
CI (GitHub Actions) runs ruff, shellcheck, actionlint, `udevadm verify`, codespell, gitleaks (with a rule that fails on any Bluetooth address that is not a made-up example, `.gitleaks.toml`), the tests and a wheel build.

## How this was made
Built with Claude (Anthropic's AI assistant) in Claude Code, and checked by independent read-only AI review passes. The commit trailers say so. The protocol findings and the pairing were checked by the maintainer on real pads; the settings app and the audio path were verified by hand, not by automated tests (the unit tests cover pairing, the root helper, the installers and the services' failure handling).

## License
MIT (see `LICENSE`).
