# Development

Notes for people changing `c6800-convert`. If you only want to convert a switch, see the
[README](../README.md).

The code, tests and docs in this repository were written by Claude, Anthropic's AI model, under a human
maintainer's direction.

## Layout

| Path | Contents |
|---|---|
| `c6800-convert` | Entry point; runs `c6800conv.cli.main()` |
| `c6800conv/cli.py` | Options, preflight checks, PC setup and clean-up |
| `c6800conv/procedure.py` | The conversion and restore steps on the switch |
| `c6800conv/console.py`, `switch.py` | Serial console handling and switch commands |
| `c6800conv/hostnet.py`, `services.py`, `firewall.py` | PC network, dnsmasq (TFTP/DHCP), firewall |
| `c6800conv/firmware.py`, `webui.py` | Firmware checks and web UI patching |
| `c6800conv/webui_patches/` | Web UI patch rules (see below) |
| `tests/` | Simulated switch and tests |

The script uses only the Python standard library and supports Python 3.8 and later.

## Tests

`tests/` runs the script's console and conversion code against a simulated switch on a pseudo-terminal
(`tests/fakeswitch.py`). It needs no root, serial adapter or network. The simulator copies behaviour seen on a
real switch's console:

- syslog messages landing after prompts, inside echoed commands and in front of prompts;
- erased `--More--` pagers and scrolled long lines;
- the boot-loader upgrade restart and the PnP delay before the setup dialog;
- Enter presses kept for the dialog;
- optional latency spikes: output stalls of up to a few seconds and slow commands.

It uses fake firmware and serial numbers.

```bash
python3 tests/run_all.py                           # everything, scenarios in parallel, ~5 min
python3 tests/run_all.py --only console            # console handling only, ~1.5 min
python3 tests/run_all.py --logs sim-logs           # keep each scenario's logs
python3 tests/test_scenarios.py storm-1 /tmp/sim   # one scenario, keeping its console.log / script.log
```

Scenario names are the keys of `SCENARIOS` in `tests/test_scenarios.py`.

GitHub Actions (`.github/workflows/tests.yml`) runs:

- **pushes to `main` and pull requests that change code:** the console tests, plus a compile/import check
  on Python 3.8;
- **pull requests to `main`, and manual runs from the Actions tab:** the whole-conversion scenarios as well.

Changes that touch only docs don't start a run.

## Web UI patches

The web Device Manager has a bug on C6800IA models: the page stays blank after login. Patches live in
`c6800conv/webui_patches/`, one folder per patch:

```text
webui_patches/c6800ia-model-name/
    patch.json      what to change, and the IOS versions it was tested on
    cdModelSeg.js   code the patch adds
```

`patch.json` holds these fields:

| Field | Contents |
|---|---|
| `tested_versions` | IOS versions as `show version` prints them, e.g. `15.2(7)E14` |
| `replace` | Regex replacements on the web UI's JavaScript |
| `prepend` | Files to add at the top of a JavaScript file |
| `marker` | A word that shows a file is already patched |
| `expected_files` | For each tested version, exactly which files the patch must change. The patch isn't used if a tar differs. |

A patch is used automatically only on its `tested_versions`. For any other version, an interactive run asks
(default no), and a non-interactive run skips it unless you pass `--force-webui-patch`. The script also
checks the switch is running the same version before copying the files.

To support another IOS release, test the patch there and add the version to `tested_versions` and
`expected_files`. For a different fix, add a new folder. The patches are applied on the PC to the files
inside the firmware tar, so the repository holds only the patch rules, never Cisco's files.

## Background

- [`MANUAL.md`](MANUAL.md): the same procedure done by hand.
- [`NOTES.md`](NOTES.md): the observed console behaviour the script's expectations are based on.
