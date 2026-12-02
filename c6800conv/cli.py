"""Command line: gather choices, set up the PC, run the conversion, clean up."""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time

from . import __version__
from . import firmware as fwmod
from . import hostnet, services, system
from .console import Console, ConsoleError, PortBusy
from .procedure import ConversionError, Converter, Options
from .switch import SwitchError
from .ui import UI, Abort

DEFAULT_TFTP_ROOT = "/var/lib/tftpboot/c6800-convert"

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

  Remove the network profile and TFTP files kept with --keep-network:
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
    g.add_argument("--subnet", help="private /24 for the PC<->switch link (default: first free of "
                                    + ", ".join(hostnet.DEFAULT_SUBNETS) + ")")
    g.add_argument("--tftp-root", default=DEFAULT_TFTP_ROOT, help=f"where files are served from (default {DEFAULT_TFTP_ROOT})")
    g.add_argument("--no-dhcp", action="store_true", help="don't run a DHCP server for test devices")
    g = ap.add_argument_group("what to do")
    g.add_argument("--no-webui", action="store_true", help="don't install the web Device Manager (installed by default from the .tar)")
    g.add_argument("--no-backup", action="store_true", help="don't back up the original Instant Access firmware to this PC")
    g.add_argument("--tests", choices=["full", "basic", "none"],
                   help="full: health + web + front-port/PoE/VLAN tests (default when interactive); "
                        "basic: health + web (default with -y); none: health checks only")
    g.add_argument("--no-reset", action="store_true", help="don't reset the switch to factory defaults at the end")
    g.add_argument("--no-wait-final-boot", action="store_true", help="don't wait for the final clean boot")
    g.add_argument("--tftp-boot", action="store_true",
                   help="EXPERIMENTAL: boot the image over TFTP from the boot loader instead of copying it to "
                        "flash first (saves ~10 min; may need one extra MODE-button power cycle)")
    g = ap.add_argument_group("running")
    g.add_argument("-y", "--non-interactive", action="store_true",
                   help="no questions: use options/defaults; physical steps are announced and waited for")
    g.add_argument("--keep-network", action="store_true",
                   help="keep the network profile and TFTP files afterwards (for converting another unit)")
    g.add_argument("--workdir", help="folder for logs, report and backup (default ./c6800-session-<time>)")
    g.add_argument("--quiet-console", action="store_true", help="don't mirror the switch console on screen")
    g.add_argument("--preflight", action="store_true", help="check firmware, tools, console and interface; change nothing")
    g.add_argument("--cleanup", action="store_true", help="remove the network profile and TFTP files, then exit")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap.parse_args(argv)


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


