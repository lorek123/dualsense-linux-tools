# DualSense protocol notes (as verified on this setup)

**Scope and trust.** Everything here was checked on **one standard DualSense** (054c:0ce6, firmware `0x110002a`,
one Bluetooth MAC) with one Bluetooth adapter, Ubuntu 26.04, kernel 7.0.0-44, BlueZ, PipeWire. The layouts
started from community sources (DS5Dongle, SAxense and similar projects, plus Sony's kernel driver) and were
confirmed or corrected by experiment here. Sony publishes none of this. Items marked **(unverified)** were not
tested; see `docs/DECISIONS.md` for what was *not* investigated.

All multi-byte checksums are CRC32 (zlib, little endian). Bluetooth output reports use the CRC seed byte `0xA2`
prepended to the data before hashing; input reports use `0xA1`.

---

## 1. Transports at a glance

| | USB cable | Bluetooth |
|---|---|---|
| Input | hidraw/evdev via `hid-playstation` (report 0x01, 64 B) | report 0x31, 78 B |
| Output (LEDs, triggers, rumble) | report 0x02 | report 0x31 (78 B) |
| Speaker / headphone | USB Audio Class, 4 channels | output report 0x36 / **0x39** (Opus) |
| HD haptics | USB audio channels 3/4 (PCM) | output report 0x32 / 0x39 (3 kHz, int8) |
| Microphone | USB audio capture | Opus frames inside input report 0x31 |

Plugging the cable while Bluetooth is connected leaves the pad on Bluetooth: the kernel driver refuses the USB
HID interface because it is a duplicate (same unique id) of the Bluetooth device. See section 9.

---

## 2. Pairing over USB (PS5 style)

Feature reports on the USB hidraw node (`HID_ID=0003:0000054C:00000CE6`), through `HIDIOCGFEATURE` /
`HIDIOCSFEATURE`:

| Report | Direction | Size | Content |
|---|---|---|---|
| `0x09` | GET | 20 B | `[09][pad MAC, little endian ×6][class 08 25 00][paired host MAC, LE ×6][pad]` |
| `0x0A` | SET (write only; a read returns EPIPE) | 27 B | `[0A][host (adapter) address LE ×6][16-byte link key][4 bytes: the optional CRC field of the public descriptor, sent as 0]` (USB descriptor, published in [nondebug/dualsense](https://github.com/nondebug/dualsense): 26 payload bytes, so 27 with the id; a 23-byte write also worked and both connected over Bluetooth; [WizGery/ps5-mediatek-fixes](https://github.com/WizGery/ps5-mediatek-fixes) also writes 27) |
| `0x08` | SET | 48 B (47 + id) | `[1]`: Fandom wiki "Set Bluetooth control": `1` = ON, `2` = OFF, rest unknown; eddeeh/dualsense-ps5-mitm: `0x02` unpair, `0x01`/`0x11` pair (the PS5 sends `0x01` after it sees PS pressed over USB). Neither source says what the pad does with its host table. **Tested once over USB (2026-12-15, black pad, this PC already rank 0 and current host):** a 48-byte write of `[08 01 00 ...]` was accepted and changed nothing visible in 20 s (pad stayed on USB, no Bluetooth link, host table and `0x09` unchanged), so `0x01` looks like a no-op when Bluetooth is already on. `0x02` and `0x11` were never sent. Over Bluetooth it can disconnect the pad. |

Procedure (`pair.py --apply`): read `0x09` (back up the previous host), generate 16 random bytes as the link key,
write `0x0A`, and write the same key into BlueZ so both sides agree:

```
/var/lib/bluetooth/<adapter>/<pad MAC>/info
[General]  Name=DualSense Wireless Controller, Class=0x002508, SupportedTechnologies=BR/EDR;, Trusted=true ...
[LinkKey]  Key=<32 hex digits, upper case>, Type=4, PINLength=0
[DeviceID] Source=2, Vendor=1356, Product=3302, Version=256
```
then `systemctl restart bluetooth`. Afterwards a PS-button press connects the pad with no pairing dialog; this
survived power cycling. After `--apply` the read-back of `0x09` showed an all-zero host address, which did not
matter in practice. Seen again on both pads (2026-12-20, auto-pair): all zero in the read-back right after the write. On the white pad a
separate process read `0x09` every 0.5 s during the same run and never saw the zero: it went from the old host straight
to this PC, so the all-zero state lasts less than about half a second. Because `0x09` is not a reliable read-back (it also kept naming the previous host
on the black pad after a write that worked, see the host table below), `pair` takes a write as done when `0x09` **or** the
`0x0B` host table lists this adapter afterwards; if neither does, nothing is staged and the "paired by this tool" marker is
dropped so the next run re-keys. Presence in `0x0B` proves less when the adapter was already in the table before the write;
no read-back shows the key itself.

**Do not pair while the pad is connected to another host over Bluetooth** (e.g. cable plugged in while it is still linked to another PC). Observed once: the pad took the new host address but kept its old key (half-written pairing): it connected to the new host for a moment and dropped, and `0x09` read-back stayed stale. Disconnect or remove the pad on the other host first, then pair again with `pair --install --force`; the second attempt worked and the read-back showed the new host immediately. The cause is inferred, not proven.

The link key is a secret: it is never printed or logged, and the staged copy is deleted after installing.

---

**Several hosts (report 0x0B).** `0x0B` (GET, 42 B over USB) is the pad's host table: `[0B][pad MAC LE ×6][class 08 25 00]` then four 7-byte entries `[rank][host MAC LE ×6]` then 4 bytes that read all zero over USB (probably the CRC slot used over Bluetooth) (rank 0 = most recently used; the pad tries hosts in rank order). Seen on one pad: four slots in use (the other project documents three). An earlier note here said that writing `0x0A` for a host already in the table moves it to rank 0. **That did not hold on the black pad (2026-12-15):** `pair --force` updated the key but the host stayed at rank 1, also after a replug, and report `0x09` kept naming the other host as current host. After a real Bluetooth connection to this PC the table read this PC at rank 0, so a connection probably promotes a host; the other hosts stayed in order. **On the white pad the USB write did promote** (2026-12-15, a Bazzite machine as the host): its table read this PC, Bazzite PC, PS5-like, `a console address` before and Bazzite PC, this PC, PS5-like, `a console address` after `0x0A` for the Bazzite PC (written twice with different keys; the pad's current host in `0x09` also changed). **On the black pad a later USB write did promote too** (2026-12-20, auto-pair: Bazzite PC, this PC, PS5-like before; this PC, Bazzite PC, PS5-like after; a PS press then connected here). Why the first black-pad write differed is not known (the black pad's host was behind a PS5-like entry, the white pad's was second), so rank after a USB write cannot be predicted: read `0x0B` afterwards. What the pad does when its rank-0 host is unreachable is not documented anywhere I found. Observed: the white pad with the Bazzite PC (rank 0) switched off and this PC at rank 1: two PS presses connected nothing and BlueZ here logged no attempt; with the Bazzite PC back on, the next press connected to it. The black pad with a powered-off PS5 at rank 0 also went dark instead of reaching this PC (that test was less clean: a PS5 in rest mode can still answer). So no fallback to rank 1 was seen (three presses on two pads; the radio was not observed, so a failed attempt on rank 1 is not excluded). The same MAC can also appear twice with different keys (here the second entry of the Bazzite PC, probably from a Bluetooth bonding made by the pad itself; cause not confirmed). Not tested: what happens when a fifth distinct host is written, and whether the older hosts' keys still work after their slot is moved (the Bazzite PC was offline). Layout from eddeeh/dualsense-ps5-mitm `PROTOCOL.md`, confirmed by reading one pad. `0x0B` is not declared in the USB descriptor, yet the pad answers it.

**The position of an entry is its slot, i.e. the PS-button shortcut** (2026-12-20, black pad, firmware 0x0630). Since a
2025 PS5 system and controller update, a pad keeps up to four hosts and switches with PS + a face button (Sony: △ slot
1, ○ 2, ✕ 3, □ 4; pairing into a slot is the same combination held longer). Table before the test: position 1 Bazzite PC
(rank 1), 2 this PC (rank 0), 3 Bazzite PC again (rank 3), 4 PS5 (rank 2). With the pad off each time: PS + △ lit player
LED 1 and kept blinking (Bazzite PC off), PS + ○ LED 2 and connected here, PS + ✕ LED 3 and kept blinking, PS + □ LED 4
and woke the PS5. So the entry order is fixed per slot and the rank is only recency; the same host in two positions is
the same host paired into two slots. After PS + □ (to the PS5) and then plugging the pad into this PC, the ranks
read Bazzite PC 2, this PC 0, Bazzite PC 3, PS5 1 (positions unchanged). This PC was rank 0 again most likely because the
pad was brought back with PS + ○ before the cable went in: **each Bluetooth connection or pairing makes its host rank
0, the cable does not** (checked below). **A `0x0A` write for a host that is already in a slot updates that slot**
(black pad, `pair --install --force` for this PC in ○ with the oldest slot ✕ held by another host): positions and
ranks were the same after the write, and PS + ○ then connected here with the new key. Not tested: where a write for a
host that is in no slot yet lands (a free slot, the oldest, or a fixed one); that needs a second adapter. **Classic
pairing (Create + PS) with all four slots in use took the slot used longest ago**, as Sony describes: a phone paired
that way landed in ✕, replacing the Bazzite PC's second entry (rank 3), and became rank 0; the others moved down one
(Bazzite PC △ 3, this PC ○ 1, PS5 □ 2). Report `0x09` then named the phone, and plugging the pad into this PC left this
PC at rank 1. After PS + ○ (a Bluetooth connection here) and the cable again, this PC was rank 0 and the phone 1, and
`0x09` named this PC: a connection promotes, and `0x09`'s current host is the rank-0 host.
**A `0x0A` write for a host in no slot, all four in use, takes the slot used longest ago**, like classic pairing, but
**not while the pad is still connected to another device over Bluetooth**: with the phone just paired into ○ and ✕ (this
PC in no slot, the Bazzite PC in △ at rank 3), the write changed nothing that `0x09` or `0x0B` showed, also three seconds
later; after unplugging and plugging the pad in again, this PC was in △ at rank 0 and the Bazzite PC was gone. `pair`
had refused to install the key (nothing confirmed the write), so the pad held a key BlueZ did not have until a second
`pair --install --force`, which updated △ in place; PS + △ then connected. `pair` now warns before writing when all
slots are full (and which one will be replaced) and when the pad's current host is another device.

**Pairing from this PC into a chosen slot works** (black pad, 2026-12-20): with BlueZ's pairing for the pad removed and
the pad in pairing mode for ✕ (PS + ✕ held over 5 s), a normal BlueZ pairing (`bluetoothctl` with `agent
NoInputNoOutput` and `default-agent` in the same session, then `pair`, `trust`) bonded, and PS + ✕ then connected here
on player LED 3. The pad drops the link right after pairing; it reconnects on the next PS + ✕. **Without an agent**
(one-shot `bluetoothctl pair`), the pairing completes but BlueZ does not bond ("Authentication attempt without
agent"), then refuses the HID connection ("Rejected connection from !bonded device"); the pad still keeps the new key
in its slot. Afterwards this PC was in three slots (△ rank 2 with the key of an earlier USB write, ○ rank 1 where the
phone was, ✕ rank 0): both attempts, the unbonded one and the bonded one, took a slot (which button the first
used is not recorded). **BlueZ keeps one key per device, the pad one per slot**, so only the slot holding BlueZ's
current key can connect; the other slots of the same host carry keys nobody here has. `pair`'s "already paired with
a key made by this tool" check cannot see that BlueZ's key was replaced by a Bluetooth pairing (it reported nothing to
do).
`pair --slot <button> --apply` does these steps; on the black pad, `--slot cross` paired and bonded at the first try,
and PS + ✕ then connected here on LED 3.

**Feature reports read over USB (one pad, firmware 110002a; sizes include the id byte).** Only harmless ones were read; `0x80-0x85`, `0xA0`, `0xE0` and `0xF0-0xF5` (command channel, DFU, authentication) were deliberately not touched.

| Report | Descriptor size | Result |
|---|---|---|
| `0x05` calibration | 41 | read 41 B |
| `0x09` pairing info | 20 | read 20 B |
| `0x20` firmware info | 64 | read 64 B |
| `0x22` | 64 | read 64 B (purpose not identified) |
| `0x08` | 48 | EPIPE (write only) |
| `0x21` | 5 | EPIPE (declared, not readable) |
| `0x0B` host table | not declared | read 42 B |

## 3. Bluetooth input report 0x31 (78 bytes)

```
[0]  0x31
[1]  low nibble = TYPE: 1 = gamepad state, 2 = microphone audio frame; high nibble = rolling counter
```
**State report (type 1):** `[2..5]` LX LY RX RY, `[6..7]` L2 R2, `[8]` counter, `[9]` dpad (low nibble, 8 = neutral)
and face buttons, `[10]` shoulders/sticks/create/options, `[11]` PS/touchpad/mute (**mute button = bit 2**),
then motion sensors and touch points; `[74..77]` CRC.

**Microphone frame (type 2):** `[3]` = `0xD4` (the Opus TOC byte), **Opus packet = bytes 3..73 (exactly 71 bytes)**,
`[74..77]` CRC. Mono, 48 kHz, 10 ms per frame, about 100 frames/s. Rules learned the hard way:

* Identify mic frames by the type nibble, `d[1] & 0x0F == 2`. `d[3] == 0xD4` alone is not enough: in state reports
  byte 3 is the left stick Y, so a stick at 0xD4 looks like a mic frame.
* Decode with `libopus` (48 kHz, 1 channel) on exactly 71 bytes; other lengths decode as garbage.
* Do not use the low 3 bits of byte 2 as a sequence counter, do not "conceal" gaps, and do not require "many
  distinct bytes": each of these made the audio worse or dropped quiet frames.
* While the mic is on, the stock kernel driver reports these frames as sticks/buttons (phantom input). See section 8.

---

## 4. Enabling the microphone over Bluetooth

1. `dualsensectl microphone on`, `microphone-volume N` (0-255 accepted, 0-64 effective: see below), `microphone-mode chat|asr|both`.
2. Send a 142-byte output report `0x32` with `[0]=32 [2]=91 [3]=01 [4]=0b11` (`0b10` = off), CRC at 138..141.
3. **Re-send step 2 about every 2 seconds.** Without it the stream silently stops (exact zero samples) after
   roughly 7 to 15 seconds and never resumes. The cause is **not investigated** (a firmware timeout is the
   obvious guess).

`chat` mode (default here) applies the pad's own noise suppression: it outputs digital silence for noise-like
sounds but passes speech. `asr` and `both` were not better in repeated tests. Volume 120-220 was indistinguishable.
The mic is mono (L = R).

---

## 5. Haptics over Bluetooth: output report 0x32 (142 bytes)

```
[0]=32  [1]=00  [2]=91  [3]=07  [4]=FE  [9]=depth(0x20)  [10]=counter  [11]=92  [12]=40
[13..76]  32 stereo frames, int8 interleaved L,R, 3000 Hz  (32/3000 s = 10.67 ms)
[138..141] CRC32 LE over bytes 0..137 with 0xA2 prepended
```
Send about 93.75 reports per second. The pad plays them on its two voice-coil actuators. Square waves and bursts feel
much stronger than sines. Frequency: an early test found little difference between 60 and 200 Hz; a later sweep
(white pad, Bluetooth, 1 s sines at 0.9 of full scale on ch 3/4, `direct_max` 127) felt strongest at 60 Hz and weaker
at each step through 100, 150, 200 and 300 Hz, and every one of them was audible from the pad. With music (20 s of
a song at 0.6 playback volume, speaker on, `haptics_max` 25), a 130 Hz low-pass for the derived haptics felt stronger
and hummed less than the old 250 Hz; `ds-stream`'s default `haptics_cutoff` is 130 since. Strong haptics shake
the built-in speaker (see section 6).

---

## 6. Speaker and headphone over Bluetooth: output report 0x39 (547 bytes)

```
[0]=39  [1]=(seq & 0xF)<<4  [2]=91  [3]=06  [4]=7E
[5..8]  buffer depth (use 128)        [9]=counter (+2 per report)
[10]=D2 [11]=40   [12..139]  two haptics frames (64 B each, same format as section 5)
[140]=D3 (speaker)  or  D6 (headphone jack)   [141]=C8 (200 = Opus frame length)
[142..341] Opus frame A (200 B)       [342..541] Opus frame B (200 B)       [542]=00
[543..546] CRC32 LE over bytes 0..542 with 0xA2 prepended
```
* **Opus settings (libopus via ctypes):** 48 kHz stereo, `OPUS_APPLICATION_RESTRICTED_CELT` (2052), 10 ms frames
  (`OPUS_SET_EXPERT_FRAME_DURATION` = **`OPUS_FRAMESIZE_10_MS` = 5003**; 5006 is 60 ms and fails), CBR 160 kbit/s
  = exactly 200 B per frame, complexity 0.
* **Pacing is critical: one report every 21.333 ms** (matches the 3 kHz haptics rate: 64 frames). 20 ms produced
  a gap every ~1.4 s. Each report carries 20 ms of audio, so about 1.3 ms is missing per report; the pad tolerates
  it. DS5Dongle instead resamples 1024 -> 960 samples (time compression); `ds_stream.py` does the same.
* **Buffer depth byte [5..8]:** 32 = choppy, 48/96 = better, 128 = best.
* **Route/volume** are set separately: `dualsensectl speaker internal|headphone`, `dualsensectl volume N`. The
  internal speaker is quiet: use volume ~200. A plugged headset mutes the internal speaker in hardware. The first
  send after switching route was silent once, before `ds-stream` followed the jack; **not reproduced since**
  (2026-12-20, black pad over Bluetooth, a quiet 1 s tone 0.6 s after each of four plug/unplug changes, with
  `ds-stream` switching the route itself: all four heard in full, in the headset and from the speaker). Restart after
  `ds-stream`'s idle pause (it stops sending after 1 s of silence), measured with the laptop mic next to the pad: 12 of
  12 tones arrived at the same level, about 0.2 s after they were played; 2 of the 6 that came after a pause lost about
  0.1 s of their start, none of the 6 sent while the stream was running (too few to be sure; a short silent lead-in on
  resume would be the fix, at the cost of that much delay on every first sound). `dualsensectl volume N` maps
  255 to speaker volume `0x64`, the top of the range the PS5 uses (`0x3d`-`0x64`); headphone volume gets `N * 0x7f / 255`.
* **Speaker preamp gain** (output report, `valid_flag1` bit 7, `audio_control2` bits 0-2): `hid-playstation` sets 2
  (+6 dB) on USB when no headphone is plugged in; over Bluetooth nobody sets it, so it stays at 0 and the speaker is
  quiet. By ear (black pad, Bluetooth, volume 255, a quiet 1 kHz tone at 0.1 of full scale, 2 s each): gain 0, 2 and 4
  gave a clear step each, none distorted or buzzed. With music (20 s of a song at 0.6 playback, white pad) gain 4 was
  not clearly louder than 2 and did not distort either; values above 4 were **not tested**. Over USB the 63-byte 0x02
  report with only this field enabled was accepted and changed nothing else (lightbar, player and mute LEDs). `ds-stream`
  sends `speaker_gain` (default 2) at every connect.
* **Mic volume** (common byte 6, `valid_flag0` bit 6; black pad over Bluetooth, own mic, chat mode, a steady 1 kHz tone
  from the PC's speakers at 30 cm, 3 s per value, swept from 255 down to 0): 64-255 all about -20 dBFS RMS, so the field
  tops out at 0x40 as the kernel says (an earlier "120-200 indistinguishable" fits); 56 -26, 48 -32, 40 -38 dBFS, about
  0.75 dB per step; 32 and 0 exact zeros, 16 nearly so (-74 dBFS). The pad appears to gate quiet input to digital
  silence (the expected level at 32 is about -44 dBFS), which also explains the exact zeros in silent stretches of
  other recordings. A louder tone clipped at every value from 64 up; an upward sweep gave silence at 0-32 as well.
* **Headset microphone over Bluetooth** (black pad, headset with mic in the jack: input `status[1]` bits 0 and 1 both
  set). In the normal setup, with `ds-stream` running and the output routed to the jack, the Bluetooth mic stream
  carries the **headset mic without anything forced**: with the pad under a cushion and only the headset capsule
  rubbed, the level was about -21 dBFS (mono; a 2-channel decode gave two identical channels). `audio_control`
  (output report, `valid_flag0` bit 7) has, per `dualsensectl`, bit 0 force internal mic, bit 1 force headset mic, bits
  2/3 echo/noise cancellation, 4-5 output path, 6-7 mic mode (1 chat, 2 asr); `dualsensectl microphone-mode` and
  `speaker` rewrite the whole byte. Bit 1 works (capsule rubbed: -12 to -19 dBFS). Bit 0 is not confirmed to keep the
  headset mic out (voice reaches both mics). **Not explained:** while `ds-stream` was stuck (no route sent), both
  force bits gave exact digital silence, also with someone speaking into the headset mic; one earlier "auto uses the
  pad's mic" result was discarded (the headset was rubbed in the wrong place).
* **Vibration attenuation** (output report, `valid_flag1` bit 6, `reduce_motor_power` at common offset 36: bits 0-2
  rumble, bits 4-6 trigger vibration; 0 = full, 7 = weakest; `dualsensectl attenuation R T`). The kernel never sets it.
  On the white pad over Bluetooth, a 1 s kernel FF_RUMBLE at a fixed 0x6000 felt weaker at each of 0, 3 and 7, and almost
  unnoticeable at 7. It also weakens the audio haptics `ds-stream` sends (direct 60 Hz buzz, 0 vs 7: weaker). Trigger
  vibration (R2, `vibration` effect at amplitude 8): only slightly weaker at 3 and 7, and the trigger rattled a lot. Strength
  ceiling, same pad: kernel FF_RUMBLE at 0xFFFF felt about as strong as `ds-stream` direct haptics (150 Hz, 0.9 of full
  scale on ch 3/4) at `direct_max` 127, and clearly stronger than at 50; the rumble rattled a bit more. Attenuation 0 is
  already full strength: there is nothing above it. `ds-stream`
  sends `rumble_attenuation`/`trigger_attenuation` (default 0) at every connect.
* **LED brightness** (output report, `valid_flag2` bit 0, `led_brightness`: 0 bright, 1 medium, 2 dim;
  `dualsensectl led-brightness N`): dims the player LEDs and the mute LED together (white pad, USB, seen by eye); the
  lightbar has its own brightness. The kernel never sets it; `ds-power` sends `led_brightness` (default 0) at connect.
* **Power-save bits** (`valid_flag1` bit 1, `power_save_control`: touch bit 0, motion bit 1, as `dualsensectl`
  defines them): over USB, setting touch+motion (the mute bit kept) changed nothing that could be seen: the white pad
  still sent ~250 reports/s, each with a new motion sample and sensor timestamp. Over Bluetooth the same (black pad,
  output report 0x31 with only this field enabled): ~800 state reports/s, every one with a new motion sample, before,
  during and after. Not used by the tools. Note
  that the kernel writes the whole byte (only the mute bit) on every mute change, so it would undo these bits anyway.
* **Headphone jack over Bluetooth:** the input report's `status[1]` bit 0 (headphone) and bit 1 (mic) are there over
  Bluetooth too, but the kernel reads them only on USB. `ds-stream` follows bit 0 itself (`route_auto`, default on):
  report header `D6`/`D3` and `dualsensectl speaker headphone|internal`. Checked with a headset on the black pad over Bluetooth: one switch per plug and unplug after a 0.3 s settle time (without it, plugging in bounced in/out/in within a second). A quiet tone came out of the headset while it was plugged in and out of the speaker after unplugging. On USB the
  stream follows the jack too (one switch each way).
* A single-frame variant `0x36` (398 B; speaker header `0x93`/`0x96` at byte 77) also works; layout in
  `bt_speaker_test.py` (**not verified as thoroughly**).
* Cross-check against [ulti/dualsense-bluetooth-audio-haptics-demo](https://github.com/ulti/dualsense-bluetooth-audio-haptics-demo) (browser code, read only): same 0x39 layout, `[140]` = `0x13|0xC0` speaker / `0x16|0xC0` headset, same CRC and pacing. Two differences: it sends haptics block tag `0xD0` (instead of `0xD2`) when the haptics are silent, and uses buffer depth 64 where we use 128. Tested the tag by ear on one pad (speaker, volume 255, depth 128): 10 s of silence with `0xD2` and with `0xD0` were both silent, and a 2 s quiet 1 kHz tone with each tag was heard clearly and sounded the same. No audible difference, so we keep `0xD2`; power use and hiss at higher gain were **not measured**. Buffer depth 64 vs 128 tested by ear (3 s quiet tone each, idle system, one pad): same, no dropouts. Not tested under CPU load or with real music; we keep 128 (the value measured best earlier) and did not measure latency.
* Haptics at amplitude above about 40 make speech sound muffled ("underwater"); `ds_stream.py` caps derived
  haptics at 25 and direct haptics at 50.

---

## 7. Rumble, triggers, LEDs

`dualsensectl` (v0.7) wraps these (output report `0x31`, 78 B, with CRC at 74..77 over Bluetooth). Verified to work
over Bluetooth by feel/eye: adaptive trigger effects `feedback`, `weapon`, `vibration`, `off`; lightbar colour and
brightness; player LEDs (**needs the `instant` argument**); mic LED. Findings:

* `lightbar on` restores the default colour, not the last one; send the full `R G B BRIGHTNESS` instead.
* `led-brightness` first seemed to have no visible effect; a later check by eye showed that it dims the player and mute LEDs (section 6).
* Steam or another program can overwrite these output reports (**not tested**: Steam is not installed here).

---

## 7b. Firmware info and the command channel

**Firmware info is feature report `0x20`** (GET, 64 B), not part of the command channel. Read over Bluetooth with `dualsensectl info` on this pad (firmware 110002a): hardware 514, build date Jul 4 2025 10:10:32, firmware type 3, fw version fields 65592 / 131082 / 6, software series 4, update version 0630. Read-only and safe.

**Which firmware image a pad takes.** Sony lists the latest update version per image type at
`https://fwupdater.dl.playstation.net/fwupdater/info.json` (seen: `0004` and `000B` 0x0630, `000E` 0x0641, Edge `0044`
0x0217); images are at `.../fwupdate<type>/<version>/FWUPDATE<type>.bin`. Every image's 256-byte header (fetched by range
request for the four latest) carries, from 0x70: firmware version (LE32, 0x0110002a in `0004` and `000B`), the image
type (LE16 at 0x74: 04, 0B, 0E, 44) and the update version (LE16 at 0x78). Report `0x20` has the same group: bytes
22-23 (`dualsensectl` calls it `sw_series`) next to the firmware version at 28 and the update version at 44. So bytes
22-23 are very likely the pad's image type. Both pads here read 4 (white: hardware 0x513, black: 0x514), so a pad of
another type is still needed to confirm it. `dualsensectl` (newer than 0.7.0) has a USB-only `update` command that
checks the product ID at image offset 0x62, not the type; the pad itself refuses a wrong image at the header (CMAC),
per [nchie/dualsense-updater-rs](https://github.com/nchie/dualsense-updater-rs), which documents the update reports
`0xF4` (command) / `0xF5` (status). `dualsense-linux-tools firmware` only reads `0x20` and the version list.

**Command channel (`0x80` SET / `0x81` GET), untested here.** Every command is `[0x80][DeviceID][ActionID][params]`; the answer comes on `0x81` with the same device and action (shape seen by eddeeh/dualsense-ps5-mitm, ids from the community table on psdevwiki, "DualSense HID Commands"). We **sent nothing** on this channel. Not known: the exact report length, and over Bluetooth the CRC seed for these reports.

| Looks read-only | Device/Action |
|---|---|
| Get MCU unique ID | `01 09` |
| Read PCBAID | `01 04` |
| Read patch info | `09 0D` |
| NVS lock status | `03 03` (0 unlocked, 1 locked) |

**Dangerous, do not guess near these:** Erase Device Info `01 0D` (one byte from Read Device Info `01 0C`), Reset `01 01`, Set BT Address `09 01`, Set bonding `01 0E`, NVS Unlock `03 02`, power charge on/off `02 02`/`02 03`, Set DFU mode and the secure-boot-loader commands (report `0xA0`, said to be ineffective on retail pads), and all Venom/Spider/Bluetooth patch commands (firmware patching).

**Which of these exist on a retail pad.** The white pad's HID descriptor (read from sysfs) declares feature reports
`05 08 09 0A 0B 0C 20 21 22 80 81 82 83 84 85 A0 E0 F0 F1 F2 F4 F5`; `A0` is only 1 byte long. It has **no** `90`/`91`
(gyro offset), `A4` (table ID, OTP, audio codec state) or `A5` (Bluetooth power/radio tables), so the commands on
those reports, and the multi-byte `A0` ones (DFU mode, VDD power, read OTP), cannot be sent to it; psdevwiki itself
says DFU mode does not work on retail pads. The rest is the factory/service set on `80`/`81` (chip firmware patching,
identity writes, NVS lock/unlock, charging on/off, external VDD on/off): none of it switches off touch or motion, and the
tools use none of it.

**Power-save bits, research.** dualsense-ts documents the touch/motion/haptics/audio disable flags as "valid protocol
bits" that "produce no confirmed observable change in our testing" (only the mute flags had an effect), the same as
measured here on USB and Bluetooth. Whether they lower internal power draw would need a current measurement (USB power
meter, full battery); not done.

## 7c. Motion sensors

The kernel driver exposes them as a separate "Motion Sensors" input device (which also registers as an extra `js` joystick node). Measured by reading raw counts from the input report (Bluetooth `0x31`, state reports only: gyro at byte 17, accelerometer at 23, sensor timestamp at 29; USB `0x01`: 16, 22, 28), one pad lying still on a table. Units use the calibration report `0x05` with the kernel's formulas (checked against `hid-playstation.c`): gyro = raw x speed_2x / (|plus-bias|+|minus-bias|), **no bias subtraction** (as the kernel does); accelerometer = (raw - bias) x 16384 / range, in g. This pad: gyro bias (0, -2, 6) counts, speed 540/540 (about 16 counts per deg/s), accel plus/minus x 8201/-8148, y 7838/-8529, z 8319/-8044.

| | Bluetooth idle | Bluetooth, speaker tone playing | USB idle |
|---|---|---|---|
| sensor timestamp step | 1.25 ms | 1.25 ms | 4.05 ms |
| reports per second | about 780-790 | about 696 | 250 |
| arrival interval mean (worst) | 1.27 ms (15 ms) | 1.44 ms (16 ms) | n/a |
| gyro noise sd, deg/s | 0.09-0.13 | about 0.09-0.12 (raw counts 1.5-2.0) | 0.06 |
| gyro mean, deg/s (x, y, z) | -0.04, -0.19, +0.28 | same (raw counts unchanged) | -0.04, -0.17, +0.28 |
| accelerometer noise sd, raw counts | 15-19 | 55-123 | not measured |
| acceleration magnitude, g | 1.053 (sd 0.003) | not measured | 1.053 (sd 0.001-0.002) |

* Repeats: 3 + 2 Bluetooth runs and 2 USB runs of 10 s each agreed to the third decimal on the same pad.
* The pad samples about 3x faster over Bluetooth (1.25 ms step) than over USB (4 ms step), and the noise per sample is correspondingly higher over Bluetooth. The reason for the different rate is not known.
* With the Bluetooth speaker playing, fewer of the reports reach the host (696 vs 785 Hz; the pad's own timestamp step is unchanged), gyro noise and bias do not change, and the accelerometer sees the speaker's vibration. Haptics were silent in that test and would probably add more. The cause of the lower rate is inferred.
* **Open:** the acceleration magnitude is 1.053 g, 5% above 1 g, identical over both transports, so it comes from the pad's calibration data, not the link. The y axis "+1 g" reference (7838) is below what the pad reads at rest (about 8172 raw). The cause is not known (temperature drift, a loose calibration, or a misreading of the fields; the formulas themselves match the kernel).
* **Not tested:** other pads, a second firmware, moving the pad (only rest was measured), and the `0x90`/`0x91` gyro-offset commands from the psdevwiki table. They were deliberately not sent (they would write a calibration into the pad); the one read-only attempt, a GET of `0x91` over USB, returned EPIPE (not declared in the USB descriptor).

## 8. Phantom input while the Bluetooth mic is on (kernel bug)

`hid-playstation` accepts any 78-byte `0x31` report with a valid CRC and parses it as gamepad state. Mic frames
(type 2, `data[1] & 0x0F == 2`) are therefore reported as stick/button events: with the mic on, evdev on stock
kernel 7.0.0-44 showed `ABS_X/Y/RX/RY` sweeping 0..255 and ~250 events on every button. Counts in a 4 s capture:
2743 state reports (type 1) and 400 mic frames (type 2), perfectly separated by the nibble.

**Tags seen (2026-12-17, 10 s each, mic stream on, CRC checked).** Only tags 1 and 2 occur:

| Pad, kernel | State (1) | Mic (2) | Other |
|---|---|---|---|
| black, firmware 0x110002a, 7.0.0-48 (Ubuntu) | 6709 | 999 | 0 |
| white, firmware 0x110002a, 7.3.9 (Bazzite) | 6022 | 999 | 0 |

**The touchpad is affected too.** The touchpad is its own input device and udev tags it `ID_INPUT_TOUCHPAD=1`, so a desktop
treats it as a touchpad. The driver reads the touch fields and the touchpad-click bit from every parsed report, so the mic
frames also give a finger down on most frames and click bits. From the raw mic frames (999 per 10 s): click bit set in 177
(black pad) and 46 (white pad) frames, finger 0 "down" in 817 and 949. This was derived from the report layout and the
driver source; the touchpad event node was not readable here, so the events themselves were **not observed**, and whether
a desktop moved or clicked the pointer was not checked. The gamepad device was observed (below).

**Upstream.** Not ours: the same check (ignore tag 2) was posted to linux-input as "HID: playstation: ignore DualSense
Bluetooth microphone reports" (v1 26 Oct, v2 25 Nov 2026, plus an RFC on 13 Nov; Red Hat bugzilla 2554570). It was not in the
HID `for-next` tree and had no replies in a lore search on 2026-12-17. We dropped our own draft patch.

**Test of v2 (white pad, Bazzite kernel 7.3.9-ogc1.1, 10 s, mic stream on, pad at rest).** A hand port of v2 onto the
7.3.9 `hid-playstation.c` (not the maintainers' exact patch) was built out of tree and loaded:

| Gamepad evdev device | stock driver | v2 port | v2 port, mic off |
|---|---|---|---|
| button events | 1200 (13 codes) | 0 | 0 |
| axis events | 12430 (8 codes) | 2921 (codes 0 and 4) | 3317 (codes 0 and 4) |

The remaining axis events are also there with the mic off, so they are noise of the pad itself, not mic data (their size
varied between runs, about 3000 on two axes and about 100 on one axis). No "Unknown tag" or CRC messages appeared in the
kernel log. Not tested: other firmware, USB, the Edge, runs longer than 10 s, the touchpad event node.

**Other modes (white pad, 2026-12-17).** Tag survey with only tags 1 and 2 in idle (30 s), mic modes `chat`/`asr`/`both`
(10 s each), buttons/sticks/touchpad/mute button (40 s), Bluetooth speaker tone and haptics burst, and a headset in the
jack. The sequence nibble (high nibble of byte 1) went up by exactly 1 on every report, with no gaps. The status bytes
carry the jack state over Bluetooth too (`status[1]` bit 0 headphone, bit 1 mic, bit 2 mic mute); the driver reads them
only on USB.

**Unknown tags and log flooding.** The patch logs `Unknown tag` with `hid_err` on every report with another tag. A virtual
Bluetooth DualSense (`uhid`) fed 1000 frames with tag 3 wrote 1000 lines with v2 as posted. With `hid_err_ratelimited`
and `%u` (a one-line change) the same burst wrote 7 lines (10 per rate-limit window) on a hid.git `for-next` kernel
(7.4.0-rc4, commit `05d8c8475`) booted in QEMU, together with: stock `for-next` turned 200 mic-like frames into 2712 and the
1000-frame burst into 13489 phantom events; both patched kernels gave 0. `checkpatch.pl --strict` is clean on that
change. The `for-next` driver with the fix was also run as an out-of-tree module on 7.3.9 against the real white pad
(two allocator helpers stubbed): 0 button events and only the pad's own axis noise with the mic stream on. Not verified
with that module: lightbar, rumble, battery and touchpad use. A reply with these results was drafted for the thread; it
had not been sent when this was written.

---

## 9. USB cable behaviour

* **Audio (USB Audio Class), 4 channels, S16, 48 kHz.** ch1/ch2 = headphone L/R, **built-in speaker = ch2 (AUX1)**,
  ch3/ch4 = the two haptic actuators (PCM). PipeWire's default HiFi profile exposes only a mono speaker sink that does
  not reach ch2, so the card must use the **Pro Audio** profile (`wpctl set-profile <id> <pro-audio index>`).
* **Loudness over USB:** the pad's USB audio class `PCM` playback control defaults to 80% (-20 dB) and PipeWire's Pro Audio profile does not change it; `amixer -c N sset PCM 100%` is about 10x louder in amplitude. Also set the speaker volume (`dualsensectl volume 255`; 200 was audible but quiet on a 60% tone). `ds_stream.py` sets PCM to 100% when it switches to the cable; the speaker volume is left to the user/GUI. Both were judged by ear only.
* **Cable while Bluetooth is connected:** the audio card appears, but the HID interface is rejected as a duplicate,
  so there is no USB hidraw or input device.
* **Dropping Bluetooth is not enough, and `USBDEVFS_RESET` does not help.** Detaching and reattaching the HID
  interface does: `ioctl(fd, USBDEVFS_IOCTL=0xC0105512, struct{int ifno; int ioctl_code; void *data})` with
  `USBDEVFS_DISCONNECT=0x5516` then `USBDEVFS_CONNECT=0x5517`, `ifno` = the interface of class 3. This needs write
  access to `/dev/bus/usb/BBB/DDD`, which the last rule in `70-dualsense.rules` grants
  (`SUBSYSTEM=="usb" ... TAG+="uaccess"`).
* **Unplugging the cable powers the pad off**; a PS press reconnects over Bluetooth (pairing is kept). After a manual
  `bluetoothctl disconnect` it sometimes needed two PS presses (**not investigated**).

---

## 10. How this repo exposes it to software

| Layer | Name | Behaviour |
|---|---|---|
| PipeWire null sink | `dualsense_bt_<tag>` "DualSense AA:BB:CC" (tag = last 3 address bytes, one per pad) | stereo: speaker audio, haptics derived from the bass |
| PipeWire null sink | `dualsense_bt_4ch_<tag>` "DualSense AA:BB:CC haptics 4ch" | ch1/2 speaker, ch3/4 direct haptics like the wired pad |
| `ds_stream.py` | user service `ds-stream` | supervisor with one child process per pad; each captures its two monitors; Bluetooth -> 0x39 reports; cable -> 4 channels into the USB sound card |
| `ds_power.py` | user service `ds-power` | idle dim/power-off, mute button -> mute LED and the pad's mute bit (on a cable also the card's capture switch); re-sends the bit and LED 1 s after a Bluetooth mic stream ends, because the kernel's phantom flips leave them anywhere (seen: bit left set with the LED off, clear again 0.95 s after the stream), prefers the cable |
| `ds_gui.py` | GTK4/libadwaita app + tray | settings in `~/.config/dualsense-linux-tools/config.json` |

Activity markers in `$XDG_RUNTIME_DIR`: `ds-busy` (touched by anything using the pad; counts as activity for the
idle timer) and `ds-muted` (`1` when the mute LED is lit).
