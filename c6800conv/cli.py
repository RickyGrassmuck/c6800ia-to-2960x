"""Command line: gather choices, set up the PC, run the conversion (or restore), clean up."""
from __future__ import annotations

import argparse
import glob
import ipaddress
import os
import sys
import time

from . import __version__
from . import firewall
from . import firmware as fwmod
from . import hostnet, services, system, webui
from .console import Console, ConsoleError, PortBusy
from .procedure import ConversionError, Converter, Options
from .switch import SwitchError, cli_name
from .ui import UI, Abort

LEGACY_TFTP_ROOT = "/var/lib/tftpboot/c6800-convert"   # used by v0.1

EPILOG = """\
examples:
  Guided (asks for anything not given on the command line):
    ./c6800-convert
    ./c6800-convert ~/Downloads/c2960x-universalk9-tar.152-7.E14.tar

  Non-interactive (you still power the switch on with MODE held when told to):
    ./c6800-convert -y --md5 158c9f369bae8d8c146d7ee711233ac1 \\
        --console /dev/ttyUSB0 --iface enx00e04c680001 c2960x-universalk9-tar.152-7.E14.tar

  Check everything without changing anything:
    ./c6800-convert --preflight c2960x-universalk9-tar.152-7.E14.tar

  Put the original Instant Access firmware back (backup from an earlier run):
    ./c6800-convert --workdir switch1 --restore
    ./c6800-convert --restore switch1/backup/c6800ia-universalk9-mz.152-4t.E1.tar

  Remove the network profile kept with --keep-network:
    ./c6800-convert --cleanup
"""


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="c6800-convert", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG,
        description="Convert a Cisco Catalyst C6800IA (Instant Access) switch into a standalone "
                    "Catalyst 2960-X running regular IOS, then verify and test it.")
    ap.add_argument("firmware", nargs="?",
                    help="2960-X IOS: c2960x-universalk9-tar.<ver>.tar (recommended: includes the web "
                         "Device Manager) or c2960x-universalk9-mz.<ver>.bin")
    g = ap.add_argument_group("firmware")
    g.add_argument("--md5", help="Cisco's published MD5 of the firmware file (else read from <file>.md5/.md5sum, or asked)")
    g.add_argument("--skip-md5", action="store_true", help="don't check the file against Cisco's MD5 (not recommended)")
    g = ap.add_argument_group("connections")
    g.add_argument("--console", metavar="DEV", help="serial console device, e.g. /dev/ttyUSB0")
    g.add_argument("--iface", metavar="NIC", help="Ethernet interface cabled to the switch's MGMT port")
    g.add_argument("--allow-internet-iface", action="store_true",
                   help="allow using the interface that carries this PC's default route (it gets reconfigured)")
    g.add_argument("--allow-connected-iface", action="store_true",
                   help="allow an interface that looks connected to a real network (it got an address by DHCP); "
                        "the script runs a DHCP server on it")
    g.add_argument("--subnet", help="private /24 for the PC<->switch link (default: first free of "
                                    + ", ".join(hostnet.DEFAULT_SUBNETS) + ")")
    g.add_argument("--open-firewall", action="store_true",
                   help="allow all traffic on the switch-link interface in firewalld/ufw during the run "
                        "(undone at the end). Without it the firewall is never changed")
    g.add_argument("--tftp-root", help="folder files are served from (default: <workdir>/tftp)")
    g.add_argument("--no-dhcp", action="store_true", help="don't run a DHCP server for test devices")
    g = ap.add_argument_group("what to do")
    g.add_argument("--no-webui", action="store_true", help="don't install the web Device Manager (installed by default from the .tar)")
    g.add_argument("--force-webui-patch", action="store_true",
                   help="also apply web UI patches on IOS versions they weren't tested on (non-interactive; "
                        "interactive runs ask instead)")
    g.add_argument("--no-backup", action="store_true", help="don't back up the original Instant Access firmware to this PC")
    g.add_argument("--tests", choices=["full", "basic", "none"],
                   help="full: health + web + front-port/PoE/VLAN tests (default when interactive); "
                        "basic: health + web (default with -y); none: health checks only")
    g.add_argument("--no-reset", action="store_true",
                   help="don't reset the switch to factory defaults at the end (with --restore: don't erase the config)")
    g.add_argument("--no-wait-final-boot", action="store_true", help="don't wait for the final clean boot")
    g.add_argument("--tftp-boot", action="store_true",
                   help="EXPERIMENTAL: boot the image over TFTP from the boot loader instead of copying it to "
                        "flash first (saves ~10 min; may need one extra MODE-button power cycle)")
    g.add_argument("--restore", nargs="?", const="auto", metavar="BACKUP_TAR",
                   help="put the original Instant Access firmware back from a backup this script made "
                        "(default: the newest backup in --workdir or ./*/backup/)")
    g = ap.add_argument_group("running")
    g.add_argument("-y", "--non-interactive", action="store_true",
                   help="no questions: use options/defaults; physical steps are announced and waited for")
    g.add_argument("--keep-network", action="store_true",
                   help="keep the network profile afterwards (for converting another unit)")
    g.add_argument("--workdir", help="folder for logs, report, backup and TFTP files (default ./c6800-session-<time>)")
    g.add_argument("--quiet-console", action="store_true", help="don't mirror the switch console on screen")
    g.add_argument("--preflight", action="store_true", help="check firmware, tools, console and interface; change nothing")
    g.add_argument("--cleanup", action="store_true", help="remove the network profile left by --keep-network, then exit")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = ap.parse_args(argv)
    if a.restore and a.firmware:
        ap.error("--restore doesn't take a firmware file")
    return a


