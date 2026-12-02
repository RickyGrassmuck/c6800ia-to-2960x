# c6800ia-to-2960x

Turn a Cisco **Catalyst C6800IA** (Instant Access) switch into a normal, standalone **Catalyst 2960-X**.
`c6800-convert` walks you through the whole job, from serving the firmware to testing the converted switch.

The C6800IA-48FPD/48FPDR/48TD and similar models are 2960-X hardware. Out of the box they run
"Instant Access" firmware, which only works as a remote line card of a Catalyst 6500/6800 parent.
After loading regular 2960-X IOS they work as independent managed switches: 48 x 1G PoE+, 2 x 10G SFP+, FlexStack-Plus.

> **Status:** v0.1. Written from a complete, logged manual conversion of a C6800IA-48FPDR.
> The script itself has **not yet been run end-to-end on hardware**. Read the console output as it runs,
> and report anything that doesn't match.

## What the script does

1. **Firmware.** Checks the `.tar` against Cisco's MD5 and extracts the IOS image. It also generates a small
   patch for the web Device Manager, which shows a blank page on C6800IA models without it.
2. **PC setup.**
   - Gives the Ethernet port you choose a private address. It can be a USB adapter or a spare built-in port.
     The subnet is checked against your existing networks.
   - With NetworkManager, the address lives in a dedicated profile. Its high autoconnect priority stops other
     profiles from taking the port when the link comes up.
   - Opens the firewall on that port only, using the firewalld `trusted` zone.
   - Starts `dnsmasq` to serve TFTP, plus DHCP for test devices.
3. **Boot loader.**
   - Guides you through powering on with **MODE** held, and tells you when to let go.
   - At the `switch:` prompt it sets up the network and copies the image to flash.
   - It sets `BOOT` before booting, so the automatic boot loader upgrade restarts straight into the new IOS.
4. **First boot.**
   - Follows the boot loader upgrade and the PoE/PHY microcode programming, and warns you not to power off.
   - Declines the setup dialog and stops PnP discovery.
   - If the old image starts after the upgrade (`BOOT` not kept), it walks you through one more MODE-button start.
5. **Old firmware.** Backs up the original Instant Access image to the PC and verifies its MD5 against the
   switch. Then it deletes the image from the switch.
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

Pass `--keep-network` to keep the network profile and TFTP files between units. Clean up at the end with
`./c6800-convert --cleanup`.

## Options

| Option | Effect |
|---|---|
| `--md5 HASH` / `--skip-md5` | Cisco's MD5 for the firmware file, or skip the check |
| `--console DEV` | Serial console device (asked or auto-detected otherwise) |
| `--iface NIC` | Ethernet interface cabled to MGMT |
| `--allow-internet-iface` | Allow the interface that carries the default route |
| `--subnet CIDR` | Link subnet. Default: first free of `10.10.10.0/24`, `10.254.254.0/24`, `172.31.254.0/24`, `192.168.254.0/24`. The PC gets `.1` and the switch `.2`. |
| `--tftp-root DIR` | Default `/var/lib/tftpboot/c6800-convert` |
| `--no-dhcp` | Don't offer DHCP to test devices |
| `--no-webui` | Skip the web Device Manager. The image stays as `flash:<image>.bin`. |
| `--no-backup` | Don't back up the original Instant Access firmware |
| `--tests full\|basic\|none` | Which tests to run (see above) |
| `--no-reset` | Keep the switch configured at the end. Nothing is saved; use `write memory` if you want to keep it. |
| `--no-wait-final-boot` | Don't wait for the final clean boot |
| `--tftp-boot` | **Experimental.** Boot the image over TFTP instead of copying it to flash first. Saves about 10 minutes, but may need one more MODE-button start. Falls back to copying if the boot loader can't do it. |
| `-y`, `--non-interactive` | No questions |
| `--keep-network` | Keep the PC network setup and TFTP files |
| `--workdir DIR` | Session folder. Default `./c6800-session-<time>`. Reuse it when resuming so the backup isn't redone. |
| `--quiet-console` | Don't mirror the switch console on screen |
| `--preflight` | Check everything and change nothing |
| `--cleanup` | Remove the network profile and TFTP files, then exit |

## Files written

The session folder `c6800-session-<time>/` contains:

| File | Contents |
|---|---|
| `console.log` | Everything the switch printed. Passwords the script types are masked. |
| `script.log` | What the script did, including host commands and commands sent to the switch |
| `dnsmasq.log` | TFTP and DHCP activity |
| `report.md` | Switch details, health checks and test results |
| `backup/c6800ia-...tar` | The original firmware |
| `firmware/` | The extracted image and the generated web UI patch |

## Don't power off when…

The script shows a red banner during these steps:

- **Boot loader upgrade.** On the first boot, "Upgrading Boot Loader…". The switch restarts by itself
  when it's done.
- **Front-end microcode programming.** On the first full boot of the new IOS.
- **`archive download-sw`.** The console is silent for about 13 minutes while the image is written to
  flash. That's normal.

Ctrl-C in the script is safe at any time. If the switch is busy with one of these steps, the script tells
you to leave it running.

## Going back to Instant Access

1. Serve `backup/c6800ia-....tar` over TFTP.
2. On the converted switch, run `archive tar /xtract tftp://<pc>/<file>.tar flash:<dir>/`, then
   `boot system flash:<dir>/<dir>.bin`, then reload.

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

## Disclaimer

Not affiliated with or endorsed by Cisco. Use at your own risk: interrupting a boot loader or microcode
update can make a switch unusable. You need a valid entitlement for the IOS software you load.