class Session:
    def __init__(self, ui: UI, a: argparse.Namespace, workdir: str):
        self.ui, self.a, self.workdir = ui, a, workdir
        self.sudo = system.SudoKeeper()
        self.net: hostnet.HostNetwork | None = None
        self.dns: services.Dnsmasq | None = None
        self.con: Console | None = None
        self.conv: Converter | None = None
        self.fw: fwmod.Firmware | None = None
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
        return fw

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

    # -------------------------------------------------------------------- run
    def run(self) -> int:
        ui, a = self.ui, self.a
        for tool in ("ip", "ping"):
            if not system.which(tool):
                raise Abort(f"'{tool}' is required (iproute2 / iputils)")
        if not system.which("dnsmasq"):
            ui.warn("dnsmasq is not installed (Fedora: sudo dnf install dnsmasq; Debian/Ubuntu: "
                    "sudo apt install dnsmasq-base). It's needed for TFTP.")
            if not a.preflight:
                raise Abort("install dnsmasq and re-run")

        self.fw = fw = self.choose_firmware()
        dev = self.choose_console()
        nic = self.choose_iface()
        subnet, notes = hostnet.pick_subnet(a.subnet, nic.name)
        for n in notes:
            ui.info(n)
        self.net = net = hostnet.HostNetwork(ui, nic.name, subnet)
        conflicts = services.port_conflicts()

        opts = Options(webui=not a.no_webui and fw.kind == "tar", backup=not a.no_backup,
                       tftp_boot=a.tftp_boot, tests=a.tests or ("full" if ui.interactive else "basic"),
                       reset=not a.no_reset, wait_final_boot=not a.no_wait_final_boot)
        ui.step("Plan")
        plan = [f"PC {nic.name} = {net.pc_ip}/{net.prefix}, switch MGMT = {net.sw_ip} "
                f"({'NetworkManager profile ' + hostnet.PROFILE if net.use_nm else 'ip addr'})",
                f"TFTP files in {a.tftp_root}" + ("" if a.no_dhcp else f"; DHCP for test devices "
                                                  f"{net.dhcp_range[0]}-{net.dhcp_range[1]}" if net.dhcp_range else ""),
                f"Load IOS {fw.version} from the boot loader"
                + (" (EXPERIMENTAL: TFTP boot)" if opts.tftp_boot else " (copy to flash, ~10 min)"),
                ("Back up the original firmware to this PC, then delete it from the switch"
                 if opts.backup else "Delete the original firmware without a backup"),
                ("Install IOS + web Device Manager into its own directory (~25 min) and patch the web UI"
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
        files = {fw.bin_name: fw.bin_path}
        if fw.tar_path:
            files[fw.tar_name] = fw.tar_path
        for rel, local in fw.patches.items():
            files[f"webui-patch/{rel}"] = local
        services.stage_tftp_root(ui, a.tftp_root, files)
        self.dns = services.Dnsmasq(ui, net, a.tftp_root, os.path.join(self.workdir, "dnsmasq.log"),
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
            f"Console cable: PC -> switch port labelled CONSOLE (the RJ-45 next to MGMT; NOT MGMT itself).",
            f"Ethernet cable: {nic.name} -> switch port labelled MGMT.",
            "Nothing else needs to be plugged into the switch."])
        ui.pause("Press Enter when the cables are connected")

        self.conv = Converter(opts, ui, self.con, net, self.dns, fw, self.workdir)
        self.conv.run()
        return 0

    def finish(self, ok: bool) -> None:
        ui, a = self.ui, self.a
        if self.con:
            self.con.close()
        if self.dns:
            self.dns.stop()
        if self.net and self.host_changed:
            keep = a.keep_network
            if ui.interactive:
                try:
                    keep = not ui.yes_no("Remove the temporary network profile and TFTP files from this PC? "
                                         "(Answer no if you're converting another switch next.)", not a.keep_network)
                except Abort:
                    keep = True
            try:
                self.net.teardown(remove=not keep)
                if not keep:
                    services.remove_tftp_root(a.tftp_root)
                    ui.ok(f"Removed {a.tftp_root}.")
                else:
                    ui.info(f"Kept {a.tftp_root} and the network setup (remove later with --cleanup).")
            except Exception as e:      # cleanup must not hide the real result
                ui.warn(f"Cleanup problem: {e}")
        self.sudo.stop()
        if self.conv:
            self.write_report(ok)

    def write_report(self, ok: bool) -> None:
        c, fw = self.conv, self.fw
        path = os.path.join(self.workdir, "report.md")
        header = [f"- Date: {time.strftime('%Y-%m-%d %H:%M')}",
                  f"- Result: {'completed' if ok else 'NOT completed (see script.log / console.log)'}",
                  f"- Firmware: {os.path.basename(fw.source)} -> IOS {fw.version}, {fw.bin_name} MD5 {fw.bin_md5}",
                  f"- Script: c6800-convert {__version__}"]
        c.report.write(path, header)
        self.ui.info(f"Report: {path}")


def do_cleanup(ui: UI, a: argparse.Namespace) -> int:
    sudo = system.SudoKeeper()
    sudo.start()
    if hostnet.remove_profile_only():
        ui.ok(f"Removed NetworkManager profile '{hostnet.PROFILE}'.")
    else:
        ui.info(f"No NetworkManager profile '{hostnet.PROFILE}' found.")
    if os.path.isdir(a.tftp_root):
        services.remove_tftp_root(a.tftp_root)
        ui.ok(f"Removed {a.tftp_root}.")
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
        return do_cleanup(ui, a)
    print(INTRO.format(ver=__version__))
    ui.info(f"Session folder (logs, report, backup): {workdir}")
    s = Session(ui, a, workdir)
    ok = False
    try:
        rc = s.run()
        ok = rc == 0 and not a.preflight
        if ok:
            ui.step("Finished")
            ui.ok("Conversion complete. You can unplug the console and Ethernet cables.")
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
        s.finish(ok)
