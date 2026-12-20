"""`dualsense-linux-tools <command> [args]`: one entry point for every tool."""
import importlib
import sys

COMMANDS = {
    "gui": ("ds_gui", "settings app (tray)"),
    "power": ("ds_power", "idle power saving, mute LED, USB preference, auto-pairing (service)"),
    "stream": ("ds_stream", "stream desktop audio to the pad's speaker and haptics (service)"),
    "pair": ("pair", "pair the pad to this PC over USB"),
    "firmware": ("firmware", "show each pad's firmware and whether Sony has a newer one (read only)"),
    "speaker-test": ("bt_speaker_test", "Bluetooth speaker/headphone test tool"),
    "speaker-play": ("bt_speaker_play", "play a WAV file through the pad over Bluetooth"),
    "mic-record": ("bt_mic_record", "record the pad's microphone over Bluetooth"),
    "haptics-test": ("bt_haptics_test", "Bluetooth haptics test patterns"),
    "haptics-bridge": ("haptics_bridge", "audio file or live capture -> haptics"),
    "setup": ("setup_cmd", "install/uninstall services, PipeWire outputs, launcher (dry run by default)"),
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: dualsense-linux-tools COMMAND [ARGS]   (COMMAND -h for its options)\n")
        for name, (_, desc) in COMMANDS.items():
            print(f"  {name:15} {desc}")
        return 0
    if argv[0] == "--version":
        from . import __version__
        print(__version__)
        return 0
    if argv[0] not in COMMANDS:
        print(f"unknown command: {argv[0]} (try --help)", file=sys.stderr)
        return 2
    mod = importlib.import_module("." + COMMANDS[argv[0]][0], __package__)
    sys.argv = [f"dualsense-linux-tools {argv[0]}"] + argv[1:]
    return mod.main()


if __name__ == "__main__":
    sys.exit(main())