INTRO = """\
C6800IA -> Catalyst 2960-X conversion  (v{ver})

What you need:
  * The switch and its power cord(s).
  * A console cable to the port labelled CONSOLE (USB-to-RJ45 console cable, or USB-serial
    adapter + Cisco rollover cable).
  * An Ethernet cable from this PC to the port labelled MGMT (a USB Ethernet adapter or a
    spare built-in port; this C6800IA has no USB-A port, so the image goes over Ethernet).
  * The 2960-X IOS tar (c2960x-universalk9-tar.<version>.tar) and Cisco's MD5 for it.
  * About an hour, mostly waiting. Never power the switch off while the script says not to.

What happens: the PC gets a private address on that cable and serves the image over TFTP;
you power the switch on holding MODE; the script loads the image, lets the switch upgrade its
boot loader, installs IOS + the web Device Manager, checks and tests the switch, and resets it
to factory defaults. Re-run the same command after any interruption: it detects where the
switch is and carries on.
"""

INTRO_RESTORE = """\
C6800IA: restore the original Instant Access firmware  (v{ver})

Needs the same cables as the conversion (console to CONSOLE, Ethernet to MGMT) and a backup
made by this script. The switch should be running the converted 2960-X IOS (or be off).
"""


class Session:
    def __init__(self, ui: UI, a: argparse.Namespace, workdir: str):
        self.ui, self.a, self.workdir = ui, a, workdir
        self.tftp_root = os.path.abspath(a.tftp_root) if a.tftp_root else os.path.join(workdir, "tftp")
        self.sudo = system.SudoKeeper()
        self.net: hostnet.HostNetwork | None = None
        self.dns: services.Dnsmasq | None = None
        self.con: Console | None = None
        self.conv: Converter | None = None
        self.fw: fwmod.Firmware | None = None
        self.webui_ps: webui.PatchSet | None = None
        self.backup: str | None = None
        self.firewalls: list[firewall.Firewall] = []      # ones to open (--open-firewall)
        self.opened: list[firewall.Firewall] = []
        self.need_acl = False
        self.host_changed = False      # network/TFTP set up on this PC (so cleanup applies)

    # ---------------------------------------------------------------- choices
    def choose_firmware(self) -> fwmod.Firmware:
        ui, a = self.ui, self.a
        ui.step("1. Firmware")
        path = a.firmware
        if not path:
            found = sorted(set(glob.glob("c2960x-universalk9-tar.*.tar") + glob.glob("c2960x-universalk9-mz.*.bin")))
            found.sort(key=lambda p: (not p.endswith(".tar"), p))
            if found and ui.interactive:
                i = ui.choose("Firmware files in this folder:", found + ["Enter a path"], 0)
                path = found[i] if i < len(found) else None
            if not path:
                path = ui.ask("Path to the 2960-X IOS file (.tar recommended)")
        path = os.path.abspath(os.path.expanduser(path))
        md5 = None
        if not a.skip_md5:
            md5 = a.md5 or fwmod.find_md5_sidecar(path)
            if md5:
                ui.info(f"Expected MD5: {md5}" + ("" if a.md5 else " (from the .md5 file next to it)"))
            elif ui.interactive:
                md5 = ui.ask(f"Paste the MD5 Cisco lists for {os.path.basename(path)} (Enter to skip the check)", "") or None
                if not md5:
                    ui.warn("Skipping the MD5 check. A corrupt image can leave the switch unbootable.")
            else:
                raise Abort("give --md5 (Cisco's published MD5), put it in <file>.md5, or pass --skip-md5")
        fw = fwmod.load(path, self.workdir, md5, ui.info)
        ui.ok(f"Firmware: IOS {fw.version} ({fw.kind}), image {fw.bin_name}")
        if fw.kind == "bin" and not a.no_webui:
            ui.warn("A .bin has no web Device Manager; it will be skipped. Use the .tar to get it.")
        if a.tftp_boot and not fw.tar_path:
            raise Abort("--tftp-boot needs the .tar (the image is installed from it afterwards)")
        if fw.kind == "tar" and fw.tar_path and not a.no_webui:
            try:
                chosen, untested = webui.select(fw.version, ui, a.force_webui_patch)
                self.webui_ps = webui.build(chosen, untested, fw.tar_path, fw.image_base, fw.version,
                                            os.path.join(self.workdir, "firmware"), ui.info, ui.warn)
            except webui.WebUIPatchError as e:
                raise Abort(f"web UI patch problem: {e}")
            if not self.webui_ps.files:
                ui.warn("The web Device Manager will be installed without a patch. On C6800IA models it "
                        "probably shows a blank page after login (the switch itself works fine).")
        return fw

    def choose_backup(self) -> str:
        ui, a = self.ui, self.a
        ui.step("1. Backup to restore")
        if a.restore != "auto":
            path = os.path.abspath(os.path.expanduser(a.restore))
        else:
            pats = ([os.path.join(self.workdir, "backup", "c6800ia-*.tar")] if a.workdir else []) + \
                   ["*/backup/c6800ia-*.tar", "c6800ia-*.tar"]
            found = sorted({os.path.abspath(p) for pat in pats for p in glob.glob(pat)},
                           key=os.path.getmtime, reverse=True)
            if not found:
                raise Abort("no backup found (looked in <workdir>/backup and ./*/backup); give the path: "
                            "--restore path/to/c6800ia-....tar")
            if len(found) > 1 and ui.interactive:
                path = found[ui.choose("Which backup?", found, 0)]
            else:
                path = found[0]
                if len(found) > 1:
                    ui.info(f"Several backups found; using the newest. Others: {', '.join(found[1:])}")
        name = os.path.basename(path)
        if not (os.path.isfile(path) and name.startswith("c6800ia-") and name.endswith(".tar")):
            raise Abort(f"{path}: expected a c6800ia-....tar backup made by this script")
        try:
            fwmod.check_backup_tar(path)
        except fwmod.FirmwareError as e:
            raise Abort(str(e))
        inner = fwmod.inner_bin_md5(path)
        if not inner:
            raise Abort(f"{path} has no .bin inside")
        try:                               # names typed onto the switch later: check them now
            cli_name(name, "backup file name")
            cli_name(inner[0], "image name inside the backup")
        except SwitchError as e:
            raise Abort(str(e))
        ui.ok(f"Backup: {path} ({inner[0]}, {inner[2]} bytes, MD5 {inner[1]})")
        return path

    def choose_console(self) -> str:
        ui, a = self.ui, self.a
        ui.step("2. Console port")
        cands = {}
        for p in sorted(glob.glob("/dev/serial/by-id/*")):
            cands.setdefault(os.path.realpath(p), os.path.basename(p))
        for p in sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")):
            cands.setdefault(p, "")
        dev = a.console
        if not dev:
            if not cands:
                raise Abort("no USB serial console found. Plug in the console cable (it shows up as "
                            "/dev/ttyUSB0 or /dev/ttyACM0) or pass --console")
            devs = list(cands)
            if len(devs) == 1:
                dev = devs[0]
            elif ui.interactive:
                dev = devs[ui.choose("Which serial port is the switch console?",
                                     [f"{d}  {cands[d]}" for d in devs], 0)]
            else:
                raise Abort(f"several serial ports ({', '.join(devs)}); pass --console")
        if not os.path.exists(dev):
            raise Abort(f"{dev} doesn't exist")
        ui.ok(f"Console: {dev} {cands.get(os.path.realpath(dev), '')} (9600 8N1)")
        if not os.access(dev, os.R_OK | os.W_OK):
            ui.warn(f"You don't have permission to use {dev}. The lasting fix is "
                    f"'sudo usermod -aG dialout $USER' and logging in again; for now the script will grant "
                    f"access just to you with setfacl (until the cable is unplugged).")
            if not system.which("setfacl"):
                raise Abort("setfacl isn't installed; add yourself to the dialout group instead")
            self.need_acl = True
        return dev

    def choose_iface(self) -> hostnet.Nic:
        ui, a = self.ui, self.a
        ui.step("3. Ethernet interface for the MGMT port")
        nics = hostnet.list_nics()
        if not nics:
            raise Abort("no wired Ethernet interface found (plug in the USB Ethernet adapter)")
        by_name = {n.name: n for n in nics}
        if a.iface:
            if a.iface not in by_name:
                raise Abort(f"{a.iface} isn't a wired Ethernet interface here ({', '.join(by_name)})")
            nic = by_name[a.iface]
        elif ui.interactive:
            ui.info("Wired Ethernet interfaces on this PC:")
            default = next((i for i, n in enumerate(nics) if n.usb and not n.default_route),
                           next((i for i, n in enumerate(nics) if not n.default_route), 0))
            nic = nics[ui.choose("Which one is (or will be) cabled to the switch's MGMT port?",
                                 [n.describe() for n in nics], default)]
        else:
            raise Abort("pass --iface (one of: " + ", ".join(by_name) + ")")
        if nic.default_route:
            ui.warn(f"{nic.name} carries this PC's internet/LAN connection. Using it for the switch "
                    f"reconfigures it and disconnects you from that network until the end.")
            if not (a.allow_internet_iface or ui.yes_no("Use it anyway?", False)):
                raise Abort("pick another interface (a cheap USB Ethernet adapter works well)")
        if nic.addrs and not nic.default_route:
            ui.info(f"{nic.name} currently has {', '.join(nic.addrs)}; the script's profile takes over while it runs.")
        ui.ok(f"Interface: {nic.name} ({'USB' if nic.usb else 'built-in'}, {nic.driver})")
        return nic

    def check_iface_in_use(self, nic: hostnet.Nic, subnet) -> None:
        """Refuse (or ask) when the chosen interface looks plugged into a real network: the
        script would run a DHCP server there and change this PC's address on it."""
        ui, a = self.ui, self.a
        foreign = [x for x in nic.addrs if ipaddress.ip_interface(x).ip not in subnet]
        if not (nic.carrier and foreign):
            return
        dhcp_note = "" if a.no_dhcp else " and run a DHCP server on it (handing out addresses to every device there)"
        dhcp = [x for x in nic.dhcp_addrs if x in foreign]
        if dhcp:
            ui.warn(f"{nic.name} has a link and got {', '.join(dhcp)} from a DHCP server, so it looks plugged into "
                    f"a real network rather than straight into the switch. The script would change this PC's "
                    f"address on it{dhcp_note}.")
            if a.allow_connected_iface:
                ui.info("--allow-connected-iface given; continuing.")
                return
            if not ui.interactive:
                raise Abort(f"{nic.name} looks connected to a network; cable it only to the switch's MGMT port, "
                            f"or pass --allow-connected-iface if you're sure")
            if not ui.yes_no(f"Is {nic.name} cabled ONLY to the switch's MGMT port?", False):
                raise Abort("pick an interface that's cabled straight to the switch")
            return
        ui.warn(f"{nic.name} has a link and the address(es) {', '.join(foreign)} (probably from another "
                f"NetworkManager profile). Make sure its cable goes only to the switch's MGMT port: the script "
                f"will change this PC's address on it{dhcp_note}.")
        if ui.interactive and not a.allow_connected_iface and not ui.yes_no("Continue?", True):
            raise Abort("stopped")

    def check_firewall(self, net: hostnet.HostNetwork) -> list[str]:
        """Detect firewalld/ufw. Never changes anything here; returns plan lines."""
        ui, a = self.ui, self.a
        ui.step("4. Firewall")
        found = firewall.detect(hostnet.PROFILE if net.use_nm else None)
        if not found:
            ui.ok("No active firewalld or ufw firewall.")
            hint = firewall.other_rules_hint()
            if hint:
                ui.info(hint)
            return []
        lines = []
        for fw in found:
            if fw.allows(net.iface):
                ui.ok(f"{fw.name} is active and already allows traffic on {net.iface}; nothing to change.")
                continue
            if a.open_firewall:
                ui.info(f"{fw.name} is active: traffic on {net.iface} will be allowed during the run and the "
                        f"change undone afterwards (--open-firewall).")
                self.firewalls.append(fw)
                lines.append(f"Allow traffic on {net.iface} in {fw.name} during the run (undone afterwards)")
            else:
                ui.warn(f"{fw.name} is active and this script won't change it without --open-firewall. "
                        + fw.blocked_hint(net.iface))
                if not ui.yes_no("Continue without changing the firewall?", True):
                    raise Abort(f"stopped; re-run with --open-firewall or allow {net.iface} in {fw.name} yourself")
                lines.append(f"{fw.name} left unchanged (transfers fail if it blocks {net.iface})")
        return lines

    # -------------------------------------------------------------------- run
    def run(self) -> int:
        ui, a = self.ui, self.a
        restoring = a.restore is not None
        for tool in ("ip", "ping"):
            if not system.which(tool):
                raise Abort(f"'{tool}' is required (iproute2 / iputils)")
        if not system.which("dnsmasq"):
            ui.warn("dnsmasq is not installed (Fedora: sudo dnf install dnsmasq; Debian/Ubuntu: "
                    "sudo apt install dnsmasq-base). It's needed for TFTP.")
            if not a.preflight:
                raise Abort("install dnsmasq and re-run")

        fw: fwmod.Firmware | None = None
        backup: str | None = None
        if restoring:
            backup = self.backup = self.choose_backup()
        else:
            fw = self.fw = self.choose_firmware()
        dev = self.choose_console()
        nic = self.choose_iface()
        subnet, notes = hostnet.pick_subnet(a.subnet, nic.name)
        for n in notes:
            ui.info(n)
        self.check_iface_in_use(nic, subnet)
        self.net = net = hostnet.HostNetwork(ui, nic.name, subnet)
        fw_lines = self.check_firewall(net)
        conflicts = services.port_conflicts()

        opts = Options(webui=not a.no_webui and bool(fw) and fw.kind == "tar", backup=not a.no_backup,
                       tftp_boot=a.tftp_boot, tests=a.tests or ("full" if ui.interactive else "basic"),
                       reset=not a.no_reset, wait_final_boot=not a.no_wait_final_boot)
        ui.step("Plan")
        plan = [f"PC {nic.name} = {net.pc_ip}/{net.prefix}, switch MGMT = {net.sw_ip} "
                f"({'NetworkManager profile ' + hostnet.PROFILE if net.use_nm else 'ip addr'})"] + fw_lines
        dhcp = "" if a.no_dhcp or not net.dhcp_range else f"; DHCP for test devices {net.dhcp_range[0]}-{net.dhcp_range[1]}"
        plan.append(f"TFTP files in {self.tftp_root}{dhcp}")
        if backup is not None:
            plan += [f"Copy {os.path.basename(backup)} back onto the switch, check its MD5, set BOOT to it",
                     "Erase the configuration and VLANs" if opts.reset else "Keep the configuration",
                     "Reboot into the Instant Access firmware"]
        elif fw is not None:
            if self.webui_ps and self.webui_ps.patches:
                ids = ", ".join(p.id + (" (UNTESTED on this version)" if p.id in self.webui_ps.untested else "")
                                for p in self.webui_ps.patches)
                patch_note = f" and apply web UI patch: {ids}"
            else:
                patch_note = " (no web UI patch)"
            plan += [f"Load IOS {fw.version} from the boot loader"
                     + (" (EXPERIMENTAL: TFTP boot)" if opts.tftp_boot else " (copy to flash, ~10 min)"),
                     ("Back up the original firmware to this PC, then delete it from the switch"
                      if opts.backup else "Delete the original firmware without a backup"),
                     (f"Install IOS + web Device Manager into its own directory (~25 min){patch_note}"
                      if opts.webui else "No web Device Manager"),
                     f"Health checks; tests: {opts.tests}",
                     "Reset to factory defaults at the end" if opts.reset else "Leave the configuration as is"]
        for i, p in enumerate(plan, 1):
            ui.info(f"{i}. {p}")
        if conflicts:
            ui.warn(f"Something else listens on UDP port 69 on all interfaces ({', '.join(conflicts)}); "
                    f"dnsmasq's TFTP may fail to start. (e.g. sudo systemctl stop tftp.socket)")
        if a.preflight:
            ui.ok("Preflight finished; nothing was changed.")
            return 0
        if not ui.yes_no("Start?", True):
            raise Abort("not started")

        self.sudo.start()
        if self.need_acl:
            system.run(["setfacl", "-m", f"u:{os.getuid()}:rw", dev], sudo=True)

        ui.step("Setting up this PC")
        self.host_changed = True
        net.setup()
        for f in self.firewalls:
            ui.ok(f.open(net.iface))
            self.opened.append(f)
        files: dict[str, str] = {}
        if backup is not None:
            files[os.path.basename(backup)] = backup
        elif fw is not None:
            files[fw.bin_name] = fw.bin_path
            if fw.tar_path:
                files[os.path.basename(fw.tar_path)] = fw.tar_path
            if self.webui_ps:
                files.update(self.webui_ps.tftp_files())
        else:
            raise Abort("internal error: neither firmware nor a backup was chosen")
        services.stage_tftp_root(ui, self.tftp_root, files)
        self.dns = services.Dnsmasq(ui, net, self.tftp_root, os.path.join(self.workdir, "dnsmasq.log"),
                                    dhcp=not a.no_dhcp)
        self.dns.start()

        self.con = Console(dev, os.path.join(self.workdir, "console.log"), ui.console_write)
        self.con.on_send = lambda t: ui.log(f"[sent to switch] {t}")
        try:
            self.con.open()
        except PortBusy as e:
            raise Abort(str(e))
        ui.ok(f"Console open; switch output is shown dimmed and saved to {self.workdir}/console.log")

        ui.instruct("Cabling (the switch can be off or on for now)", [
            "Console cable: PC -> switch port labelled CONSOLE (the RJ-45 next to MGMT; NOT MGMT itself).",
            f"Ethernet cable: {nic.name} -> switch port labelled MGMT.",
            "Nothing else needs to be plugged into the switch."])
        ui.pause("Press Enter when the cables are connected")

        self.conv = Converter(opts, ui, self.con, net, self.dns, fw, self.workdir, self.webui_ps)
        if backup is not None:
            self.conv.restore(backup)
        else:
            self.conv.run()
        return 0

    def finish(self, ok: bool) -> None:
        ui, a = self.ui, self.a
        if self.con is not None:
            try:
                self.con.close()
            except Exception as e:
                ui.warn(f"Problem closing the console: {e}")
        if self.dns is not None:
            try:
                self.dns.stop()
            except Exception as e:
                ui.warn(f"Problem stopping dnsmasq: {e}")
        for f in self.opened:              # firewall changes are always undone
            try:
                problems = f.close()
            except Exception as e:
                problems = [str(e)]
            if problems:
                for p in problems:
                    ui.warn(f"Firewall ({f.name}) NOT fully restored: {p}")
            else:
                ui.ok(f"Undid the {f.name} change" + (f" for {self.net.iface}." if self.net else "."))
        if self.net and self.host_changed:
            keep = a.keep_network
            if ui.interactive:
                try:
                    keep = not ui.yes_no("Remove the temporary network profile from this PC? "
                                         "(Answer no if you're converting another switch next.)", not a.keep_network)
                except Abort:
                    keep = True
            try:
                self.net.teardown(remove=not keep)
            except Exception as e:      # cleanup must not hide the real result
                ui.warn(f"Cleanup problem: {e}")
        if self.host_changed and services.remove_tftp_root(self.tftp_root, self.workdir):
            ui.ok(f"Removed the TFTP copies in {self.tftp_root}.")
        self.sudo.stop()
        if self.conv:
            self.write_report(ok)

    def write_report(self, ok: bool) -> None:
        c, fw = self.conv, self.fw
        if c is None:
            return
        path = os.path.join(self.workdir, "report-restore.md" if self.backup else "report.md")
        header = [f"- Date: {time.strftime('%Y-%m-%d %H:%M')}",
                  f"- Result: {'completed' if ok else 'NOT completed (see script.log / console.log)'}"]
        if fw:
            header.append(f"- Firmware: {os.path.basename(fw.source)} -> IOS {fw.version}, {fw.bin_name} MD5 {fw.bin_md5}")
        if self.backup:
            header.append(f"- Restored from: {self.backup}")
        header.append(f"- Script: c6800-convert {__version__}")
        c.report.write(path, header)
        self.ui.info(f"Report: {path}")


