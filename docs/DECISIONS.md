# Decisions, evidence and open questions

Companion to `docs/PROTOCOL.md`. Part 1 records what we decided and why. Part 2 lists what was **not** investigated,
so nobody mistakes a gap for a finding.

## Part 1: Decisions

### Goal and scope
* Goal: pair a standard DualSense to *this* Linux PC the way a PS5 does (over USB), then close the feature gap
  between a PS5 and Linux. DualSense Edge is out of scope.
* **Prior art exists and covers a lot.** ds5bridge, vds-mango/vds, mdrv-ds, LinuxAudio4Dualsense5, SAxense and
  sendement/dualsense-haptics already do Bluetooth audio, haptics and virtual-USB bridging. We did not invent that;
  we reimplemented and verified the protocol ourselves and added: PS5-style USB pairing, a no-root approach, idle power
  saving, cable preference, and a GUI. (Our first summary overstated what was unique.)

### Architecture
| Decision | Why | Trade-off |
|---|---|---|
| Write reports through **hidraw next to the stock kernel driver**; no virtual device, no root service, no `bluetoothd --noplugin=input` | Works on a stock Ubuntu kernel, easy to undo, nothing privileged to maintain | Games that check "is this controller on USB?" (Sony's pad library, Proton audio linking) are **not** served. A virtual-USB bridge (ds5bridge) is the only fix for those. We chose not to install one. |
| Expose audio as **PipeWire null sinks** (one pair per connected pad, "DualSense AA:BB:CC" and "...haptics 4ch", created at runtime by `ds_stream.py`) | Any app can pick them; same names on cable and Bluetooth; each pad gets its own audio | Node names keep the `dualsense_bt_` prefix even on USB; a sink that outlives the pad silently swallows audio (the per-pad stream process exits 10 s after the pad is gone and is restarted on reconnect) |
| **4-channel sink with the wired pad's channel layout** (ch1/2 speaker, ch3/4 haptics) | Lets apps drive the haptic motors directly, like USB audio | Only helps apps that let you choose the output device |
| Haptics **derived from the audio** (250 Hz low-pass, gain 3, max 25) when ch3/4 are silent | Gives every app some haptics | Derived haptics are an approximation, not what a game authors |
| Direct haptics capped at amplitude 50; derived at 25 | Strong haptics made the built-in speaker sound muffled (found by ear) | Weaker vibration; user-tunable in the GUI |
| Reports paced at **21.333 ms** with buffer depth **128**; audio time-compressed 1024->960 | Only setting without gaps (see protocol) | A pitch/tempo change of about 6.7 % in live streaming mode is possible (not audibly assessed) |
| Mic default **`chat` mode, volume 160**, keepalive every 2 s | Best of noisy options; the keepalive was the one real fix | Mic is ~30-45 % word error on base.en vs ~1 % for the laptop mic; no setting beat noise |
| **Mute button never starts the Bluetooth mic stream**; on a cable it switches the pad's sound card capture off/on and re-sends the pad's mute bit and LED 0.3 s after the press | Enabling the mic stream causes phantom stick/button input on stock kernels. On USB, `hid-playstation` itself flips the pad's mic-mute bit and LED on every press from a state of its own (unmuted at connect, never reported), so ours must be re-sent after it; the card switch is what makes "muted" true whatever the kernel does | Over Bluetooth the button changes the LED and state file; nothing records unless a tool asks. If the kernel's report lands after ours the mic is silent while it should be live (never the other way round, the switch is ours) |
| **Prefer the USB cable** when attached (drop BT, re-probe the HID interface); with several cables each pad is identified by reading feature report 0x09 over usbfs (the kernel refuses a USB pad whose Bluetooth link is still up: "Duplicate device found for MAC address"), and each USB sound card is matched to its pad through `/proc/asound/cardN/usbbus` | The user prefers USB when plugged in but wants pairing kept for unplugged use | Needs one extra udev rule; unplugging powers the pad off |
| Optional **auto-pair over USB** (`auto_pair_usb`, off by default; GUI Power page): `ds_power` runs `pair.py --install` once per plug-in when the pad's host differs from this adapter | Same as a PS5; off by default because it rewrites the pairing and restarts bluetoothd (the helper skips both when the stored key is already the same, and puts the old file back if the restart fails; it also keeps the BlueZ alias you gave the pad) | Through a narrow root helper that asks for the administrator's password; passwordless only after the user opts in with `setup --system` (a polkit rule for that user and that helper; see `SECURITY.md` for what any program of that user can then do). Tested end to end on two PCs with one pad (see the auto-pair entry below) |
| Idle saver: lightbar/LEDs off at 60 s, power off at 600 s (configurable) | Battery saving the PS5 also does | Only commands and streaming count as activity; changing app settings alone does not |
| **Microphone off by default** (`mic_muted_default`, GUI Power page): when a pad connects, `ds_power` sends `microphone off`, lights the mute LED and, over USB, switches the sound card's capture off (amixer control `Headset`) and sets PipeWire's mute flag | Nothing should listen unless the user or an app asks | Apps can switch the capture back on or enable the Bluetooth mic themselves. **Correction (2026-12-20):** the earlier "verified for USB (source muted)" only saw PipeWire's flag; a recording showed that `wpctl set-mute` does **not** silence the Pro Audio source (`mute` true, `softMute` false), see the mute entry in Part 2. Verified for Bluetooth (log shows `microphone off` + LED command at connect; the lit LED itself was **not checked by eye**). On a fresh USB attach the LED command once failed (`Failed to open device`) because the HID interface was still re-probing; the mute state file was still written |
| **Do not use `led-brightness`** | Verified by eye: no effect | Control removed from the GUI |
| Everything that changes the device is **dry-run by default** (`--send`, `--apply`, `--run`) | The user asked to be asked before sound, vibration, recording and system changes | One more flag to type |
| Packaged as a **Python package** (`pipx`/`uv tool`, `dualsense-linux-tools setup`) and `install.sh` for checkouts (it hands the files and services to `setup`; the old root wrapper scripts are gone) | Bazzite showed the in-place installer does not travel: system numpy/scipy, `python -I` ignoring user packages, Debian-only package names | `libopus`, `dualsensectl`, PipeWire and BlueZ still come from the distribution; two installers to maintain; the package copies the code, so a `pipx install --force` is needed after editing |
| GUI in **GTK4/libadwaita + a hand-written StatusNotifierItem tray** | Native on GNOME 50; KDE shows the tray natively | Tray menu is a minimal dbusmenu; KDE untested |

### Verified by the user (by feel/ear/eye)
USB pairing and reconnect after power-off; adaptive triggers (all three effects); USB speaker/headphone/headset mic;
USB haptics; BT haptics (including audio-synced); BT speaker and headphone playback; the tray icon and menu;
connect/disconnect notifications; lightbar colour; player LEDs; the 4-channel output on both transports; the
cable-prefer switch and the unplug/PS reconnect round trip; the GUI test tone; two pads on cables at once (each on its own USB sound card, 2026-12-13).

### Mistakes made, and what changed
* A sandbox `install.sh --uninstall --apply` (with scratch XDG paths) still ran `systemctl --user disable --now` on
  the **real** services. Re-enabled; the installer now only touches services when the manager's UnitPath contains
  the target folder.
* Idle power-off fired while the user was working in the GUI, and the idle dimming made GUI changes invisible.
  GUI commands, streaming and recording now count as activity and restoring uses the saved colour.
* Several "worse audio" results were test artefacts (speaker volume 120, a headset left plugged in, the idle
  power-off). Check those first when a sound test is silent.
* An early "best mic setting" (19 % WER) did not reproduce (65 %). Conclusions from 3-sentence runs were retracted.

## Part 2: Not fully investigated

**Auto-pair over USB (tested on a second machine, Bazzite, 2026-12-11)**
* Verified: USB pairing of two pads to a different PC, installed through the root helper with `sudo ... pair --install`, both then connected over Bluetooth after unplugging and pressing PS.
* **Gap:** a pad that already reports this adapter as its host is skipped ("already paired"), but the pad never reveals its key, so a stale key or stale BlueZ bond is not detected. One pad failed to connect for this reason and worked after `pair.py --install --force`. **Fixed afterwards:** `pair.py` (and so auto-pair) now treats a pad as already paired only if its host matches, BlueZ still has the bond, and a marker in `~/.local/state/dualsense-linux-tools/paired.json` shows this tool made the pairing; otherwise it re-keys. Cost: a pad paired by other means is re-keyed once. The marker logic was unit-checked, but the full flow was not re-run on a pad (none was on USB).
* The passwordless polkit path is opt-in and was verified on two machines (see the auto-pair entry below). Its rule is limited to one user and the helper's path; it no longer needs or uses a session.
* The `ds_power` service was not installed on that machine, so the automatic trigger itself was not exercised, only `pair.py` and the helper.

**Hardware and platform coverage**
* At the time of this entry: one controller, one firmware (`0x110002a`), one Bluetooth adapter, Ubuntu 26.04 / kernel 7.0.0-44 / GNOME 50. Later: a second pad and a second PC (Bazzite); see the README's known limits.
  Layout bytes may differ on other firmware or on the DualSense Edge.
* KDE, other distributions and other Bluetooth adapters: untested. (Two pads on cables at once was verified later, 2026-12-13.)
* The report-type nibble (1 = state, 2 = mic) was seen on two pads, both firmware `0x110002a`; other firmware and the Edge are unchecked.

**Protocol**
* Meaning of many header bytes in `0x32`/`0x36`/`0x39` (`[2]=91`, `[3]=06/07`, `[4]=7E/FE`, `[10]=D2`, `[11]=40`, ...).
  They are copied from community sources and tested only by "it plays".
* Why the mic stream dies without a ~2 s keepalive, and whether a longer interval would work.
* Why 21.333 ms pacing is needed and what the buffer-depth bytes really control.
* What `led-brightness` does (nothing visible here), the mic modes' internal DSP, and the real unit of `volume`.
* Why reconnecting after `bluetoothctl disconnect` once took two PS presses. (A first BT headphone send that once came
  out silent was not reproduced with `ds-stream` following the jack: see PROTOCOL.)
* Why the `0x09` read-back showed host `00:00:00:00:00:00` right after pairing (seen on both pads; a 0.5 s poll on 2026-12-20 never caught it, so it lasts under about half a second).
* **USB mic mute, measured (2026-12-20, white pad on a cable, 5 s recordings from the pad's own source while the user talked; deleted afterwards).** PipeWire's mute flag only (`wpctl set-mute`, the old "mic off"): sound passed. PipeWire `softMute`: exact zeros. Sound card switch `Headset` off: exact zeros (it covers the built-in mic, not only the headset). Pad mute bit only (`dualsensectl microphone off`): exact zeros. After two mute presses with the old code the LED said muted while the mic was live: the kernel had cleared the pad's bit. A first attempt recorded the **laptop** mic by mistake (`pw-record --target <id>` reads the number as an object serial and falls back to the default source; target the node name and check `pw-link -l`). With the fix (card switch at once, pad bit and LED re-sent 0.3 s later): after an unmute press there was sound, after a mute press exact zeros. The pad reports its own mute bit in its input report (`status[1]` bit 2: byte 54 over USB, 55 in a Bluetooth state report), so the fix was also checked without recording, on both pads: after every press the bit ended where `ds-power` put it, about 0.38 s after the press, following one or two changes within 10 ms of the press (the kernel's report; whether the pad also flips the bit itself is not known).
* **Bluetooth mic and the mute bit (2026-12-20, white pad, stock 7.0.0-48, 30 s stream without keepalive, user talking).** The pad's mute bit flipped 1513 times (about 50 per second, set about half the time) while the real button was up in all 23,442 state reports: the kernel reads mic frames as presses (section 8 of `docs/PROTOCOL.md`) and flips its mute state each time (inferred from the driver source). The flipping bit did not visibly gate the Bluetooth audio (1-5 % zero samples, not half), and the stream did **not** stop without the keepalive in this run, so the earlier "stops after 7-15 s" did not reproduce (one run; the kernel then was 7.0.0-44) and the idea that a stuck mute bit causes it is not supported. Not done: re-sending `ds-power`'s mute state after a Bluetooth mic stream ends (the bit and LED are left where the last flip put them).
* **Root helper `--check` on hardware (2026-12-20, this PC, .deb 0.2.4, black pad on a cable):** through `pkexec --disable-internal-agent` with the opt-in rule, no prompt: `ok` for the pad, and `refusing: no DualSense with that address is attached by USB` for a made-up address. The same day auto-pair re-paired the black pad from the Bazzite PC to this PC without a prompt, and a PS press after unplugging connected it here; the service was running an outdated 0.2.2 pipx copy at the time, so that run predates the current read-back check.
* **Auto-pair and polkit (2026-12-15).** The first real auto-pair run (a Bazzite PC) hung: the root step needs polkit approval, and `ds-power` is a user service outside any login session, so neither `subject.local` rules nor the action's `allow_active` apply and no agent can ask for a password; the crash after the 180 s timeout then retried and wrote a second key. Decision (user): approve the helper for the installing user without a session requirement, and filter in the root helper instead of in polkit (a rule can only match user and program): the helper refuses unless a DualSense with that address is attached by USB at that moment (its own report 0x09 is read). `setup --system` batches its root steps into one call (one password prompt), recognises the packaged helper and then adds only the rule; the .deb's `postinst` first wrote the rule for `SUDO_USER`/`PKEXEC_UID` (superseded: see the next entry). Residual risk: any process of that user can pair a DualSense that is plugged in (write a new key for it); it cannot pair anything else. A mistake worth remembering: running `setup --system` through the pipx copy (first in PATH) on a .deb system installed a second, unfiltered helper and overwrote the package's polkit action; the setup step now detects the packaged helper.

* **Security review before the first public release (2026-12-16).** An independent read-only review (model: Fable) found no path from an unprivileged process to root code or an arbitrary root write, and these things to change; all were done. (1) The helper only checked the pad's own claim of 054C:0CE6 and its address, so a programmable USB device could name any address and replace the bond of a keyboard or phone: the helper now also requires the HID name, the USB vendor, product and the two USB strings, a real USB parent (a `uhid` device has none), and refuses to overwrite an existing pairing that is not a DualSense. It cannot be perfect (a device that copies a DualSense passes), so the ceiling is documented in `SECURITY.md`. A list of Sony address prefixes was considered and **not** added: it cannot be checked offline here and would lock out pads from future batches. (2) The .deb no longer writes the passwordless rule: auto-pair is off by default, and the rule came back after every upgrade and went to whoever ran `sudo`; it is now `setup --system` (one prompt), removed by `setup --uninstall --system` or `apt remove`. (3) The package no longer ships its own polkit action file: pkexec's generic action asks for the same password, and the file (with `allow_active=yes` in the non-.deb copies) let any local user at the console run the helper; setup removes that older copy. (4) Smaller: private files are opened with `O_NOFOLLOW` and fixed to mode 0600 through the descriptor, the adapter address is validated and the fallback root command quoted, the helper's rollback covers every exception and its `systemctl` call has a timeout, and auto-pair checks `pkexec --disable-internal-agent` **before** writing the pad so a missing rule no longer breaks a working pairing. **Not done:** DualSense Edge support (not testable here: `pair.py` and the helper accept only 0CE6; an improvement after the release); re-keying a pad whose pairing marker is missing although BlueZ has a bond was left as it is (changing it needs hardware tests). A second review pass (2026-12-16) verified these fixes and found three regressions in them, now fixed: the fingerprint matched the one product string measured on our pads, but public dumps of genuine pads show `Wireless Controller` (the helper now accepts both products and their HID names); the pre-check only tested polkit approval, so the helper's own refusals could still come after the re-key (the helper now has `--check ADAPTER PAD`, every check and no write, and auto-pair runs it through pkexec first; a manual `--install` keeps one password prompt); and the existing-pairing check keyed on the stored Bluetooth name (it now accepts the DualSense device id, or its class plus either name). Also: `install.sh --system` uses the packaged helper on a .deb machine, rule user names may contain dots and capitals (JSON-encoded), and the report's last four bytes are the optional CRC field, not unknown. From BlueZ's source (not tested): the HID descriptor of a bonded device comes from the device over SDP, so a radio that knows the key can type. polkit JavaScript rules need 0.106 or newer; on older systems the rule is ignored and auto-pair fails safe. Still unverified: the link-key byte order beyond our own tests, the purpose of the console's `0x08 = 0x02` after `0x0A`, and whether a re-key by the same host reuses a slot.
* Report `0x08` (Bluetooth control): value `0x01` was sent once over USB on the black pad (2026-12-15) and did nothing visible; `0x02` (off/unpair) and `0x11` were deliberately never sent. Writing the pairing over USB (`0x0A`) moved the written host to rank 0 on the white pad but not on the black pad (same method; cause unknown), and a real Bluetooth connection promoted a host on both: do not promise a rank, read the table afterwards. Investigation closed; the GUI shows the host order instead.
* A stick resting at exactly `0xD4` would be misread as a mic frame by our filter (rare, unhandled).

**Audio quality**
* The mic's high word-error rate is attributed to the controller's own processing but not proven (no hardware or
  firmware analysis). All STT numbers come from small samples (3-6 sentences), one STT model (`base.en`, with
  `small.en` tried once), a laptop speaker as the sound source and a room that was not controlled. Treat them as
  directional.
* The speaker path scored 11-24 % word error in separate runs; the spread was never explained.
* Medium-strength haptics over USB caused slight speech cutouts that a larger buffer did not remove; cause unknown.
* USB haptic strength was set by feel and mirrors the Bluetooth scaling; not tuned per game.
* The ~6.7 % time compression in live Bluetooth streaming was never listened to critically for pitch or tempo.

**Integration**
* **Steam** (Steam Input overwriting output reports over Bluetooth) is untested: Steam is not installed here.
* No real game, Proton title or native-controller app was tested against the outputs or against the "wired disguise"
  question. ds5bridge was **not** tried (it needs a root service and `vhci_hcd`).
* Our own draft kernel patch was never loaded (Secure Boot is on here) and was dropped on 2026-12-17: the same fix was already posted to linux-input ("HID: playstation: ignore DualSense Bluetooth microphone reports", v1 26 Oct, v2 25 Nov 2026; also an RFC from 13 Nov). A hand port of v2 was later loaded on the bc250 and worked, and so did a one-line rate-limit change on top, also on a `for-next` kernel in a VM (docs/PROTOCOL.md section 8).
* Nothing was sent upstream (kernel, BlueZ, dualsensectl, Steam).
* No Linux tool for firmware updates exists; none was written.

**Power and GUI**
* **Power savings were never measured.** The pad reports only 10 % battery steps and no voltage/current, and it
  charged during most tests. All "saves power" claims are reasoning, not data.
* GUI items not observed: the autostart switch creating its file (the entry itself validates), the low-battery
  notification, whether the "connected" notification appeared on reconnect, KDE behaviour, narrow-window layout.
* The tray has no real context actions beyond Open/Quit; left-click behaviour differs between shells.

**Privacy and cleanup**
* Voice/room recordings made for the speech tests were deleted at wrap-up; the speech-test tooling is not part of this repository.
