# c6800ia-to-2960x

Turn a Cisco **Catalyst C6800IA** (Instant Access) switch into a normal, standalone **Catalyst 2960-X**.
`c6800-convert` walks you through the whole job, from serving the firmware to testing the converted switch.

The C6800IA-48FPD/48FPDR/48TD and similar models are 2960-X hardware. Out of the box they run
"Instant Access" firmware, which only works as a remote line card of a Catalyst 6500/6800 parent.
After loading regular 2960-X IOS they work as independent managed switches: 48 x 1G PoE+, 2 x 10G SFP+, FlexStack-Plus.

![A full conversion of a C6800IA-48FPDR, sped up](docs/demo.gif)

*A real conversion (about an hour), sped up to 80 seconds. Long switch output and waits are shortened,
and serial numbers and MAC addresses are replaced. Made with [`tools/make_demo.py`](tools/make_demo.py)
and [agg](https://github.com/asciinema/agg) from the session's logs.*

> **Status:** v0.2. Converted a C6800IA-48FPDR end to end on real hardware, including the web UI patch,
> backup, health checks, port/PoE/VLAN tests and the reset. Read the console output as it runs, and report
> anything that doesn't match.

## What the script does

1. **Firmware.** Checks the `.tar` against Cisco's MD5 and extracts the IOS image. It also prepares the web
   Device Manager patch, which fixes a blank page on C6800IA models. The patch is used automatically only on
   the IOS versions it was tested on (see [Web UI patches](#web-ui-patches)).
2. **PC setup.**
   - Gives the Ethernet port you choose a private address. It can be a USB adapter or a spare built-in port.
     The subnet is checked against your existing networks.
   - With NetworkManager, the address lives in a dedicated profile. Its high autoconnect priority stops other
     profiles from taking the port when the link comes up.
   - Checks for firewalld or ufw. It doesn't change the firewall unless you pass `--open-firewall`
     (see [Firewall](#firewall)).
   - Starts `dnsmasq` to serve TFTP from the session folder, plus DHCP for test devices.
3. **Boot loader.**
   - Guides you through powering on with **MODE** held, and tells you when to let go.
   - At the `switch:` prompt it sets up the network and copies the image to flash.
   - It sets `BOOT` before booting, so the automatic boot loader upgrade restarts straight into the new IOS.
4. **First boot.**
   - Follows the boot loader upgrade and the PoE/PHY microcode programming, and warns you not to power off.
   - Declines the setup dialog and stops PnP discovery.
   - If the old image starts after the upgrade (`BOOT` not kept), it walks you through one more MODE-button start.
5. **Old firmware.** Backs up the original Instant Access image to the PC and verifies its MD5 against the
   switch. Then it deletes the image from the switch. `--restore` puts it back later.
6. **Web Device Manager** (default; `--no-webui` skips it).
   - Installs IOS and the web UI into their own directory with `archive download-sw`.
   - Reboots into that copy and applies the web UI patch.
   - Deletes the duplicate loose image.
7. **Health checks.** Version, image and boot path, MD5, POST results, PSUs, fans, temperature, PoE budget,
   ports and inventory.
8. **Tests.**
   - Web interface login and an HTTP API call.
   - Interactive mode adds a front-port data test with the PC on a front port.
   - It also adds a PoE and port-to-port test with a camera, phone or AP, and a VLAN isolation test.
9. **Factory reset.** Erases the config, VLANs and PnP files, reloads, and waits for a clean boot.
10. **Report.** Writes `report.md` with the switch's model, serial, versions, health and test results.
    Use it for your records or a sale listing.

If something is interrupted, **run the same command again**. The script presses Enter on the console, works
out where the switch is, and carries on. It recognises the boot loader, a boot in progress, the old image and
the new IOS, and skips steps that are already done.

## Requirements

- **Linux.** Python 3.8+ (standard library only), `iproute2`, `ping`, `sudo`, and `dnsmasq`:
  - Fedora: `sudo dnf install dnsmasq`
  - Debian/Ubuntu: `sudo apt install dnsmasq-base`
- NetworkManager is optional. Without it, the script uses `ip addr` directly.
- **Console cable** to the switch's **CONSOLE** port: a USB-to-RJ45 console cable, or a USB-serial adapter
  with a rollover cable. You need read/write access to it. Either join the `dialout` group, or let the script
  grant temporary access with `setfacl`.
- **Ethernet cable** from the PC to the switch's **MGMT** port. The C6800IA has no USB-A port, so the image
  has to go over Ethernet.
  - A USB Ethernet adapter is ideal.
  - Don't use the port that carries your internet connection. The script warns and asks before it does.
- **Firmware:** `c2960x-universalk9-tar.<version>.tar` from Cisco, plus Cisco's published MD5.
  - Downloading it needs a Cisco account with the right entitlement.
  - Tested with release `15.2(7)E14` (`c2960x-universalk9-tar.152-7.E14.tar`, MD5
    `158c9f369bae8d8c146d7ee711233ac1`).
  - A bare `.bin` also works, but you won't get the web UI.
- About **an hour**, mostly waiting.

## Quick start

```bash
./c6800-convert                                   # guided: asks for everything
./c6800-convert c2960x-universalk9-tar.152-7.E14.tar
./c6800-convert --preflight c2960x-universalk9-tar.152-7.E14.tar   # check, change nothing
```

If a file named `<firmware>.md5` or `<firmware>.md5sum` holding Cisco's MD5 sits next to the firmware,
the script uses it automatically.

### Non-interactive

```bash
./c6800-convert -y --md5 158c9f369bae8d8c146d7ee711233ac1 \
    --console /dev/ttyUSB0 --iface enx00e04c680001 c2960x-universalk9-tar.152-7.E14.tar
```

With `-y` there are no questions. You still have to power the switch on with MODE held when the script
says so; it watches the console and continues by itself. Tests default to `basic` (health and web), because
the front-port tests need someone to move cables.

### Converting several switches

Use a separate `--workdir` per unit, so each unit's backup and report stay apart. Pass `--keep-network` to
keep the NetworkManager profile between units, and remove it at the end with `./c6800-convert --cleanup`.

### Restoring the original firmware

```bash
./c6800-convert --workdir switch1 --restore        # newest backup in switch1/backup/
./c6800-convert --restore switch1/backup/c6800ia-universalk9-mz.152-4t.E1.tar
```

Use the same cables as for the conversion. The switch should be running the converted 2960-X IOS, or be off.

The script then:

1. Copies the backup back into flash and checks its MD5.
2. Points `BOOT` at it.
3. Erases the configuration. `--no-reset` keeps it.
4. Reboots into the Instant Access image.

The 2960-X IOS stays on flash. The upgraded boot loader also stays, and the Instant Access image boots
with it. If the backup was taken from a different switch (checked by serial
number), the script asks before going ahead.

## Options

| Option | Effect |
|---|---|
| `--md5 HASH` / `--skip-md5` | Cisco's MD5 for the firmware file, or skip the check |
| `--console DEV` | Serial console device (asked or auto-detected otherwise) |
| `--iface NIC` | Ethernet interface cabled to MGMT |
| `--allow-internet-iface` | Allow the interface that carries the default route |
| `--allow-connected-iface` | Allow an interface that looks connected to a real network (it has a link and an address from a DHCP server). Without it, the script asks, or refuses with `-y`, because it would run a DHCP server there. |
| `--subnet CIDR` | Link subnet. Default: first free of `10.10.10.0/24`, `10.254.254.0/24`, `172.31.254.0/24`, `192.168.254.0/24`. The PC gets `.1` and the switch `.2`. |
| `--open-firewall` | Allow all traffic on the switch-link interface in firewalld or ufw during the run, and undo it afterwards. Without it, the firewall is never changed. |
| `--tftp-root DIR` | Folder to serve files from. Default `<workdir>/tftp`. |
| `--no-dhcp` | Don't offer DHCP to test devices |
| `--no-webui` | Skip the web Device Manager. The image stays as `flash:<image>.bin`. |
| `--force-webui-patch` | Use web UI patches on IOS versions they weren't tested on. This is for non-interactive runs; interactive runs ask instead. |
| `--no-backup` | Don't back up the original Instant Access firmware |
| `--tests full\|basic\|none` | Which tests to run (see above) |
| `--no-reset` | Keep the switch configured at the end. Nothing is saved; use `write memory` if you want to keep it. With `--restore`, don't erase the configuration. |
| `--no-wait-final-boot` | Don't wait for the final clean boot |
| `--tftp-boot` | **Experimental.** Boot the image over TFTP instead of copying it to flash first. Saves about 10 minutes, but may need one more MODE-button start. Falls back to copying if the boot loader can't do it. |
| `-y`, `--non-interactive` | No questions |
| `--restore [TAR]` | Put the original Instant Access firmware back from a backup this script made |
| `--keep-network` | Keep the NetworkManager profile afterwards |
| `--workdir DIR` | Session folder. Default `./c6800-session-<time>`. Reuse it when resuming so the backup isn't redone. |
| `--quiet-console` | Don't mirror the switch console on screen |
| `--preflight` | Check everything and change nothing |
| `--cleanup` | Remove the network profile kept with `--keep-network`, then exit |

## Files written

The session folder `c6800-session-<time>/` contains:

| File | Contents |
|---|---|
| `console.log` | Everything the switch printed. Passwords the script types are masked. |
| `script.log` | What the script did, including host commands and commands sent to the switch |
| `dnsmasq.log` | TFTP and DHCP activity |
| `report.md` | Switch details, health checks and test results |
| `backup/c6800ia-...tar` | The original firmware |
| `backup/c6800ia-...tar.json` | Which switch the backup came from, and its MD5 |
| `firmware/` | The extracted image and the patched web UI files |
| `tftp/` | What the switch downloads (hard links or copies). Removed at the end. |

## Don't power off when…

The script shows a red banner during these steps:

- **Boot loader upgrade.** On the first boot, "Upgrading Boot Loader…". The switch restarts by itself
  when it's done.
- **Front-end microcode programming.** On the first full boot of the new IOS.
- **`archive download-sw`.** The console is silent for about 13 minutes while the image is written to
  flash. That's normal.

Ctrl-C in the script is safe at any time. If the switch is busy with one of these steps, the script tells
you to leave it running.

## Firewall

The script never changes your firewall unless you pass `--open-firewall`.

- **Without the flag**, it detects firewalld and ufw. If one is active and may block the switch link, it
  shows how to allow the link yourself and asks whether to continue. With `-y` it warns and continues.
- **With the flag**, it allows all traffic arriving on the switch-link interface, and only that interface,
  for the run. It undoes the change at the end, even if the run fails.
  - **firewalld:** the interface goes into the `trusted` zone. When NetworkManager manages the interface,
    the zone is set on the script's own profile.
  - **ufw:** it adds the rule `allow in on <interface>`.

It opens the whole interface rather than just ports 67 and 69, for two reasons. TFTP continues on random
high ports after the first packet. And the cable leads only to the switch.

Other nftables or iptables rules aren't inspected. If TFTP fails, check them with `sudo nft list ruleset`.

The TFTP server (dnsmasq) runs as your user after start-up, so it can read the session folder.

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

## Good to know

- **Layer 2.** IOS treats the hardware as a 2960-XR and reports the IP Lite (layer 3) licence as
  unlicensed. All layer-2 features work, so describe or sell it as a layer-2 managed switch.
- **Fan noise.** The fans are inside the PSUs and IOS has no fan-speed control. One PSU is enough: unplug
  the second to halve the noise.
  - The unpowered PSU then shows `No Input Power` and logs `%HARDWARE-5-FAN_NOT_PRESENT`. That's normal.
- **Boot loader progress.** The boot loader prints `@` characters as boot progress, not the `#` Cisco's
  documentation shows. The script matches on text, not progress characters.
- **Harmless web UI warnings.** In the browser's developer console the web UI logs `XML Parsing Error`
  (`.json` files are served without a content type) and a missing font, both harmless.
- **MGMT port.** In IOS it's `FastEthernet0`, a routed port. The boot loader's IP settings don't carry over.

See [`docs/MANUAL.md`](docs/MANUAL.md) for the same procedure by hand, and [`docs/NOTES.md`](docs/NOTES.md)
for the observed console behaviour the script is built on.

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
python3 tests/test_scenarios.py storm-1 /tmp/sim   # one scenario, keeping its console.log / script.log
```

GitHub Actions (`.github/workflows/tests.yml`) runs:
- **pushes to `main` and every pull request:** the console tests, plus a compile/import check on Python 3.8;
- **pull requests to `main`, and manual runs from the Actions tab:** the whole-conversion scenarios.

Changes that touch only docs don't start a run.

## Disclaimer

Not affiliated with or endorsed by Cisco. Use at your own risk: interrupting a boot loader or microcode
update can make a switch unusable. You need a valid entitlement for the IOS software you load.
