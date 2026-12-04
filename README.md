# c6800ia-to-2960x

Turn a Cisco **Catalyst C6800IA** (Instant Access) switch into a normal, standalone **Catalyst 2960-X**.
`c6800-convert` is a Linux command-line tool that does the whole job for you: it serves the firmware,
talks to the switch's console, checks and tests the converted switch, and writes a report.

> [!NOTE]
> **This project was written by Claude**, Anthropic's AI model: the script, the tests, the web UI fix
> and the documentation, including this README. A human maintainer directed the work and ran the
> conversions on real hardware. Read the console output as it runs, and treat the script with the care
> you'd give any tool that reflashes hardware.

![A full conversion of a C6800IA-48FPDR, sped up](docs/demo.gif)

*A real conversion (about an hour), sped up to 80 seconds. Long switch output and waits are shortened,
and serial numbers and MAC addresses are replaced.*

## Is this for you?

C6800IA switches are 2960-X hardware, but they ship with "Instant Access" firmware that only works as a
remote line card of a Catalyst 6500/6800. On their own they do nothing useful. After conversion they run
regular 2960-X IOS and work as independent layer-2 managed switches. A C6800IA-48FPDR, for example, gives
you 48 x 1G PoE+, 2 x 10G SFP+ and FlexStack-Plus stacking.

**Status:** v0.2. Tested end to end on real hardware with a **C6800IA-48FPDR** and IOS **15.2(7)E14**.
Other C6800IA models (such as the 48FPD and 48TD) are the same hardware family but haven't been tried.
Watch the console output as it runs, and report anything that doesn't match what you see here.

**What you get, and what you don't:**

- All layer-2 features work, PoE included, and the web Device Manager is installed. The FlexStack-Plus
  module is recognized.
- Layer 3 doesn't. IOS treats the hardware as a 2960-XR and reports the IP Lite license as unlicensed.
- It runs on **Linux only**.
- You need your own copy of the 2960-X IOS firmware from Cisco. This project doesn't include it. (It can be found with a quick internet search, always verify the checksum before flashing any firmware image)

## What you need

**Hardware**

- **Console cable** to the switch's **CONSOLE** port: a USB-to-RJ45 console cable, or a USB-serial adapter
  with a Cisco rollover cable.
- **Ethernet cable** from your PC to the switch's **MGMT** port. The C6800IA has no USB-A port, so the image
  has to go over Ethernet.
  - A USB Ethernet adapter is ideal.
  - Don't use the port that carries your internet connection. The script warns and asks before it does.

**Software on the PC**

- Linux with Python 3.8 or later. The script needs nothing outside the standard library.
- `iproute2`, `ping` and `sudo`. Most distributions include these.
- `dnsmasq`, which serves the firmware over TFTP:
  - Fedora: `sudo dnf install dnsmasq`
  - Debian/Ubuntu: `sudo apt install dnsmasq-base`
- NetworkManager is optional. Without it, the script uses `ip addr` directly.
- Access to the serial port. Either join the `dialout` group (`sudo usermod -aG dialout $USER`, then log in
  again), or let the script give you temporary access with `setfacl`.

**Firmware**

- `c2960x-universalk9-tar.<version>.tar` from Cisco, plus the MD5 Cisco publishes for it. Downloading it
  needs a Cisco account with the right entitlement. (or search around the internet but do so with caution and check the file hashes).
- Tested release: `c2960x-universalk9-tar.152-7.E14.tar`, MD5 `158c9f369bae8d8c146d7ee711233ac1`.
- A bare `.bin` image also works, but you won't get the web Device Manager.

**Time:** about an hour, mostly waiting.

## Quick start

1. **Get the tool.**

   ```bash
   git clone https://github.com/RickyGrassmuck/c6800ia-to-2960x.git
   cd c6800ia-to-2960x
   ```

2. **Put the firmware somewhere handy.** If you save Cisco's MD5 in a file next to it, named
   `<firmware>.md5`, `<firmware>.md5sum` or `<firmware>.md5.txt`, the script finds it by itself.

3. **Connect the cables.** Console cable to **CONSOLE**, Ethernet to **MGMT**. The switch can be off or
   running its old firmware. The script tells you when to power it on.