def do_cleanup(ui: UI, a: argparse.Namespace) -> int:
    sudo = system.SudoKeeper()
    sudo.start()
    if hostnet.remove_profile_only():
        ui.ok(f"Removed NetworkManager profile '{hostnet.PROFILE}'.")
    else:
        ui.info(f"No NetworkManager profile '{hostnet.PROFILE}' found.")
    if os.path.isdir(LEGACY_TFTP_ROOT):
        system.run(["rm", "-rf", "--", LEGACY_TFTP_ROOT], sudo=True, check=False)
        ui.ok(f"Removed {LEGACY_TFTP_ROOT} (from an older version of this script).")
    ui.info("Session folders (c6800-session-*/) hold your logs, reports and firmware backups; delete them yourself "
            "when you no longer need them.")
    sudo.stop()
    return 0


def main(argv=None) -> int:
    a = parse_args(argv)
    if not sys.platform.startswith("linux"):
        print("This script needs Linux (it uses termios, iproute2 and dnsmasq).", file=sys.stderr)
        return 2
    workdir = os.path.abspath(a.workdir or f"c6800-session-{time.strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(workdir, exist_ok=True)
    ui = UI(interactive=not a.non_interactive, logfile=os.path.join(workdir, "script.log"),
            mirror_console=not a.quiet_console)
    system.set_logger(ui.log)
    if a.cleanup:
        try:
            return do_cleanup(ui, a)
        finally:
            ui.close()
    print((INTRO_RESTORE if a.restore else INTRO).format(ver=__version__))
    ui.info(f"Session folder (logs, report, backup): {workdir}")
    s = Session(ui, a, workdir)
    ok = False
    try:
        rc = s.run()
        ok = rc == 0 and not a.preflight
        if ok:
            ui.step("Finished")
            ui.ok(("Restore" if a.restore else "Conversion") + " complete. You can unplug the console and Ethernet cables.")
        return rc
    except KeyboardInterrupt:
        crit = s.conv.critical if s.conv else None
        if crit:
            ui.danger(f"Interrupted while the switch is {crit}. DO NOT POWER IT OFF. Wait until the console "
                      f"shows it has finished, then re-run this script to carry on.")
        else:
            ui.warn("Interrupted. Re-run the same command to carry on; the script detects where the switch is.")
        return 130
    except Abort as e:
        ui.error(f"Stopped: {e}")
        return 1
    except (ConversionError, SwitchError, ConsoleError, fwmod.FirmwareError, RuntimeError) as e:
        ui.error(str(e))
        ui.info("Fix the problem and re-run the same command; it carries on from where the switch is.")
        return 1
    finally:
        try:
            s.finish(ok)
        finally:
            ui.close()
