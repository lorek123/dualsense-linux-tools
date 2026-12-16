# Contributing

Bug reports, test results from other pads, distributions and firmware, and small fixes are welcome. The project is
experimental and has one maintainer, so please keep changes focused.

## Before you open an issue
- **Never paste a link key, or a real Bluetooth address of your pads, PC or console.** Replace them (`aa:bb:cc:11:22:33`).
  Logs from `journalctl --user -u ds-power -u ds-stream` and `dualsense-linux-tools pair` (a dry run) are fine once edited.
- **A security problem?** Use "Report a vulnerability" on the Security tab (see [SECURITY.md](SECURITY.md)), not an issue.
- The DualSense Edge is not supported yet; reports from one are useful but cannot be tested by the maintainer.

## Changing code
```
python3 -m unittest discover -s tests      # hardware-free; must stay green
uvx ruff check .
uvx --from shellcheck-py shellcheck -x install.sh install-user.sh
pre-commit install                          # ruff, shellcheck, codespell, gitleaks on every commit
```
- Keep the diff to what the change needs, and add a test when the code can be tested without a pad.
- Anything that writes to a pad, to BlueZ's pairing files or as root needs extra care: say how you tested it and on what
  hardware. Code that touches the pad's 0x80/0x81 command channel (device erase, firmware update) will not be accepted.
- CI also fails on any full Bluetooth address that is not one of the made-up examples (`.gitleaks.toml`). Use `aa:bb:cc:...`
  or `aa:00:00:00:00:01` in tests and docs.
- The project is built with an AI assistant and every change is checked by tests and review passes; if you used one too,
  you stay responsible for what you submit. Say what you verified by hand and what you did not.

Contributions are accepted under the MIT licence of the project (the kernel patch in `kernel/` is GPL-2.0-only).