4. **Check your setup** (optional, changes nothing):

   ```bash
   ./c6800-convert --preflight c2960x-universalk9-tar.152-7.E14.tar
   ```

5. **Run it:**

   ```bash
   ./c6800-convert c2960x-universalk9-tar.152-7.E14.tar
   ```

   Or run `./c6800-convert` with no arguments and it asks for everything. It shows a plan and asks
   `Start?` before it changes anything.

6. **Follow the prompts.** The one physical step is starting the switch with the **MODE** button held. The
   script tells you when to press it and when to let go. Other prompts ask you to move cables for the port
   tests, which you can skip.

When it finishes, the switch has been reset to factory defaults, and `report.md` in the session folder
lists its model, serial number, versions, health and test results.

**If anything is interrupted, run the same command again.** The script presses Enter on the console,
works out what state the switch is in (boot loader, booting, old firmware or new IOS) and carries on.
It skips steps that are already done. Pass the same `--workdir` if you set one, so the backup isn't redone.

## Don't power off when…

The script shows a red banner during these steps:

- **Boot loader upgrade.** On the first boot, "Upgrading Boot Loader…". The switch restarts by itself
  when it's done.
- **Front-end microcode programming.** On the first full boot of the new IOS.
- **`archive download-sw`.** The console is silent for about 13 minutes while the image is written to
  flash. That's normal.

Pressing Ctrl-C in the script is safe at any time. If the switch is busy with one of these steps, the
script tells you to leave it running.

## What happens during a run

