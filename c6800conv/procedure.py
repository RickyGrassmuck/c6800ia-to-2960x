"""The conversion sequence.

The script works out where the switch is (off, boot loader, old Instant Access image,
already-converted IOS) and continues from there, so re-running after an interruption
picks up where it left off. Steps that are already done are detected and skipped.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import firmware as fwmod
from . import webui
from .console import IOS_PROMPT, LOADER_PROMPT, Console, ConsoleTimeout, Stream, run
from .hostnet import HostNetwork
from .hostnet import ping as host_ping
from .services import Dnsmasq, Receiver
from .switch import Switch, SwitchError, Version, cli_name, port_short, wake
from .ui import UI, Abort, fmt_duration


class ConversionError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn redirects into HTTPError so the caller decides whether to follow them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class Options:
    webui: bool = True
    backup: bool = True
    tftp_boot: bool = False
    tests: str = "full"          # full | basic | none
    reset: bool = True
    wait_final_boot: bool = True


@dataclass
class Report:
    sections: list[tuple[str, list[str]]] = field(default_factory=list)
    raw: list[tuple[str, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def add(self, title: str, lines: list[str]) -> None:
        self.sections.append((title, lines))

    def write(self, path: str, header: list[str]) -> None:
        with open(path, "w") as f:
            f.write("# C6800IA -> Catalyst 2960-X conversion report\n\n")
            f.write("\n".join(header) + "\n\n")
            if self.problems:
                f.write("## Problems / warnings\n\n" + "\n".join(f"- {p}" for p in self.problems) + "\n\n")
            for title, lines in self.sections:
                f.write(f"## {title}\n\n" + "\n".join(f"- {l}" for l in lines) + "\n\n")
            if self.raw:
                f.write("## Command output\n\n")
                for cmd, out in self.raw:
                    f.write(f"<details><summary><code>{cmd}</code></summary>\n\n```text\n{out.strip()}\n```\n\n</details>\n\n")


def heartbeat(ui, label, notes=None, every: float = 60):
    """Status line every `every` seconds during long waits. `notes(elapsed, idle)` may add a hint."""
    state = {"last": 0.0}

    def beat(elapsed: float, idle: float) -> None:
        if elapsed - state["last"] < every:
            return
        state["last"] = elapsed
        msg = f"{label() if callable(label) else label}: {fmt_duration(elapsed)} elapsed"
        if idle > 30:
            msg += f", console quiet for {fmt_duration(idle)}"
        hint = notes(elapsed, idle) if notes else None
        ui.heartbeat(msg + (f" - {hint}" if hint else ""))
    return beat


class Converter:
    def __init__(self, opts: Options, ui: UI, con: Console, net: HostNetwork, dns: Dnsmasq,
                 fw: fwmod.Firmware | None, workdir: str,
                 webui_ps: webui.PatchSet | None = None):
        self.o, self.ui, self.con, self.net, self.dns, self.fw = opts, ui, con, net, dns, fw
        self.workdir = workdir
        self.webui_ps = webui_ps
        self.sw = Switch(con, ui)
        self.report = Report()
        self.critical: str | None = None     # set while powering off would be harmful
        self.enable_secret: str | None = None
        self.version: Version | None = None
        self.loader_version = ""
        self.fa0_configured = False
        self.webui_installed = False
        self.backups: list[str] = []
        self.tests_done: list[str] = []

    @property
    def firmware(self) -> fwmod.Firmware:
        """The firmware for conversion steps. Restore runs without one, so a conversion step
        reached during a restore is a bug: stop with a clear error instead of crashing."""
        if self.fw is None:
            raise ConversionError("internal error: a conversion step needs the firmware, but none was loaded")
        return self.fw

    # ================================================================== main
    def run(self) -> None:
        _ = self.firmware                 # fail early (before touching the switch) if missing
        state = self.detect()
        for _ in range(8):
            if state == "ios-2960x":
                break
            if state == "loader":
                state = self.loader_phase()
            elif state == "booting":
                state = self.watch_boot(Stream(self.con, start=max(0, self.con.mark() - 4000)))
            elif state == "ios-ret":
                self.reach_prompt()
                state = self.classify_ios()
            elif state in ("off", "ios-ia", "ios-other"):
                state = self.power_on_to_loader(state)
            else:
                raise ConversionError(f"unexpected state {state}")
        else:
            raise ConversionError("couldn't get the switch running the new IOS after several attempts")

        self.ui.ok("The switch is running Catalyst 2960-X IOS.")
        self.session_setup()
        self.check_image()
        self.old_firmware()
        if self.install_image_dir():
            self.reload("boot the image installed in its own directory")
            self.check_image()
        self.patch_webui()
        self.delete_loose_bin()
        self.health()
        self.tests()
        self.reset()

    # ============================================================ detection
    def detect(self) -> str:
        self.ui.step("Checking what the switch is doing")
        silent = 0
        for _ in range(6):
            what, s = wake(self.con, wait=3.0 if not silent else 8.0)
            if what == "loader":
                self.ui.ok("The switch is at the boot loader prompt (switch:).")
                return "loader"
            if what == "dialog":
                self.con.send("no\r")
                time.sleep(3)
                continue
            if what == "press-return":
                continue
            if what == "ios":
                return self.classify_ios()
            if what == "busy":
                self.ui.info("The switch is printing output (booting?). Watching it.")
                return "booting"
            if what == "silent":
                silent += 1               # twice in a row (the second time waiting longer): off
                if silent >= 2:
                    break
                continue
            silent = 0                    # 'unclear': part of a line, then a pause; ask again
        self.ui.info("No response on the console: the switch is probably off.")
        return "off"

    def classify_ios(self) -> str:
        p = self.sw.prompt()
        if "(config" in p:
            self.sw.ios("end", check=False)
        r = self.sw.ios("show version | include Software", check=False, timeout=30)
        # r.text, not r.output: syslog is still on, and output printed right after a message lands
        # on the message's line, which the output parser drops
        if "C2960X Software" in r.text:
            m = re.search(r"C2960X Software \([^)]*\), Version ([^,\s]+)", r.text)
            self.ui.ok(f"IOS running: C2960X {m.group(1) if m else ''}")
            return "ios-2960x"
        if "C6800IA Software" in r.text:
            self.ui.info("The switch is running the original Instant Access (C6800IA) software.")
            return "ios-ia"
        self.ui.warn(f"Unrecognised software:\n{r.text.strip()[-600:]}")
        return "ios-other"

    # ======================================================== Mode button
    def power_on_to_loader(self, why: str) -> str:
        self.ui.step("Power on into the boot loader (Mode button)")
        reason = {"off": "The switch needs to start in its boot loader so the new IOS can be loaded.",
                  "ios-ia": "The original Instant Access software is running; the switch has to be "
                            "restarted into its boot loader (it is safe to pull the power now).",
                  "ios-other": "Restart the switch into its boot loader."}[why]
        self.ui.info(reason)
        for attempt in range(1, 6):
            self.ui.instruct("Do this (the MODE button is on the front, left side):", [
                "Check: console cable in the port labelled CONSOLE (not MGMT); Ethernet cable from "
                f"this PC ({self.net.iface}) to the port labelled MGMT.",
                "Unplug ALL power cords from the switch and wait 10 seconds.",
                "Press and HOLD the MODE button.",
                "While holding it, plug in ONE power cord. Keep holding.",
                "Release MODE when this script says so (after about 10-20 seconds of text)."])
            self.ui.pause("Press Enter, then do the steps above")
            s = Stream(self.con)
            hb = heartbeat(self.ui, "waiting for the switch to power on", every=30)
            try:
                name, _ = s.expect([("init", r"USB Console INIT"),
                                    ("mac", r"Base ethernet MAC Address"),
                                    ("pwrec", r"\(y/n\)\?"),
                                    ("loader", r"(?m)^switch: ?$"),
                                    ("booting", r'Loading "flash:|Cisco IOS Software')],
                                   timeout=900 if not self.ui.interactive else 600, heartbeat=hb)
                if name == "mac":
                    # "USB Console INIT" follows within a second or two; the loader then waits for
                    # MODE to be released. If this loader version doesn't print it, go on silence.
                    try:
                        name, _ = s.expect([("init", r"USB Console INIT"), ("pwrec", r"\(y/n\)\?"),
                                            ("loader", r"(?m)^switch: ?$"), ("booting", r'Loading "flash:')],
                                           timeout=6)
                    except ConsoleTimeout:
                        name = "init"
            except ConsoleTimeout:
                self.ui.warn("Nothing appeared on the console. Check the console cable is in CONSOLE and "
                             "that a power cord is plugged in.")
                continue
            if name == "init":
                self.ui.danger("RELEASE the MODE button now.")
                try:
                    name, _ = s.expect([("loader", r"(?m)^switch: ?$"), ("pwrec", r"\(y/n\)\?"),
                                        ("booting", r'Loading "flash:')], timeout=120)
                except ConsoleTimeout:
                    self.ui.warn("No boot loader prompt. Try again.")
                    continue
            if name == "pwrec":
                # Password recovery disabled: the switch offers to erase its config.
                self.ui.info("Password recovery is disabled on this unit; answering 'y' to reset the "
                             "configuration (it gets erased anyway).")
                self.con.send("y\r")
                try:
                    name, _ = s.expect([("loader", r"(?m)^switch: ?$"), ("booting", r'Loading "flash:')], timeout=300)
                except ConsoleTimeout:
                    continue
            if name == "loader":
                self.ui.ok("Boot loader prompt reached (switch:).")
                return "loader"
            self.ui.warn(f"The switch is booting normally - MODE wasn't held long enough (attempt {attempt}). "
                         f"Unplug the power and try again, holding MODE until told to release it.")
        raise ConversionError("couldn't reach the boot loader prompt")

    # ======================================================== boot loader
    def loader_phase(self) -> str:
        self.ui.step("Boot loader: load the new IOS image")
        fw = self.firmware
        r = self.sw.loader("flash_init", timeout=300,
                           heartbeat=heartbeat(self.ui, "initialising flash (fsck)", every=20))
        if "done Initializing Flash" not in r.text and "already" not in r.text.lower():
            self.ui.warn("flash_init output looked unusual; continuing.")
        v = self.sw.loader("version", timeout=20)
        m = re.search(r"Version ([^,\s]+)", v.output)
        if m:
            self.loader_version = m.group(1)
            self.ui.info(f"Boot loader version {self.loader_version}")
        entries, free = self.sw.loader_dir()
        self.ui.info("Flash contains: " + ", ".join(sorted(entries)) + (f"; {free // 1024} KB free" if free >= 0 else ""))

        have = entries.get(fw.bin_name)
        if self.o.tftp_boot and fw.tar_path and not (have and have.size == fw.bin_size):
            state = self.try_tftp_boot()
            if state:
                return state
        if have and have.size == fw.bin_size:
            self.ui.ok(f"flash:{fw.bin_name} is already there with the right size; not copying again.")
        else:
            if have:
                self.ui.info(f"Removing incomplete flash:{fw.bin_name} ({have.size} bytes) from an earlier attempt.")
                self.sw.loader(f"delete flash:{fw.bin_name}", answers=[(r"\(y/n\)\?|\[confirm\]|\[y/n\]", "y")])
                entries, free = self.sw.loader_dir()
            if 0 <= free < fw.bin_size + 1024 * 1024:
                raise ConversionError(
                    f"not enough free flash ({free} bytes) for the {fw.bin_size}-byte image. The boot loader "
                    f"can't delete directories; remove files with 'delete flash:<file>' at the switch: prompt "
                    f"(never the c6800ia-... directory you might need to go back), then re-run.")
            self.loader_network()
            for attempt in range(1, 4):
                self.ui.info(f"Copying {fw.bin_name} ({fw.bin_size // 1048576} MB) over TFTP into flash. "
                             f"This takes about 10 minutes (flash writes are slow); dots show progress.")
                self.critical = "copying the image into flash"
                r = self.sw.loader(f"copy tftp://{self.net.pc_ip}/{fw.bin_name} flash:{fw.bin_name}",
                                   timeout=60 * 60,
                                   heartbeat=heartbeat(self.ui, "TFTP copy to flash", every=60))
                self.critical = None
                entries, _ = self.sw.loader_dir()
                got = entries.get(fw.bin_name)
                if "successfully copied" in r.text and got and got.size == fw.bin_size:
                    self.ui.ok(f"Image copied to flash ({got.size} bytes, size matches).")
                    break
                self.ui.warn(f"Copy failed (attempt {attempt}): {r.output.strip()[-300:]}")
                if got:
                    self.sw.loader(f"delete flash:{fw.bin_name}", answers=[(r"\(y/n\)\?|\[confirm\]|\[y/n\]", "y")])
                if attempt < 3 and not self.ui.yes_no("Try the copy again?", True):
                    raise Abort("stopped after a failed copy")
                self.loader_network()
            else:
                raise ConversionError("the TFTP copy kept failing (see the console log and dnsmasq log)")

        self.sw.loader(f"set BOOT flash:{fw.bin_name}")
        self.ui.ok(f"BOOT set to flash:{fw.bin_name} (so the automatic restart after the boot-loader "
                   f"upgrade comes straight back into the new IOS).")
        return self.boot_new_image("boot")

    def loader_network(self) -> None:
        net = self.net
        while not net.ensure_ip(60):
            self.ui.warn(f"This PC has no link/address on {net.iface}. Is the Ethernet cable plugged into "
                         f"the switch's MGMT port? (Link LEDs on the adapter?)")
            self.ui.pause("Fix the cable, then press Enter to retry")
        self.sw.loader(f"set IP_ADDR {net.sw_ip}/{net.netmask}")
        self.sw.loader(f"set DEFAULT_ROUTER {net.pc_ip}")
        for _ in range(4):
            r = self.sw.loader(f"ping {net.pc_ip}", timeout=40)
            if "is alive" in r.text:
                self.ui.ok(f"The switch can reach this PC ({net.pc_ip}) through MGMT.")
                return
            time.sleep(3)
        raise ConversionError(
            f"the switch can't ping {net.pc_ip}. Check the Ethernet cable runs from {net.iface} to the "
            f"port labelled MGMT, and that no firewall blocks {net.iface}.")

    def try_tftp_boot(self) -> str | None:
        """EXPERIMENTAL: boot the image straight from TFTP, skipping the first slow flash
        write; the image is then installed once by `archive download-sw`."""
        self.ui.info("Experimental --tftp-boot: trying to boot the image straight over TFTP.")
        self.loader_network()
        s = Stream(self.con)
        self.con.send(f"boot tftp://{self.net.pc_ip}/{self.firmware.bin_name}\r")
        try:
            name, _ = s.expect([("ok", r"uncompressed and installed|Cisco IOS Software"),
                                ("fail", r"(?m)^switch: ?$")], timeout=20 * 60,
                               heartbeat=heartbeat(self.ui, "TFTP boot", every=60))
        except ConsoleTimeout:
            name = "fail"
        if name == "fail":
            self.ui.warn("This boot loader can't boot over TFTP; falling back to copying into flash.")
            return None
        self.ui.ok("Booting over TFTP worked.")
        return self.boot_new_image(None, s)

    def boot_new_image(self, command: str | None, stream: Stream | None = None) -> str:
        self.ui.danger("Starting the new IOS. The first start upgrades the boot loader and reprograms the "
                       "PoE microcode. DO NOT POWER OFF until the script says it's finished (~10-15 min).")
        s = stream or Stream(self.con)
        if command:
            self.con.send(command + "\r")
        return self.watch_boot(s)

    # ============================================================= booting
    def watch_boot(self, s: Stream, timeout: float = 45 * 60, expect_ia: bool = False) -> str:
        """Follow a boot until IOS says 'Press RETURN'. Returns 'ios-ret', 'ios-ia' (the old
        image started), or 'loader' (boot stopped at the switch: prompt)."""
        phase = {"label": "booting"}
        pats = [("upgrade", r"Upgrading Boot Loader"),
                ("restart", r"will now restart"),
                ("micro", r"Front-end Microcode IMG MGR: Programming device"),
                ("micro_done", r"Microcode programming complete\."),
                # patterns match while text is still arriving at 9600 baud: end each on a delimiter
                ("banner", r"Cisco IOS Software, (\S+) Software \(([^)]+)\), Version ([^,\s]+),"),
                ("post_fail", r"POST: [^\n]*Status Failed"),
                ("ret", r"Press RETURN to get started"),
                ("ret", r"(?m)configuration dialog\? \[yes/no\]: ?$"),  # joined after 'Press RETURN'
                ("loader", r"(?m)^switch: ?$"),
                ("pwrec", r"default configuration \(y/n\)\?"),
                ("boot_err", r"Error loading \"[^\"]+\"|boot: cannot [^\n]*\n")]

        def notes(elapsed, idle):
            if phase["label"].startswith("upgrading") or phase["label"].startswith("programming"):
                return "DO NOT POWER OFF"
            return None
        hb = heartbeat(self.ui, lambda: phase["label"], notes, every=60)
        deadline = time.time() + timeout
        while True:
            try:
                name, m = s.expect(pats, timeout=max(5, deadline - time.time()), heartbeat=hb)
            except ConsoleTimeout:
                raise ConversionError("the switch didn't finish booting in time (see the console output)")
            if name == "upgrade":
                self.critical = "upgrading the boot loader"
                phase["label"] = "upgrading the boot loader"
                self.ui.danger("Upgrading the BOOT LOADER. DO NOT POWER OFF. The switch restarts by itself.")
                self.report.add("Boot loader", ["Upgraded automatically on the first boot of the new IOS"])
            elif name == "restart":
                phase["label"] = "restarting after the boot loader upgrade"
                self.ui.info("Boot loader upgrade finished; the switch is restarting by itself. Keep waiting.")
            elif name == "micro":
                self.critical = "programming the PoE/PHY microcode"
                phase["label"] = "programming front-end microcode"
                self.ui.danger("Programming PoE/PHY microcode. DO NOT POWER OFF (a few minutes).")
            elif name == "micro_done":
                self.critical = None
                phase["label"] = "IOS starting"
                self.ui.ok("Microcode programming complete.")
            elif name == "banner":
                soft, ver = m.group(1), m.group(3)
                if soft.upper().startswith("C6800IA"):
                    self.critical = None
                    if expect_ia:
                        self.ui.ok(f"The Instant Access image ({ver}) is starting.")
                        return "ios-ia"
                    self.ui.warn(f"The OLD Instant Access image ({ver}) is starting, so the boot loader didn't "
                                 f"keep the BOOT setting. Nothing is wrong; it's safe to unplug the power now.")
                    return "ios-ia"
                if self.critical != "programming the PoE/PHY microcode":
                    phase["label"] = f"IOS {ver} starting (POST, stack election, ports)"
                self.ui.info(f"IOS {soft} {ver} is starting.")
            elif name == "post_fail":
                self.report.problems.append(f"Power-on self test failure during boot: {m.group(0)}")
                self.ui.warn(f"POST failure reported: {m.group(0)}")
            elif name == "ret":
                self.critical = None
                self.ui.ok("IOS has finished starting.")
                return "ios-ret"
            elif name == "loader":
                self.critical = None
                self.ui.warn("The boot stopped at the boot loader prompt.")
                return "loader"
            elif name == "pwrec":
                self.con.send("y\r")
            elif name == "boot_err":
                self.ui.warn(f"Boot error: {m.group(0)}")

    def reach_prompt(self) -> None:
        """After 'Press RETURN': get to a CLI prompt, declining the setup dialog. PnP discovery
        can hold the dialog back for ~2 minutes; that's normal.

        Questions are answered only once the console has been quiet for a moment and the question
        is the last thing printed, and only once per question: IOS keeps Enter presses typed during
        the PnP wait and feeds them to the dialog ("% Please answer 'yes' or 'no'." + the question
        again), and answering both copies would type a stray "no" at the Switch> prompt."""
        s = Stream(self.con)
        self.con.send("\r")
        hb = heartbeat(self.ui, "waiting for the CLI (PnP discovery delays the setup dialog ~2 min)", every=30)
        t0 = time.time()
        deadline, last_beat = t0 + 600, t0
        acted = s.received            # output received when we last typed something
        last_key = t0
        while time.time() < deadline:
            self.con.check_alive()
            text = s.update()
            last = s.last_line()
            # a question printed right after a syslog message is on the message's line
            raw_last = text.rstrip("\n").rsplit("\n", 1)[-1].strip()
            idle = self.con.idle_for()
            if idle >= 0.6:
                if IOS_PROMPT.match(last):
                    return
                if s.received != acted:
                    answer = None
                    if raw_last.endswith("[yes/no]:") and "configuration dialog" in raw_last:
                        self.ui.info("Declining the initial configuration dialog.")
                        answer = "no\r"
                    elif "terminate autoinstall?" in raw_last and raw_last.endswith("]:"):
                        answer = "yes\r"
                    elif "RETURN to get started" in raw_last:
                        answer = "\r"
                    if answer is not None:
                        self.con.send(answer)
                        acted, last_key = s.received, time.time()
                        continue
            if idle > 30 and time.time() - last_key > 30:
                self.con.send("\r")          # nothing happening: press Enter again
                acted, last_key = s.received, time.time()
            now = time.time()
            if now - last_beat >= 2:
                last_beat = now
                hb(now - t0, idle)
            time.sleep(0.2)
        raise ConversionError("no CLI prompt after booting")

    # =========================================================== IOS setup
    def ensure_enabled(self) -> None:
        p = self.sw.prompt()
        if "(config" in p:
            self.sw.ios("end", check=False)
            p = self.sw.prompt()
        if p.endswith("#"):
            return
        r = run(self.con, "enable", prompt=IOS_PROMPT, return_on=[r"Password: ?$"], timeout=20)
        if r.prompt.endswith("#"):
            return
        for _ in range(3):
            pw = self.enable_secret or self.ui.ask_secret("The switch asks for its enable password")
            if pw not in self.con.secrets:
                self.con.secrets.append(pw)
            r = run(self.con, pw, prompt=IOS_PROMPT, return_on=[r"Password: ?$"], timeout=20, expect_echo=False)
            if r.prompt.endswith("#"):
                self.enable_secret = pw
                return
            self.enable_secret = None
            if "Password" not in r.text:
                r = run(self.con, "enable", prompt=IOS_PROMPT, return_on=[r"Password: ?$"], timeout=20)
        raise ConversionError("couldn't get into privileged (enable) mode")

    def session_setup(self) -> None:
        """Run after every boot: privileged mode, no paging, quiet console, MGMT address."""
        self.ensure_enabled()
        # syslog first: until it's off, messages can land in the middle of any command's output
        self.sw.config(["no logging console", "line con 0", "exec-timeout 0 0", "exit",
                        "no ip domain-lookup"], check=False)
        self.sw.ios("terminal length 0")
        self.sw.ios("terminal width 512", check=False)
        self.sw.ios("pnpa service discovery stop", check=False, timeout=90)
        self.mgmt_up()

    def mgmt_up(self) -> None:
        net = self.net
        self.sw.config(["interface FastEthernet0", f"ip address {net.sw_ip} {net.netmask}", "no shutdown"])
        self.fa0_configured = True
        net.ensure_ip(60)
        for _ in range(10):
            if self.sw.ping(net.pc_ip) > 0:
                self.ui.ok(f"IOS can reach this PC over MGMT (FastEthernet0 = {net.sw_ip}).")
                return
            time.sleep(3)
        raise ConversionError(f"IOS can't reach {net.pc_ip} through the MGMT port (FastEthernet0). "
                              f"Is the Ethernet cable still in MGMT?")

    # ======================================================= image checks
    def check_image(self) -> None:
        self.ui.step("Checking the running image")
        v = self.version = self.sw.show_version()
        self.ui.info(f"Software {v.software} {v.version}; image {v.image}; boot loader {v.loader}")
        if v.version != self.firmware.version:
            self.ui.warn(f"Running {v.version}, but the firmware file is {self.firmware.version}.")
            if not self.firmware.tar_path:
                self.report.problems.append(f"Running {v.version}, firmware file is {self.firmware.version}")
        # "flash:c2960x-...bin" (copied by the boot loader) or "flash:/<dir>/c2960x-...bin"
        file_name = v.image.split(":", 1)[-1].rsplit("/", 1)[-1]
        if v.image.startswith("flash") and file_name == self.firmware.bin_name:
            md5 = self.sw.verify_md5(v.image, heartbeat=heartbeat(self.ui, "verifying MD5 on the switch", every=30))
            if md5 == self.firmware.bin_md5:
                self.ui.ok(f"MD5 of {v.image} on the switch matches ({md5}).")
            else:
                self.report.problems.append(f"MD5 of {v.image} is {md5}, expected {self.firmware.bin_md5}")
                self.ui.error(f"MD5 of {v.image} on the switch is {md5}, expected {self.firmware.bin_md5}! "
                              f"The flash copy is corrupt; re-run the conversion.")
                raise ConversionError("image on flash is corrupt")

    def old_firmware(self) -> None:
        entries, _ = self.sw.dir_flash()
        ia_dirs = sorted(cli_name(n, "flash folder") for n, e in entries.items()
                         if e.is_dir and n.lower().startswith("c6800ia-"))
        if not ia_dirs and "fex-vlan.dat" not in entries:
            return
        self.ui.step("Old Instant Access firmware")
        for d in ia_dirs:
            backed_up = False
            if self.o.backup:
                backed_up = self.backup_dir(d)
            delete = backed_up or not self.o.backup
            if not delete:
                delete = self.ui.yes_no(f"The backup of flash:{d} failed. Delete it anyway? (It's only "
                                        f"needed to go back to Instant Access mode.)", False)
            elif self.ui.interactive:
                delete = self.ui.yes_no(f"Delete the old firmware flash:{d} from the switch"
                                        f"{' (backup saved)' if backed_up else ''}?", True)
            if delete:
                self.sw.ios(f"delete /force /recursive flash:{d}", timeout=600)
                self.ui.ok(f"Deleted flash:{d}.")
        if "fex-vlan.dat" in entries:
            self.sw.ios("delete /force flash:fex-vlan.dat", check=False)

    def backup_dir(self, d: str) -> bool:
        dest = os.path.join(self.workdir, "backup")
        name = f"{d}.tar"
        path = os.path.join(dest, name)
        self.ui.info(f"Backing up flash:{d} to {path} (lets you go back to Instant Access mode later).")
        if os.path.isfile(path):
            os.replace(path, path + ".old")
        self.dns.stop()                       # both use UDP port 69
        rec = Receiver(self.ui, self.net, dest, os.path.join(self.workdir, "tftp-receive.log"))
        saved = None
        try:
            rec.start(name, peer=self.net.sw_ip)
            t0 = time.time()
            r = self.sw.ios(f"archive tar /create tftp://{self.net.pc_ip}/{name} flash:{d}/", timeout=1800,
                            check=False, heartbeat=heartbeat(self.ui, "uploading the old firmware", every=60))
            if r.errors:
                self.ui.warn(f"archive tar reported: {'; '.join(r.errors)}")
            saved = rec.wait_done(name, t0, timeout=60)
        finally:
            rec.stop()
            self.dns.start()
        if not saved:
            self.ui.warn(f"The backup upload didn't complete (see {rec.logpath}).")
            return False
        inner = fwmod.inner_bin_md5(path)
        if not inner:
            self.ui.warn("The backup has no .bin inside; not trusting it.")
            return False
        member, md5, size = inner
        on_switch = self.sw.verify_md5(f"flash:{d}/{os.path.basename(member)}",
                                       heartbeat=heartbeat(self.ui, "verifying MD5 on the switch", every=30))
        if on_switch != md5:
            self.ui.warn(f"Backup MD5 {md5} doesn't match the switch's {on_switch}.")
            return False
        self.backups.append(path)
        v = self.version
        with open(path + ".json", "w") as f:       # lets --restore check it's the same switch
            json.dump({"directory": d, "image": os.path.basename(member), "md5": md5, "size": size,
                       "switch_model": v.model if v else "", "switch_serial": v.serial if v else "",
                       "created": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=2)
        self.ui.ok(f"Backup verified: {path} ({member}, {size} bytes, MD5 {md5}).")
        self.report.add("Original firmware backup", [
            f"{path}", f"{member}: {size} bytes, MD5 {md5} (matches the switch)",
            f"Restore with: c6800-convert --restore {path}"])
        return True

    # ============================================== image directory / web UI
    def install_image_dir(self) -> bool:
        """`archive download-sw` the tar: installs IOS (+ web UI) into flash:/<image dir>/.
        Returns True if a reload is needed to boot from it."""
        fw = self.firmware
        if not fw.tar_path or not (self.o.webui or self.o.tftp_boot):
            if self.o.webui and not fw.tar_path:
                self.ui.warn("The web Device Manager needs the .tar firmware; skipping it (you gave a .bin).")
            return False
        expected = f"flash:/{fw.image_dir}/{fw.bin_name}"
        sub, _ = self.sw.dir_flash(f"flash:/{fw.image_dir}/")
        installed = fw.bin_name in sub and sub[fw.bin_name].size == fw.bin_size
        if installed and (not self.o.webui or "html" in sub):
            self.ui.ok(f"flash:/{fw.image_dir}/ is already installed.")
            self.webui_installed = "html" in sub
        else:
            self.ui.step("Installing the software package" + (" with the web Device Manager" if self.o.webui else ""))
            entries, free = self.sw.dir_flash()
            need = (fw.tar_size if self.o.webui else fw.bin_size) + 2 * 1048576
            if 0 <= free < need:
                raise ConversionError(f"only {free // 1048576} MB of flash free; {need // 1048576} MB needed")
            self.ui.warn("This takes about 20-25 minutes. The tar is downloaded twice (check, then install), then "
                         "written to flash - the console goes SILENT for ~13 minutes while the image is "
                         "written. That's normal: don't interrupt and don't power off.")
            flags = "/overwrite" + ("" if self.o.webui else " /imageonly")
            self.net.ensure_ip(60)
            self.critical = "installing the software into flash"

            def notes(elapsed, idle):
                return "writing the image to flash; silence is normal" if idle > 60 else None
            r = self.sw.ios(f"archive download-sw {flags} tftp://{self.net.pc_ip}/{fw.tar_name}",
                            timeout=90 * 60, check=False,
                            heartbeat=heartbeat(self.ui, "archive download-sw", notes, every=60))
            self.critical = None
            if "All software images installed" not in r.text:
                tail = "\n".join(r.output.strip().split("\n")[-15:])
                raise ConversionError(f"archive download-sw didn't finish:\n{tail}")
            self.ui.ok(f"Installed into flash:/{fw.image_dir}/.")
            self.webui_installed = self.o.webui
        boot = self.sw.boot_path()
        if expected not in boot:
            self.sw.config([f"boot system {expected}"])
            boot = self.sw.boot_path()
        self.ui.ok(f"BOOT = {boot}")
        running = (self.version.image if self.version else "").replace("flash:/", "flash:")
        return running != expected.replace("flash:/", "flash:")

    def reload(self, why: str) -> None:
        self.ui.step(f"Reloading to {why}")
        s = Stream(self.con)
        run(self.con, "reload", prompt=IOS_PROMPT,
            answers=[(r"Save\? \[yes/no\]: ?$", "no"), (r"Proceed with reload\? \[confirm\]", "")],
            return_on=[r"Proceed with reload\? \[confirm\]", r"Reload requested"], timeout=60)
        state = self.watch_boot(s, timeout=20 * 60)
        if state != "ios-ret":
            raise ConversionError(f"after reload the switch ended up in state '{state}'")
        self.reach_prompt()
        self.session_setup()

    def patch_webui(self) -> None:
        fw, ps = self.firmware, self.webui_ps
        if not (self.o.webui and ps and ps.files):
            return
        sub, _ = self.sw.dir_flash(f"flash:/{fw.image_dir}/")
        if "html" not in sub:
            return
        self.ui.step("Patching the web Device Manager")
        running = self.version.version if self.version else ""
        if running != fw.version:
            # the patched files were made from the firmware tar; never put them on other releases
            self.ui.warn(f"The switch runs {running}, but the web UI patch was built for {fw.version}; skipping it.")
            self.report.problems.append(f"web UI patch skipped: switch runs {running}, patch built for {fw.version}")
            return
        self.net.ensure_ip(60)
        try:
            lines = webui.deploy(self.sw, self.ui, self.net.pc_ip, fw.image_dir, ps)
        except webui.WebUIPatchError as e:
            raise ConversionError(str(e))
        self.ui.ok(f"Web UI patched ({len(ps.files)} files). No reload needed.")
        self.report.add("Web Device Manager", [f"Installed from {fw.tar_name}"] + lines)

    def delete_loose_bin(self) -> None:
        fw = self.firmware
        if not self.version or f"/{fw.image_dir}/" not in self.version.image:
            return
        entries, _ = self.sw.dir_flash()
        if fw.bin_name in entries and not entries[fw.bin_name].is_dir:
            self.sw.ios(f"delete /force flash:{fw.bin_name}", timeout=120)
            self.ui.ok(f"Deleted the duplicate flash:{fw.bin_name} (IOS now runs from flash:/{fw.image_dir}/).")

    # ============================================================== health
    def health(self) -> None:
        self.ui.step("Health checks")
        sw, rep = self.sw, self.report
        v = sw.show_version()
        self.version = v
        lines = [f"Model {v.model}, serial {v.serial}, base MAC {v.mac}",
                 f"IOS {v.software} {v.version}, image {v.image}",
                 f"Boot loader {v.loader}"]
        rep.raw.append(("show version", v.raw))
        boot = sw.boot_path()
        lines.append(f"BOOT {boot}")
        if v.image.replace("flash:/", "flash:") not in boot.replace("flash:/", "flash:"):
            rep.problems.append(f"BOOT ({boot}) doesn't point at the running image ({v.image})")

        post = sw.ios("show post", check=False).output
        rep.raw.append(("show post", post))
        passed, failed = post.count("Status Passed"), post.count("Status Failed")
        lines.append(f"POST: {passed} passed, {failed} failed")
        if failed:
            rep.problems.append(f"{failed} power-on self test(s) failed (see show post)")

        env = sw.ios("show env all", check=False).output
        rep.raw.append(("show env all", env))
        for psu in re.findall(r"(?m)^\s*\d[AB]\s+.*$", env):
            lines.append(f"PSU: {' '.join(psu.split())}")
        for l in env.split("\n"):
            if re.search(r"FAN|TEMPERATURE", l) and l.strip():
                lines.append(l.strip())
        if re.search(r"(?i)faulty|failed|not ok|critical", env):
            rep.problems.append("show env all reports a fault (see the report's command output)")
        if "No Input Power" in env:
            lines.append("Note: a PSU with 'No Input Power' just has no AC cord (fine; one PSU is enough, and "
                         "its fan alarm '%HARDWARE-5-FAN_NOT_PRESENT' is the unpowered PSU's fan)")

        poe = sw.ios("show power inline", check=False).output
        rep.raw.append(("show power inline", poe))
        # the module column is the stack member number: a former Instant Access card can be 2 or more
        m = re.search(r"(?m)^\s*\d+\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$", poe)
        if m:
            lines.append(f"PoE budget {m.group(1)} W (used {m.group(2)} W)")

        status = sw.ios("show interfaces status", check=False).output
        rep.raw.append(("show interfaces status", status))
        gi = len(re.findall(r"(?m)^Gi\d", status))
        te = len(re.findall(r"(?m)^Te\d", status))
        lines.append(f"Ports: {gi} x 1G, {te} x 10G SFP+, plus MGMT (FastEthernet0)")

        inv = sw.ios("show inventory", check=False).output
        rep.raw.append(("show inventory", inv))
        for name, pid, sn in re.findall(r'NAME: "([^"]+)".*?\n\s*PID: ([^,]*?)\s*,.*?SN: ?(\S*)', inv):
            lines.append(f"Inventory: {name} - {pid.strip()} {sn}")

        lic = sw.ios("show license", check=False).output
        rep.raw.append(("show license", lic))
        lines.append("Licence: LAN Base layer-2 features work; IOS sees the hardware as a 2960-XR and reports "
                     "the IP Lite (layer 3) licence as unlicensed, so treat/sell it as a layer-2 switch")

        rep.add("Switch", lines)
        for l in lines:
            self.ui.info(l)
        if rep.problems:
            for p in rep.problems:
                self.ui.warn(p)
        else:
            self.ui.ok("No problems found.")

    # =============================================================== tests
    def tests(self) -> None:
        if self.o.tests == "none":
            return
        self.ui.step("Functional tests")
        if self.webui_installed:
            self.test_webui()
        if self.o.tests == "full":
            if self.ui.interactive:
                self.test_ports()
            else:
                self.ui.info("Front-port and PoE tests need someone to move cables; skipped in non-interactive mode.")

    def test_webui(self) -> None:
        sw_ip, user = self.net.sw_ip, "c6800test"
        pw = secrets.token_urlsafe(9)        # letters, digits, - and _ only (no '?' which IOS treats as help)
        self.con.secrets.append(pw)
        self.sw.config([f"enable secret {pw}", f"username {user} privilege 15 secret {pw}",
                        "ip http server", "ip http authentication local"])
        self.enable_secret = pw
        auth = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()

        # urllib would follow redirects to any host and resend the Authorization header there.
        # Follow them ourselves, and only to the switch itself.
        opener = urllib.request.build_opener(_NoRedirect)

        def get(path: str, hops: int = 3) -> tuple[int, str]:
            url = f"http://{sw_ip}{path}"
            req = urllib.request.Request(url, headers={"Authorization": auth})
            try:
                with opener.open(req, timeout=30) as r:
                    return r.status, r.read(400000).decode("latin-1")
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
                if loc and hops > 0:
                    target = urllib.parse.urlsplit(urllib.parse.urljoin(url, loc))
                    if target.scheme == "http" and target.hostname == sw_ip and target.port in (None, 80):
                        return get(urllib.parse.urlunsplit(("", "", target.path or "/", target.query, "")),
                                   hops - 1)
                    self.ui.warn(f"The switch redirected to {loc}; not following it (it isn't the switch).")
                return e.code, ""
            except OSError as e:
                return 0, str(e)

        status, body = 0, ""
        for _ in range(10):
            status, body = get("/level/15/exec/-/show/version")
            if status == 200:
                break
            time.sleep(3)
        results = []
        if status == 200 and self.firmware.version in body:
            results.append(f"HTTP server answers with authentication; 'show version' over HTTP reports {self.firmware.version}")
            self.ui.ok(results[-1])
        else:
            self.report.problems.append(f"web server check failed (HTTP {status})")
            self.ui.warn(f"Web server check failed (HTTP {status}).")
        if self.webui_installed:
            st, _ = get("/")
            results.append(f"Device Manager start page: HTTP {st}")
            (self.ui.ok if st == 200 else self.ui.warn)(results[-1])
        self.report.add("Web interface test", results)
        self.tests_done.append("web")
        if self.ui.interactive and self.webui_installed:
            self.ui.secret_note(f"Have a look if you like: http://{sw_ip}/  user {user}  password {pw}  "
                                f"(temporary; erased at the end). Firefox/Chrome may log harmless "
                                f"'XML Parsing Error' and font 404 messages in the developer console.")
            self.ui.pause("Press Enter to continue")

    def test_ports(self) -> None:
        net, sw = self.net, self.sw
        if not self.ui.yes_no("Test the front ports (move this PC's cable to a front port; optionally plug in "
                              "a PoE device such as a camera, phone or access point)?", True):
            return
        self.ui.instruct("Move the cable", [
            "Unplug the Ethernet cable from the switch's MGMT port.",
            "Plug it into front port 1 (any copper front port works)."])
        sw.config(["interface FastEthernet0", "no ip address", "shutdown",
                   "interface vlan 1", f"ip address {net.sw_ip} {net.netmask}", "no shutdown"])
        self.fa0_configured = False
        self.ui.pause("Press Enter once the cable is in a front port")
        self.ui.info("Waiting for the port to start forwarding (spanning tree takes ~30 seconds) ...")
        deadline, loss = time.time() + 150, 100
        while time.time() < deadline:
            if net.ensure_ip(5):
                loss = host_ping(net.sw_ip, net.iface, count=2)
                if loss < 100:
                    break
            time.sleep(3)
        results = []
        if loss == 100:
            self.report.problems.append("this PC couldn't reach the switch through a front port")
            self.ui.warn("This PC can't reach the switch through the front port. Is the cable in a front port "
                         "and the port LED on?")
            self.report.add("Port tests", ["PC on a front port: FAILED (no ping)"])
            return
        pc_port = sw.mac_port(net.mac) or "?"
        speed = sw.port_status(pc_port) if pc_port != "?" else ""
        results.append(f"PC on {pc_port} ({speed}): switch reachable, data path OK")
        self.ui.ok(results[-1])

        if self.ui.yes_no("Plug in another device (PoE camera/phone/AP, or any DHCP device) to test PoE "
                          "and port-to-port traffic?", True):
            t0 = time.time()
            self.ui.pause("Plug it into another front port, then press Enter")
            self.ui.info("Watching for link, PoE and a DHCP lease (up to 3 minutes) ...")
            dev_port, poe, lease = None, None, None
            deadline = time.time() + 180
            while time.time() < deadline and not (dev_port and lease):
                ports = [p for p in sw.connected_ports() if port_short(p) != port_short(pc_port)]
                poe_map = sw.poe_ports()
                leases = self.dns.leases_since(t0)
                if leases:
                    lease = leases[-1]
                    dev_port = sw.mac_port(lease[1]) or dev_port
                if not dev_port and ports:
                    dev_port = ports[0]
                if dev_port and port_short(dev_port) in poe_map:
                    poe = poe_map[port_short(dev_port)]
                time.sleep(5)
            if not dev_port:
                results.append("Second device: no link seen")
                self.ui.warn(results[-1])
            else:
                results.append(f"Second device on {dev_port} ({sw.port_status(dev_port)})")
                self.ui.ok(results[-1])
                if poe:
                    results.append(f"PoE on {dev_port}: {poe['watts']} W allocated, {poe['device']}, class {poe['class']}")
                    self.ui.ok(results[-1])
                else:
                    results.append(f"PoE on {dev_port}: not drawing power (fine if the device isn't PoE-powered)")
                    self.ui.info(results[-1])
                if lease:
                    ip = lease[0]
                    loss = host_ping(ip, net.iface, count=4)
                    results.append(f"Device got {ip} by DHCP from this PC through the switch; ping loss {loss}%")
                    (self.ui.ok if loss < 100 else self.ui.warn)(results[-1])
                    if loss < 100:
                        results += self.test_vlan_isolation(dev_port, ip)
                else:
                    results.append("No DHCP lease from the device (static IP?); skipped the ping and VLAN tests")
                    self.ui.info(results[-1])
        self.report.add("Port tests", results)
        self.tests_done.append("ports")

    def test_vlan_isolation(self, port: str, ip: str) -> list[str]:
        net, sw = self.net, self.sw
        self.ui.info(f"VLAN test: moving {port} into VLAN 999; the device should become unreachable ...")
        sw.config(["vlan 999", "name C6800-TEST", "exit", f"interface {port}",
                   "switchport mode access", "switchport access vlan 999"])
        time.sleep(4)
        isolated = host_ping(ip, net.iface, count=4) == 100
        sw.config([f"interface {port}", "switchport access vlan 1", "exit", "no vlan 999"])
        self.ui.info("Moved it back to VLAN 1; waiting for it to be reachable again (~30 s) ...")
        back = False
        deadline = time.time() + 120
        while time.time() < deadline and not back:
            back = host_ping(ip, net.iface, count=2) < 100
        out = [f"VLAN isolation: {'device unreachable from another VLAN (correct)' if isolated else 'FAILED - still reachable'}",
               f"Back in VLAN 1: {'reachable again' if back else 'NOT reachable'}"]
        for l in out:
            (self.ui.ok if ("correct" in l or "again" in l) else self.ui.warn)(l)
        if not (isolated and back):
            self.report.problems.append("VLAN isolation test failed")
        return out

    # =============================================================== reset
    def reset(self) -> None:
        sw = self.sw
        if not self.o.reset or not self.ui.yes_no(
                "Reset the switch to factory defaults now (erase the configuration, VLANs and test settings)?", True):
            sw.config(["logging console"], check=False)
            self.ui.info("Left the switch as it is. Nothing has been saved: use 'write memory' on the switch to "
                         "keep the running configuration.")
            return
        self.ui.step("Reset to factory defaults")
        sw.ios("delete /force flash:vlan.dat", check=False)
        for d in ("pnp-info", "pnp-tech"):
            sw.ios(f"delete /force /recursive flash:{d}", check=False, timeout=120)
        sw.ios("write erase", answers=[(r"\[confirm\] ?$", "")], timeout=60)
        entries, free = sw.dir_flash()
        self.report.add("Final state", [f"Flash: {', '.join(sorted(entries))} ({free // 1048576} MB free)",
                                        "Startup configuration erased, vlan.dat deleted"])
        s = Stream(self.con)
        run(self.con, "reload", prompt=IOS_PROMPT,
            answers=[(r"Save\? \[yes/no\]: ?$", "no"), (r"Proceed with reload\? \[confirm\]", "")],
            return_on=[r"Proceed with reload\? \[confirm\]", r"Reload requested"], timeout=60)
        self.ui.ok("Configuration erased; the switch is restarting with factory defaults.")
        if self.o.wait_final_boot:
            state = self.watch_boot(s, timeout=20 * 60)
            if state == "ios-ret":
                self.ui.ok("Clean boot finished: the switch is at 'Press RETURN to get started!' with no "
                           "configuration. Ready for use or sale.")
            else:
                self.report.problems.append(f"final boot ended in state {state}")

    # ============================================================= restore
    def restore(self, backup: str) -> None:
        """Put the original Instant Access firmware back from a backup made by this script
        (`archive tar /create` of the old image directory), and boot it."""
        name = os.path.basename(backup)
        try:
            fwmod.check_backup_tar(backup)       # every entry gets unpacked onto the switch
        except fwmod.FirmwareError as e:
            raise ConversionError(str(e))
        inner = fwmod.inner_bin_md5(backup)
        if not inner:
            raise ConversionError(f"{backup} contains no .bin image")
        member, md5, size = inner
        # these names come from the backup file and are typed onto the switch: check them first
        name = cli_name(name, "backup file name")
        image = cli_name(os.path.basename(member), "image name inside the backup")
        if member != image:
            raise ConversionError(f"{backup}: expected the image at the top of the tar, found {member!r}")
        d = image[:-len(".bin")]          # flash directory = image name (the tar's own name may differ)
        cli_name(d, "image folder name")
        meta = {}
        if os.path.isfile(backup + ".json"):
            with open(backup + ".json") as f:
                meta = json.load(f)

        state = self.detect()
        for _ in range(8):
            if state == "ios-2960x":
                break
            if state == "ios-ia":
                self.ui.ok("The switch is already running the Instant Access software; nothing to restore.")
                return
            if state == "loader":
                s = Stream(self.con)
                self.con.send("boot\r")
                state = self.watch_boot(s, expect_ia=True)
            elif state == "booting":
                state = self.watch_boot(Stream(self.con, start=max(0, self.con.mark() - 4000)), expect_ia=True)
            elif state == "ios-ret":
                self.reach_prompt()
                state = self.classify_ios()
            elif state == "off":
                state = self.power_on_normally()
            else:
                raise ConversionError(f"the switch is in an unexpected state ({state}); restore needs it "
                                      f"running the converted 2960-X IOS")
        else:
            raise ConversionError("couldn't get the switch to the 2960-X IOS prompt")

        self.session_setup()
        v = self.version = self.sw.show_version()
        if meta.get("switch_serial") and v.serial and meta["switch_serial"] != v.serial:
            self.ui.warn(f"This backup was taken from switch {meta['switch_serial']}, but this switch is "
                         f"{v.serial}. The firmware isn't unit-specific, but check it's the right file.")
            if not self.ui.yes_no("Restore it to this switch anyway?", False):
                raise Abort("backup is from another switch")

        self.ui.step(f"Restoring {d}")
        sub, _ = self.sw.dir_flash(f"flash:/{d}/")
        on_flash = image in sub and sub[image].size == size and \
            self.sw.verify_md5(f"flash:/{d}/{image}") == md5
        if on_flash:
            self.ui.ok(f"flash:/{d}/{image} is already on the switch and matches the backup.")
        else:
            _, free = self.sw.dir_flash()
            if 0 <= free < size + 2 * 1048576:
                raise ConversionError(f"only {free // 1048576} MB of flash free; the backup needs "
                                      f"{size // 1048576 + 2} MB")
            self.sw.ios(f"mkdir flash:{d}", check=False, answers=[(r"Create directory filename \[[^\]]*\]\? ?$", "")])
            self.net.ensure_ip(60)
            self.ui.info(f"Copying the backup onto the switch (about {size // 1048576} MB; flash writes take a "
                         f"few minutes, the console may go quiet).")
            self.critical = "writing the restored firmware to flash"
            r = self.sw.ios(f"archive tar /xtract tftp://{self.net.pc_ip}/{name} flash:/{d}/", timeout=45 * 60,
                            check=False, heartbeat=heartbeat(self.ui, "extracting the backup to flash", every=60))
            self.critical = None
            if r.errors:
                raise ConversionError(f"archive tar /xtract failed: {'; '.join(r.errors)}")
            got = self.sw.verify_md5(f"flash:/{d}/{image}",
                                     heartbeat=heartbeat(self.ui, "verifying MD5 on the switch", every=30))
            if got != md5:
                raise ConversionError(f"restored image MD5 is {got}, the backup's is {md5}; not switching to it")
            self.ui.ok(f"flash:/{d}/{image} restored, MD5 matches ({md5}).")

        target = f"flash:/{d}/{image}"
        self.sw.config([f"boot system {target}"])
        boot = self.sw.boot_path()
        if target.replace("flash:/", "flash:") not in boot.replace("flash:/", "flash:"):
            raise ConversionError(f"couldn't set BOOT (it is '{boot}')")
        self.ui.ok(f"BOOT = {boot}")
        lines = [f"Restored {d} from {backup} (MD5 {md5})", f"BOOT = {boot}"]

        if self.o.reset and self.ui.yes_no("Also erase the configuration and VLANs (factory defaults)?", True):
            self.sw.ios("delete /force flash:vlan.dat", check=False)
            for x in ("pnp-info", "pnp-tech"):
                self.sw.ios(f"delete /force /recursive flash:{x}", check=False, timeout=120)
            self.sw.ios("write erase", answers=[(r"\[confirm\] ?$", "")], timeout=60)
            lines.append("Configuration erased")
        if self.fw is None:
            self.ui.info("The 2960-X IOS stays on flash too (delete it later if you want the space back).")

        self.ui.step("Rebooting into the Instant Access software")
        s = Stream(self.con)
        run(self.con, "reload", prompt=IOS_PROMPT,
            answers=[(r"Save\? \[yes/no\]: ?$", "no"), (r"Proceed with reload\? \[confirm\]", "")],
            return_on=[r"Proceed with reload\? \[confirm\]", r"Reload requested"], timeout=60)
        state = self.watch_boot(s, timeout=30 * 60, expect_ia=True)
        if state != "ios-ia":
            self.report.problems.append(f"after reload the switch ended in state '{state}', not the IA image")
            raise ConversionError(f"the switch didn't start the Instant Access image (state '{state}')")
        self.wait_until_settled(s)
        lines.append("Instant Access image booted")
        self.report.add("Restore", lines)
        self.ui.ok("The switch is back on its original Instant Access firmware. (The upgraded boot loader "
                   "stays; the Instant Access image boots with it.)")

    def power_on_normally(self) -> str:
        self.ui.instruct("Power on the switch normally", [
            "Plug in a power cord. Do NOT hold the MODE button this time."])
        self.ui.pause("Press Enter, then plug in the power")
        s = Stream(self.con)
        try:
            s.expect([("out", r"\S")], timeout=600, heartbeat=heartbeat(self.ui, "waiting for power-on", every=30))
        except ConsoleTimeout:
            raise ConversionError("nothing appeared on the console; check the power and the console cable")
        return self.watch_boot(Stream(self.con, start=s.start), expect_ia=True)

    def wait_until_settled(self, s: Stream, quiet: float = 90, timeout: float = 20 * 60) -> None:
        """After an image has started: wait through any microcode programming until the
        console is quiet (or shows 'Press RETURN')."""
        programming = False
        deadline = time.time() + timeout
        hb = heartbeat(self.ui, "waiting for start-up to finish", every=60)
        while time.time() < deadline:
            try:
                name, _ = s.expect([("micro", r"Front-end Microcode IMG MGR: Programming device"),
                                    ("micro_done", r"Microcode programming complete\."),
                                    ("ret", r"Press RETURN to get started")], timeout=10, heartbeat=hb)
            except ConsoleTimeout:
                if not programming and self.con.idle_for() > quiet:
                    return
                continue
            if name == "micro":
                programming = True
                self.critical = "programming the PoE/PHY microcode"
                self.ui.danger("Programming PoE/PHY microcode. DO NOT POWER OFF (a few minutes).")
            elif name == "micro_done":
                programming = False
                self.critical = None
                self.ui.ok("Microcode programming complete.")
            elif name == "ret" and not programming:
                return
        self.critical = None