1. **Firmware.** Checks the `.tar` against Cisco's MD5 and extracts the IOS image. It also prepares the fix
   for a blank web Device Manager page on C6800IA models (see [Web Device Manager](#web-device-manager)).
2. **PC setup.** Gives the Ethernet port a private address on a subnet you don't already use, and starts
   `dnsmasq` to serve TFTP, plus DHCP for test devices. With NetworkManager, the address lives in a
   dedicated profile so other profiles don't take over the port. Your firewall is left alone unless you
   pass `--open-firewall` (see [Firewall](#firewall)).
3. **Boot loader.** You power on with MODE held. At the `switch:` prompt the script sets up the network,
   copies the image to flash and sets `BOOT`, so the automatic boot loader upgrade restarts straight into
   the new IOS.
4. **First boot.** Follows the boot loader upgrade and microcode programming, declines the setup dialog and
   stops PnP discovery. If the old firmware starts instead, it walks you through one more MODE-button start.
5. **Old firmware.** Backs up the original Instant Access image to the PC, checks its MD5 against the
   switch, then deletes it from the switch. `--restore` can put it back later.
6. **Web Device Manager.** Installs IOS and the web UI with `archive download-sw`, reboots into that copy
   and applies the fix. `--no-webui` skips this.
7. **Health checks.** Version, image and boot path, MD5, POST results, PSUs, fans, temperature, PoE budget,
   ports and inventory.
8. **Tests.** Web login and an HTTP API call. Interactive runs also offer a front-port data test, a PoE and
   port-to-port test with a camera, phone or access point, and a VLAN isolation test.
9. **Factory reset.** Erases the config, VLANs and PnP files, reloads, and waits for a clean boot.
10. **Report.** Writes `report.md`.

## More ways to run it

### Without questions

```bash
./c6800-convert -y --md5 158c9f369bae8d8c146d7ee711233ac1 \
    --console /dev/ttyUSB0 --iface enx00e04c680001 c2960x-universalk9-tar.152-7.E14.tar
```

Replace `/dev/ttyUSB0` and `enx00e04c680001` with your console device and Ethernet interface
(`ip link` lists interfaces). With `-y` there are no questions. You still have to power the switch on with
MODE held when the script says so; it watches the console and continues by itself. Tests default to
`basic` (health checks and web), because the front-port tests need someone to move cables.

### Converting several switches

Give each unit its own `--workdir`, so each backup and report stay apart. Pass `--keep-network` to keep the
NetworkManager profile between units, and remove it at the end with `./c6800-convert --cleanup`.

```bash
./c6800-convert --workdir switch1 --keep-network c2960x-universalk9-tar.152-7.E14.tar
./c6800-convert --workdir switch2 --keep-network c2960x-universalk9-tar.152-7.E14.tar
./c6800-convert --cleanup
```

### Restoring the original firmware

```bash
./c6800-convert --workdir switch1 --restore        # newest backup in switch1/backup/
./c6800-convert --restore switch1/backup/c6800ia-universalk9-mz.152-4t.E1.tar
```

Use the same cables as for the conversion. The switch should be running the converted 2960-X IOS, or be off.
With no path, `--restore` uses the newest backup in `--workdir`, or in `./*/backup/`.

The script copies the backup back into flash and checks its MD5, points `BOOT` at it, erases the
configuration (`--no-reset` keeps it) and reboots into the Instant Access image. If the backup came from a
different switch (checked by serial number), it asks before going ahead.

The 2960-X IOS stays on flash. The upgraded boot loader also stays, and the Instant Access image boots
with it.

## Troubleshooting

| Message or symptom | What to do |
|---|---|
| `no USB serial console found` | Plug in the console cable. It should appear as `/dev/ttyUSB0` or `/dev/ttyACM0`. Otherwise pass `--console`. |
| `several serial ports …; pass --console` | With `-y` the script can't choose. Pass `--console /dev/…`, or run without `-y` to pick from a list. |
| `You don't have permission to use /dev/…` | Join the `dialout` group and log in again, or let the script use `setfacl` (needs the `acl` package). |
| `no wired Ethernet interface found` | Plug in the USB Ethernet adapter, or pass `--iface`. |
| Warning that the interface carries your internet connection | Use another port. If you really mean it, pass `--allow-internet-iface`. |
| Warning that the interface looks connected to a network | The cable should run only to the switch's MGMT port, because the script runs a DHCP server on it. Override with `--allow-connected-iface`. |
| Firewall warning, or TFTP times out | See [Firewall](#firewall). |
| `Something else listens on UDP port 69` | Another TFTP server is running. Stop it, for example `sudo systemctl stop tftp.socket`. |
| Ports show up as `Gi2/0/1-48` instead of `Gi1/0/…` | The switch kept its stack member number from the Instant Access fabric. That's harmless; `switch 2 renumber 1` and a reload changes it. |
| The run stopped part-way | Run the same command again. It carries on from where the switch is. |

The session folder's `script.log`, `console.log` and `dnsmasq.log` show exactly what happened.

## After the conversion

- **Configuration.** After the factory reset the switch has no configuration and stops at
  `Press RETURN to get started!`. Configure it as you would any 2960-X. With `--no-reset` the test
  configuration stays in the running config but isn't saved.
- **Fan noise.** The fans are inside the power supplies, and IOS has no fan-speed control. One PSU is enough:
  unplug the second to halve the noise. The unpowered PSU then shows `No Input Power` and logs
  `%HARDWARE-5-FAN_NOT_PRESENT`. That's normal.
- **MGMT port.** In IOS it's `FastEthernet0`, a routed port.
- **Selling it.** Describe it as a layer-2 managed switch, and attach `report.md` if it helps.

## Reference

### Options

Run `./c6800-convert --help` for the full list.

| Option | Effect |
|---|---|
| `--md5 HASH` / `--skip-md5` | Cisco's MD5 for the firmware file, or skip the check (not recommended) |
| `--console DEV` | Serial console device. Detected or asked otherwise. |
| `--iface NIC` | Ethernet interface cabled to MGMT |
| `--allow-internet-iface` | Allow the interface that carries the default route |
| `--allow-connected-iface` | Allow an interface that looks connected to a real network (it has a link and an address from a DHCP server). Without it, the script asks, or refuses with `-y`. |
| `--subnet CIDR` | Link subnet. Default: first free of `10.10.10.0/24`, `10.254.254.0/24`, `172.31.254.0/24`, `192.168.254.0/24`. The PC gets `.1` and the switch `.2`. |
| `--open-firewall` | Allow all traffic on the switch-link interface in firewalld or ufw during the run, and undo it afterwards |
| `--tftp-root DIR` | Folder to serve files from. Default `<workdir>/tftp`. |
| `--no-dhcp` | Don't offer DHCP to test devices |
| `--no-webui` | Skip the web Device Manager. The image stays as `flash:<image>.bin`. |
| `--force-webui-patch` | Apply web UI fixes on IOS versions they weren't tested on, in `-y` runs. Interactive runs ask instead. |
| `--no-backup` | Don't back up the original Instant Access firmware |
| `--tests full\|basic\|none` | `full`: health, web, front-port, PoE and VLAN tests (default when interactive). `basic`: health and web (default with `-y`). `none`: health checks only. |
| `--no-reset` | Don't reset to factory defaults at the end. With `--restore`, don't erase the configuration. |
| `--no-wait-final-boot` | Don't wait for the final clean boot |
| `--tftp-boot` | **Experimental.** Boot the image over TFTP instead of copying it to flash first. Saves about 10 minutes but may need one more MODE-button start. Needs the `.tar`. |
| `-y`, `--non-interactive` | No questions |
| `--restore [TAR]` | Put the original Instant Access firmware back from a backup this script made |
| `--keep-network` | Keep the NetworkManager profile afterwards, for converting another unit |
| `--workdir DIR` | Session folder. Default `./c6800-session-<time>`. Reuse it when resuming. |
| `--quiet-console` | Don't mirror the switch console on screen |
| `--preflight` | Check firmware, tools, console and interface, and change nothing |
| `--cleanup` | Remove the network profile kept with `--keep-network`, then exit |
| `--version` | Print the script's version |

### Files written

The session folder (`c6800-session-<time>/`, or your `--workdir`) contains:

| File | Contents |
|---|---|
| `report.md` | Switch details, health checks and test results. A restore writes `report-restore.md`. |
| `console.log` | Everything the switch printed. Passwords the script types are masked. |
| `script.log` | What the script did, including host commands and commands sent to the switch |
| `dnsmasq.log` | TFTP and DHCP activity |
| `backup/c6800ia-...tar` | The original firmware. Keep it if you might want to go back. |
| `backup/c6800ia-...tar.json` | Which switch the backup came from, and its MD5 |
| `firmware/` | The extracted image and the patched web UI files |
| `tftp/` | What the switch downloads. Removed at the end. |

### Firewall

The script never changes your firewall unless you pass `--open-firewall`.

- **Without the flag**, it detects firewalld and ufw. If one is active and may block the switch link, it
  shows how to allow the link yourself and asks whether to continue. With `-y` it warns and continues.
- **With the flag**, it allows all traffic arriving on the switch-link interface, and only that interface,
  for the run. It undoes the change at the end, even if the run fails.
  - **firewalld:** the interface goes into the `trusted` zone. When NetworkManager manages the interface,
    the zone is set on the script's own profile.
  - **ufw:** it adds the rule `allow in on <interface>`.

It opens the whole interface rather than only ports 67 and 69, because TFTP continues on random high ports
after the first packet, and the cable leads only to the switch.

Other nftables or iptables rules aren't checked. If TFTP fails, look at them with `sudo nft list ruleset`.

### Web Device Manager

On C6800IA models the stock web Device Manager shows a blank page after login. The script fixes this by
patching the web UI files from your firmware tar on the PC before installing them. The fix is applied
automatically only on IOS versions it was tested on (currently `15.2(7)E14`). On other versions an
interactive run asks (default no), and a `-y` run skips it unless you pass `--force-webui-patch`.

The browser's developer console shows `XML Parsing Error` and a missing font from the web UI. Both are
harmless.

## Further reading

- [`docs/MANUAL.md`](docs/MANUAL.md): the same procedure done by hand, with the switch commands.
- [`docs/NOTES.md`](docs/NOTES.md): the console behavior the script is built on.
- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md): code layout, tests and the web UI patch format.

## License

[MIT](LICENSE). This covers this project's own code and docs only. Cisco's firmware isn't part of this
project and stays under Cisco's license.

## Disclaimer

Not affiliated with or endorsed by Cisco. Use at your own risk: interrupting a boot loader or microcode
update can make a switch unusable. You need a valid entitlement for the IOS software you load.
