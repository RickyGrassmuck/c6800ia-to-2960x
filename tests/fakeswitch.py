"""A simulated C6800IA / Catalyst 2960-X serial console on a pseudo-terminal, for tests.

The script under test opens `FakeSwitch.path` like a USB console adapter. Behaviour is
modelled on console logs of real conversions:

* boot loader: lines end in "\\r\\n\\r", a " -- MORE --" pager in flash_init, no line editing;
* IOS: "--More--" erased with backspaces once answered, long command lines scrolled
  horizontally at the terminal width ("$" + 70 backspaces), "Switch>" / "Switch#" prompts;
* syslog messages ("\\r\\nDec  3 12:00:00.123: %LINK-3-UPDOWN: ...", no newline after them)
  printed whenever logging console is on: right after prompts, in the middle of echoed
  commands, during long commands;
* first boot of the new IOS upgrades the boot loader and restarts, then programs microcode;
* "Press RETURN to get started!", PnP discovery delaying the setup dialog, and Enter presses
  typed in the meantime fed to the dialog ("% Please answer 'yes' or 'no'.");
* a single-word unknown command at the exec prompt is looked up as a host name (a stray "no"
  typed at Switch> does this on the real switch).

Firmware, serial numbers and MAC addresses are fake. Everything the script typed is kept in
`commands`; things a real switch would object to are collected in `problems`.
"""
from __future__ import annotations

import hashlib
import io
import os
import queue
import random
import re
import tarfile
import threading
import time
import tty

IA_DIR = "c6800ia-universalk9-mz.152-4t.E1"
IA_BIN = IA_DIR + ".bin"
SERIAL = "FOC0000T3ST"
MAC = "00:11:22:33:44:55"


class PowerCycle(Exception):
    pass


class Stopped(Exception):
    pass


def _md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


class FakeSwitch:
    def __init__(self, tftp_root: str, *, state: str = "ios-ia", baud: int = 9600, seed: int = 1,
                 chatter: float = 0.0, prompt_syslog: float = 0.0, pnp_delay: float = 3.0,
                 enable_secret: str | None = None, scale: float = 1.0,
                 stalls: float = 0.0, stall_max: float = 2.0, cmd_delay: float = 0.0, member: int = 1):
        """state: 'ios-ia' (old firmware at Switch>), 'off', 'loader'.
        chatter: random syslog messages per second while logging console is on.
        prompt_syslog: probability that a syslog message follows a prompt within 0.05-0.4 s.
        scale: multiplies the length of the slow phases (copy, install, boot).
        stalls: latency spikes per second of output: the output stops for 0.2..stall_max s
        (anywhere: mid-line, mid-prompt, between an echo and the output).
        cmd_delay: commands start after a random 0..cmd_delay s (busy CPU); one in ten
        takes up to 3x as long.
        member: stack member number. A former Instant Access card can keep the number it had
        in the fabric (switch 2: ports Gi2/0/x, PSUs 2A/2B, PoE module 2)."""
        self.tftp_root = tftp_root
        self.upload_dir: str | None = None         # set by the test's fake TFTP receiver
        self.rng = random.Random(seed)
        self.baud = baud
        self.chatter = chatter
        self.prompt_syslog = prompt_syslog
        self.pnp_delay = pnp_delay
        self.scale = scale
        self.stalls, self.stall_max, self.cmd_delay = stalls, stall_max, cmd_delay
        self.stall_log: list[float] = []
        self.member = member
        self.commands: list[str] = []
        self.problems: list[str] = []
        self.boots: list[str] = []
        self.log = bytearray()                      # everything sent to the script

        # switch state
        ia_bin = bytes(self.rng.getrandbits(8) for _ in range(48 * 1024))
        self.files: dict[str, bytes] = {
            "fex-vlan.dat": b"x" * 556,
            f"{IA_DIR}/{IA_BIN}": ia_bin,
            f"{IA_DIR}/info": b"version_suffix: universalk9-152-4t.E1\n",
            f"{IA_DIR}/html/foo.html": b"",
            "vlan.dat": b"v" * 1000,
        }
        self.dirs: set[str] = {"dc_profile_dir", IA_DIR, f"{IA_DIR}/html"}
        self.vars: dict[str, str] = {}
        self.boot_var = f"flash:/{IA_DIR}/{IA_BIN}"
        self.loader_version = "15.0(2r)EX3"
        self.microcode_done = False
        self.enable_secret = enable_secret
        self.software = "ia"                        # what runs in IOS mode: ia | 2960x
        self.image = ""
        self.mode = "off"
        self._reset_session()

        # pty + threads
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self._in: queue.Queue[str] = queue.Queue()
        self._out = bytearray()
        self._olock = threading.Lock()
        self._power: bool | None = None             # pending power cycle (True = MODE held)
        self._stopped = False
        if state == "ios-ia":
            self.software, self.image, self.mode = "ia", self.boot_var, "exec"
        elif state == "loader":
            self.mode, self.flash_inited = "loader", False
        self._threads = [threading.Thread(target=f, daemon=True, name=n) for f, n in
                         ((self._reader, "sim-reader"), (self._writer, "sim-writer"),
                          (self._cpu, "sim-cpu"), (self._chatter, "sim-chatter"))]
        for t in self._threads:
            t.start()

    def _reset_session(self) -> None:
        self.priv = False
        self.cfg = ""                               # "", "config", "config-if", ...
        self.cfg_if = ""
        self.term_len, self.term_width = 24, 80
        self.logging = True
        self.file_prompt_quiet = False
        self.config_modified = False
        self.fa0_ip = False
        self.flash_inited = False
        self.http = False

    # ----------------------------------------------------------------- control
    def power_cycle(self, mode_held: bool, delay: float = 0.0) -> None:
        def go():
            self._power = mode_held
        if delay:
            threading.Timer(delay, go).start()
        else:
            go()

    def stop(self) -> None:
        self._stopped = True
        time.sleep(0.2)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    # ------------------------------------------------------------------- I/O
    def _reader(self) -> None:
        while not self._stopped:
            try:
                data = os.read(self.master, 1024)
            except OSError:
                return
            for ch in data.decode("latin-1"):
                self._in.put(ch)

    def _writer(self) -> None:
        per_tick = max(1, self.baud // 10 // 100)    # bytes per 10 ms
        while not self._stopped:
            with self._olock:
                chunk = bytes(self._out[:per_tick])
                del self._out[:per_tick]
            if chunk:
                try:
                    os.write(self.master, chunk)
                except OSError:
                    return
                if self.stalls and self.rng.random() < self.stalls * 0.01:
                    d = self.rng.uniform(0.2, self.stall_max)
                    self.stall_log.append(d)
                    time.sleep(d)
            time.sleep(0.01)

    def emit(self, text: str) -> None:
        b = text.encode("latin-1")
        with self._olock:
            self._out += b
            self.log += b

    def drain(self) -> None:
        while not self._stopped:
            with self._olock:
                if not self._out:
                    return
            time.sleep(0.01)

    def out_ios(self, text: str) -> None:
        self.emit(text.replace("\n", "\r\n"))

    def out_loader(self, text: str) -> None:
        self.emit(text.replace("\n", "\r\n\r"))

    def sleep(self, seconds: float) -> None:
        """Sleep while the switch is busy; a power cycle interrupts it."""
        end = time.time() + seconds
        while time.time() < end:
            self._check_power()
            time.sleep(0.02)

    def _check_power(self) -> None:
        if self._stopped:
            raise Stopped()
        if self._power is not None:
            raise PowerCycle()

    def getch(self) -> str:
        while True:
            self._check_power()
            try:
                return self._in.get(timeout=0.05)
            except queue.Empty:
                continue

    def flush_input(self) -> None:
        while True:
            try:
                self._in.get_nowait()
            except queue.Empty:
                return

    def readline(self, prompt: str, echo: bool = True, scroll: bool = True) -> str:
        line, shift = "", 0
        while True:
            ch = self.getch()
            if ch == "\r":
                self.emit("\r\n")
                return line
            if ch == "\n":
                continue
            if ch in "\b\x7f":
                if line:
                    line = line[:-1]
                    if echo:
                        self.emit("\b \b")
                continue
            if ch < " ":
                continue
            line += ch
            if not echo:
                continue
            self.emit(ch)
            visible = len(prompt) + len(line) - shift
            if scroll and visible >= self.term_width - 1:
                full = prompt + line
                self.emit("\b" * 70 + "$" + full[-59:])
                shift = len(full) - 60

    def syslog(self, msg: str) -> None:
        t = time.time()
        stamp = time.strftime("%b %e %H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
        self.emit(f"\r\n{stamp}: {msg}")

    def _chatter(self) -> None:
        msgs = ["%LINK-3-UPDOWN: Interface GigabitEthernet1/0/7, changed state to up",
                "%LINEPROTO-5-UPDOWN: Line protocol on Interface GigabitEthernet1/0/7, changed state to up",
                "%ILPOWER-5-IEEE_DISCONNECT: Interface Gi1/0/3: PD removed",
                "%PLATFORM_ENV-6-FRU_PS_OIR: FRU Power Supply 2 powered off",
                "%HARDWARE-5-FAN_NOT_PRESENT: Fan  is not present"]
        while not self._stopped:
            if self.chatter <= 0:
                time.sleep(0.2)
                continue
            time.sleep(self.rng.expovariate(self.chatter))
            if self.logging and self.mode in ("exec", "pnp"):
                self.syslog(self.rng.choice(msgs))

    def _syslog_later(self, msg: str, lo: float = 0.05, hi: float = 0.4) -> None:
        def go():
            self.drain()
            time.sleep(self.rng.uniform(lo, hi))
            if self.logging and self.mode == "exec":
                self.syslog(msg)
        threading.Thread(target=go, daemon=True).start()

    # ------------------------------------------------------------------- main
    def _cpu(self) -> None:
        while not self._stopped:
            try:
                if self._power is not None:
                    held, self._power = self._power, None
                    self.power_on(held)
                    continue
                if self.mode == "off":
                    self.getch()
                elif self.mode == "loader":
                    self.emit("switch: ")
                    self.loader_cmd(self.readline("switch: ", scroll=False).strip())
                elif self.mode == "press-return":
                    if self.getch() == "\r":
                        self.emit("\r\n")
                        self.mode = "exec"
                        self._reset_session()
                        self.flash_inited = True
                elif self.mode == "exec":
                    p = self.prompt()
                    self.emit(p)
                    if self.rng.random() < self.prompt_syslog and self.logging:
                        self._syslog_later("%LINK-3-UPDOWN: Interface FastEthernet0, changed state to up")
                    line = self.readline(p)
                    self.ios_cmd(line.strip())
                else:
                    time.sleep(0.05)
            except PowerCycle:
                continue
            except Stopped:
                return

    def prompt(self) -> str:
        if self.cfg:
            return f"Switch({self.cfg})#"
        return "Switch#" if self.priv else "Switch>"

    # ----------------------------------------------------------------- boot
    def power_on(self, mode_held: bool) -> None:
        self.flush_input()
        self.mode = "booting"
        self.boots.append("power-on" + (" (MODE)" if mode_held else ""))
        self._reset_session()
        self.sleep(0.5)
        self.post()
        if mode_held:
            self.sleep(1.0)
            self.out_loader("\nThe system has been interrupted prior to initializing the\nflash filesystem.  "
                            "The following commands will initialize\nthe flash filesystem, and finish loading "
                            "the operating system\nsoftware:\n\n    flash_init\n    boot\n\n\n")
            self.mode = "loader"
            return
        self.autoboot()

    def post(self) -> None:
        self.out_ios("\nCPU rev: B\nImage passed digital signature verification\nBoard rev: 6\n"
                     "Testing DataBus...\nTesting AddressBus...\nTesting Memory from 0x00000000 to 0x1fffffff...  ")
        for c in "-\\|/-\\|/-\\|/":
            self.emit(f"\b\b{c} ")
            self.sleep(0.02)
        self.out_ios("\nUsing driver version 4 for media type 1\nXmodem file system is available.\n"
                     f"Base ethernet MAC Address: {MAC}\nThe password-recovery mechanism is enabled.\n"
                     "USB Console INIT\n")

    def flash_init_text(self) -> None:
        lines = []
        for i in range(5, 10):
            lines += [f"mifs[{i}]: 5 files, 1 directories", f"mifs[{i}]: Total bytes     :     258048",
                      f"mifs[{i}]: Bytes used      :       8192", f"mifs[{i}]: Bytes available :     249856",
                      f"mifs[{i}]: mifs fsck took 0 seconds."]
        self.out_loader("Initializing Flash...\n" + "\n".join(lines[:20]) + "\n")
        self.emit(" -- MORE --")
        self.getch()
        self.emit("\r\n\r")
        self.out_loader("\n".join(lines[20:]) + "\n...done Initializing Flash.\n")

    def autoboot(self) -> None:
        self.out_loader("Initializing Flash...\n...done Initializing Flash.\n")
        path = self.boot_var
        if not self.exists(path):
            bins = sorted(p for p in self.files if p.endswith(".bin"))
            path = "flash:/" + bins[0] if bins else ""
        if not path:
            self.out_loader("\nError loading \"flash:\"\n\n")
            self.mode = "loader"
            return
        self.boot_image(path)

    def boot_image(self, path: str) -> None:
        if not self.exists(path):
            self.out_loader(f"Error loading \"{path}\"\n\n")
            self.mode = "loader"
            return
        self.boots.append(path)
        self.mode = "booting"
        self.out_ios(f"Loading \"{path}\"...Verifying image {path}......")
        self.sleep(0.5 * self.scale)
        self.out_ios("Image passed digital signature verification\n" + "@" * 300 + "\n")
        self.out_ios(f"File \"{path}\" uncompressed and installed, entry point: 0x3000\nexecuting...\n\n"
                     "              Restricted Rights Legend\n\nUse, duplication, or disclosure by the "
                     "Government is\nsubject to restrictions as set forth in subparagraph\n\n")
        self.flush_input()
        self.image = path
        if "c6800ia" in path:
            self.software = "ia"
            self.out_ios("Cisco IOS Software, C6800IA Software (C6800IA-UNIVERSALK9-M), Version 15.2(4t)E1, "
                         "RELEASE SOFTWARE (fc2)\nTechnical Support: http://www.cisco.com/techsupport\n"
                         "Initializing flashfs...\n...done Initializing flashfs.\nPOST: MA BIST : Begin\n"
                         "POST: MA BIST : End, Status Passed\n\nPress RETURN to get started!\n\n\n")
            self.mode = "press-return"
            return
        self.software = "2960x"
        self.out_ios("Cisco IOS Software, C2960X Software (C2960X-UNIVERSALK9-M), Version 15.2(7)E14, "
                     "RELEASE SOFTWARE (fc6)\nTechnical Support: http://www.cisco.com/techsupport\n"
                     "Initializing flashfs...\n...done Initializing flashfs.\nChecking for Bootloader upgrade..")
        if self.loader_version != "15.2(7r)E":
            self.out_ios("New version = Version 15.2(7r)E             , \nCurrent version = Version "
                         f"{self.loader_version}, RELEASE S\nUpgrading Boot Loader...\n writing boot sectors..\n")
            self.sleep(1.0 * self.scale)
            self.loader_version = "15.2(7r)E"
            self.out_ios("Boot Upgrade image auto-rebooting ... Burning parameters into flash parameter block:\n"
                         f"    MAC address: {MAC.upper()}\n    System serial number: {SERIAL}\n"
                         "Parameters burned into parameter block.\ndone.\nThe system will now restart\n")
            self.boots.append("loader-upgrade-restart")
            self.post()
            self.autoboot()
            return
        self.out_ios("\nBoot Loader upgrade not needed(v)\n")
        if not self.microcode_done:
            self.out_ios("Front-end Microcode IMG MGR: Preparing to program device microcode...\n"
                         "Front-end Microcode IMG MGR: Programming device 0...rwRrrrrrrw")
            for _ in range(20):
                self.emit("sssssssssp")
                self.sleep(0.05 * self.scale)
            self.out_ios("\nFront-end Microcode IMG MGR: Microcode programming complete for device 0.\n"
                         "Front-end Microcode IMG MGR: Microcode programming complete.\n")
            self.microcode_done = True
        self.out_ios("POST: MA BIST : Begin\nPOST: MA BIST : End, Status Passed\nWaiting for Stack Master "
                     "Election...\nPOST: Thermal Tests : End, Status Passed\nElection Complete\n"
                     "Switch 1 booting as Master\n\ncisco C6800IA-48FPDR (APM86XXX) processor (revision D0) with "
                     f"524288K bytes of memory.\nProcessor board ID {SERIAL}\n\nPress RETURN to get started!\n\n\n")
        self.sleep(0.3)
        # PnP discovery: syslog for a while; keystrokes are kept for the dialog
        self.mode = "pnp"
        self.syslog("%IOS_LICENSE_IMAGE_APPLICATION-6-LICENSE_LEVEL: Module name = c2960xr_iplite Next "
                    "reboot level = iplite and License = No valid license found")
        self.syslog("%STACKMGR-4-SWITCH_ADDED: Switch 1 has been ADDED to the stack")
        self.syslog("%PNP-6-PNP_DISCOVERY_STARTED: PnP Discovery started")
        end = time.time() + self.pnp_delay
        n = 1
        while time.time() < end:
            self.sleep(min(0.8, max(0.0, end - time.time())))
            self.syslog(f"%PNP-3-PNP_DOMAIN_NAME_NOT_FOUND: Domain name not found ({n}/10) on (FastEthernet0)")
            n += 1
        self.dialog()

    def dialog(self) -> None:
        self.mode = "dialog"
        self.out_ios("\n\n         --- System Configuration Dialog ---\n\nEnable secret warning\n"
                     "----------------------------------\nIn order to access the device manager, an enable "
                     "secret is required\n----------------------------------\n\n")
        q = "Would you like to enter the initial configuration dialog? [yes/no]: "
        while True:
            self.emit(q)
            ans = self.readline(q, scroll=False).strip().lower()
            if ans in ("no", "n"):
                self.mode = "exec"
                self._reset_session()
                self.flash_inited = True
                self._syslog_later("%PNP-6-PNP_SAVING_TECH_SUMMARY: Saving PnP tech summary... Please wait.",
                                   0.05, 0.3)
                return
            if ans in ("yes", "y"):
                self.problems.append("entered the setup dialog")
                self.emit("\r\n")
                self.mode = "exec"
                return
            self.out_ios("% Please answer 'yes' or 'no'.\n")

    # ------------------------------------------------------------- flash model
    @staticmethod
    def norm(path: str) -> str:
        p = path.strip()
        if p.startswith("flash:"):
            p = p[6:]
        return p.strip("/")

    def exists(self, path: str) -> bool:
        p = self.norm(path)
        return p in self.files or p in self.dirs

    def free(self) -> int:
        return 122185728 - 18 * 1048576 - sum(len(b) for b in self.files.values())

    def listing(self, d: str) -> list[tuple[str, bool, int]]:
        out = []
        pre = d + "/" if d else ""
        for p, b in self.files.items():
            if p.startswith(pre) and "/" not in p[len(pre):]:
                out.append((p[len(pre):], False, len(b)))
        for p in self.dirs:
            if p.startswith(pre) and p != d and "/" not in p[len(pre):]:
                out.append((p[len(pre):], True, 512))
        return sorted(out)

    def remove(self, path: str, recursive: bool) -> bool:
        p = self.norm(path)
        if p in self.files:
            del self.files[p]
            return True
        if p in self.dirs and recursive:
            for f in [f for f in self.files if f.startswith(p + "/")]:
                del self.files[f]
            for d in [d for d in self.dirs if d == p or d.startswith(p + "/")]:
                self.dirs.discard(d)
            return True
        return False

    def add_file(self, path: str, data: bytes) -> None:
        p = self.norm(path)
        self.files[p] = data
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            self.dirs.add("/".join(parts[:i]))

    def tftp_read(self, url: str) -> bytes | None:
        m = re.match(r"tftp://[^/]+/(.+)$", url)
        if not m:
            return None
        local = os.path.join(self.tftp_root, m.group(1))
        if ".." in m.group(1).split("/") or not os.path.isfile(local):
            return None
        with open(local, "rb") as f:
            return f.read()

    # ------------------------------------------------------------ boot loader
    def loader_cmd(self, line: str) -> None:
        self.commands.append(f"switch: {line}")
        self.busy()
        if not line:
            self.out_loader("\n")
            return
        words = line.split()
        cmd = words[0]
        if cmd == "flash_init":
            self.flash_init_text()
            self.flash_inited = True
        elif cmd == "version":
            self.out_loader(f"C6800IA Boot Loader (C6800IA-HBOOT-M) Version {self.loader_version}, RELEASE "
                            "SOFTWARE (fc1)\nCompiled Fri 30-May-14 09:12 by abhakat\n\n")
        elif cmd == "dir":
            if not self.flash_inited:
                self.out_loader("unable to stat flash:/: flash not initialized\n\n")
                return
            rows = [f"   {i + 2:2d}  {'d' if isdir else '-'}rwx  {size:<8d}  <date>               {name}"
                    for i, (name, isdir, size) in enumerate(self.listing(""))]
            self.out_loader("Directory of flash:/\n\n" + "\n".join(rows) +
                            f"\n\n{self.free() // 1024}K bytes available (18531K bytes used)\n\n")
        elif cmd == "set":
            if len(words) >= 3:
                self.vars[words[1]] = " ".join(words[2:])
                if words[1] == "BOOT":
                    self.boot_var = words[2]
            else:
                self.out_loader("\n".join(f"{k}={v}" for k, v in self.vars.items()) + "\n")
            self.out_loader("\n")
        elif cmd == "ping" and len(words) == 2:
            if "IP_ADDR" in self.vars:
                self.out_loader(f"ping {words[1]} with 32 bytes of data ...\nHost {words[1]} is alive.\n\n")
            else:
                self.out_loader(f"ping {words[1]} with 32 bytes of data ...\nHost {words[1]} is not responding.\n\n")
        elif cmd == "copy" and len(words) == 3:
            data = self.tftp_read(words[1]) if "IP_ADDR" in self.vars else None
            if data is None:
                self.out_loader(f"tftp: unable to read {words[1]}\n\n")
                return
            for _ in range(40):
                self.emit("." * 10)
                self.sleep(0.05 * self.scale)
            self.add_file(words[2], data)
            self.out_loader(f"\nFile \"{words[1]}\" successfully copied to \"{words[2]}\"\n\n")
        elif cmd == "delete" and len(words) == 2:
            self.out_loader(f"Are you sure you want to delete \"{words[1]}\" (y/n)?")
            ans = self.readline("", scroll=False)
            if ans.strip().lower().startswith("y"):
                self.remove(words[1], False)
                self.out_loader(f"File \"{words[1]}\" deleted\n\n")
        elif cmd == "boot":
            self.out_ios("\n")
            if len(words) > 1:
                self.boot_image(words[1])
            else:
                self.autoboot()
        else:
            self.out_loader(f"unknown cmd: {cmd}\n\n")

    # -------------------------------------------------------------------- IOS
    def page(self, text: str) -> None:
        lines = text.split("\n")
        if text.endswith("\n"):
            lines = lines[:-1]
        if self.term_len == 0 or len(lines) < self.term_len:
            self.out_ios("\n".join(lines) + "\n" if lines else "")
            return
        i, step = 0, self.term_len - 1
        while i < len(lines):
            chunk = lines[i:i + step]
            self.out_ios("\n".join(chunk) + "\n")
            i += len(chunk)
            if i >= len(lines):
                break
            self.emit(" --More-- ")
            ch = self.getch()
            self.emit("\b" * 9 + " " * 8 + "\b" * 9)
            if ch == "q":
                return
            step = 1 if ch == "\r" else self.term_len - 1

    def invalid(self, line: str) -> None:
        self.out_ios("          ^\n% Invalid input detected at '^' marker.\n\n")
        self.problems.append(f"invalid input: {line!r} at {self.prompt()}")

    def busy(self) -> None:
        if self.cmd_delay:
            d = self.rng.uniform(0, self.cmd_delay) * (3 if self.rng.random() < 0.1 else 1)
            self.sleep(d)

    def ios_cmd(self, line: str) -> None:
        self.commands.append(f"{self.prompt()}{line}")
        self.busy()
        if not line:
            return
        filt = None
        m = re.match(r"(.*?) \| include (.+)$", line)
        if m:
            line, filt = m.group(1).strip(), m.group(2)
        if self.cfg:
            self.config_cmd(line)
            return
        out = self.exec_cmd(line)
        if out is None:
            return
        if filt is not None:
            out = "".join(l + "\n" for l in out.split("\n") if re.search(filt, l))
        self.page(out)

    def config_cmd(self, line: str) -> None:
        self.config_modified = True
        w = line.split()
        if line == "end":
            self.cfg = ""
            self._syslog_later("%SYS-5-CONFIG_I: Configured from console by console", 0.1, 0.8)
        elif line == "exit":
            self.cfg = "" if self.cfg == "config" else "config"
        elif w[0] == "interface":
            self.cfg, self.cfg_if = "config-if", " ".join(w[1:]).lower()
        elif line == "line con 0":
            self.cfg = "config-line"
        elif w[0] == "vlan":
            self.cfg = "config-vlan"
        elif line == "no logging console":
            self.logging = False
        elif line == "logging console":
            self.logging = True
        elif w[0] == "boot" and len(w) == 3 and w[1] == "system":
            self.boot_var = w[2]
        elif w[:2] == ["enable", "secret"]:
            self.enable_secret = w[-1]
        elif line == "file prompt quiet":
            self.file_prompt_quiet = True
        elif line == "file prompt alert":
            self.file_prompt_quiet = False
        elif w[:2] == ["ip", "address"] and self.cfg_if.startswith("fastethernet0"):
            self.fa0_ip = True
        elif line == "ip http server":
            self.http = True
        elif w[0] in ("no", "ip", "username", "exec-timeout", "name", "switchport", "shutdown"):
            pass
        else:
            self.invalid(line)

    def exec_cmd(self, line: str) -> str | None:
        w = line.split()
        if line == "enable":
            if self.enable_secret:
                for _ in range(3):
                    self.emit("Password: ")
                    if self.readline("", echo=False) == self.enable_secret:
                        self.priv = True
                        return None
                self.out_ios("% Bad secrets\n\n")
                return None
            self.priv = True
            return None
        if line == "disable":
            self.priv = False
            return None
        if w[0] == "terminal" and len(w) == 3:
            setattr(self, "term_len" if w[1] == "length" else "term_width", int(w[2]))
            return None
        if w[0] == "show":
            return self.show(" ".join(w[1:]))
        if w[0] == "ping" and len(w) == 2:
            ok = self.fa0_ip
            self.out_ios(f"Type escape sequence to abort.\nSending 5, 100-byte ICMP Echos to {w[1]}, timeout "
                         f"is 2 seconds:\n")
            self.sleep(0.5)
            return ("!!!!!\nSuccess rate is 100 percent (5/5), round-trip min/avg/max = 1/1/4 ms\n" if ok else
                    ".....\nSuccess rate is 0 percent (0/5)\n")
        if not self.priv:
            if len(w) == 1:
                return self.unknown_word(line)
            self.invalid(line)
            return None
        # ---- privileged commands
        if line == "configure terminal":
            self.cfg = "config"
            return "Enter configuration commands, one per line.  End with CNTL/Z.\n"
        if line == "pnpa service discovery stop":
            self.sleep(0.3)
            self._syslog_later("%PNP-6-PNP_DISCOVERY_STOPPED: PnP Discovery stopped (Config Wizard)", 0.2, 1.0)
            return None
        if w[0] == "dir":
            return self.ios_dir(w[1] if len(w) > 1 else "flash:")
        if w[:2] == ["verify", "/md5"] and len(w) == 3:
            p = self.norm(w[2])
            if p not in self.files:
                return f"%Error opening {w[2]} (No such file or directory)\n"
            self.emit("." * 60)
            self.sleep(0.5 * self.scale)
            return f"\nverify /md5 ({w[2]}) = {_md5(self.files[p])}\n\n"
        if w[0] == "more" and len(w) == 2:
            p = self.norm(w[1])
            if p not in self.files:
                return f"%Error opening {w[1]} (No such file or directory)\n"
            return self.files[p].decode("latin-1")
        if w[0] == "delete":
            target = w[-1]
            if "/force" not in w:
                self.problems.append(f"delete without /force: {line}")
            if not self.remove(target, "/recursive" in w):
                return f"%Error deleting {target} (No such file or directory)\n"
            return None
        if w[0] == "mkdir" and len(w) == 2:
            d = self.norm(w[1])
            self.emit(f"Create directory filename [{d}]? ")
            self.readline("")
            self.dirs.add(d)
            return f"Created dir flash:/{d}\n"
        if line == "write erase":
            self.emit("Erasing the nvram filesystem will remove all configuration files! Continue? [confirm]")
            ch = self.getch()
            self.emit("\r\n")
            if ch not in "\ry":
                return None
            self.sleep(0.3)
            return "[OK]\nErase of nvram: complete\n"
        if line == "write memory":
            self.config_modified = False
            return "Building configuration...\n[OK]\n"
        if w[0] == "reload":
            return self.reload()
        if w[0] == "copy" and len(w) == 3:
            return self.copy(w[1], w[2])
        if w[:2] == ["archive", "download-sw"]:
            return self.download_sw(w)
        if w[:3] == ["archive", "tar", "/create"] and len(w) == 5:
            return self.tar_create(w[3], w[4])
        if w[:3] == ["archive", "tar", "/xtract"] and len(w) == 5:
            return self.tar_xtract(w[3], w[4])
        if len(w) == 1:
            return self.unknown_word(line)
        self.invalid(line)
        return None

    def unknown_word(self, word: str) -> str:
        self.problems.append(f"unknown command {word!r} looked up as a host name")
        self.out_ios(f"Translating \"{word}\"...domain server (255.255.255.255)\n")
        self.sleep(2.0)
        return "% Unknown command or computer name, or unable to find computer address\n"

    def show(self, what: str) -> str:
        if what == "version":
            sw = "C6800IA" if self.software == "ia" else "C2960X"
            ver = "15.2(4t)E1" if self.software == "ia" else "15.2(7)E14"
            return (f"Cisco IOS Software, {sw} Software ({sw}-UNIVERSALK9-M), Version {ver}, RELEASE SOFTWARE (fc6)\n"
                    "Technical Support: http://www.cisco.com/techsupport\nCopyright (c) 1986-2026 by Cisco Systems, Inc.\n"
                    "Compiled Mon 23-Feb-26 02:54 by mcpre\n\nROM: Bootstrap program is C2960X boot loader\n"
                    f"BOOTLDR: C2960X Boot Loader (C2960X-HBOOT-M) Version {self.loader_version}, RELEASE SOFTWARE (fc2)\n\n"
                    "Switch uptime is 6 minutes\nSystem returned to ROM by power-on\n"
                    f"System image file is \"{self.image}\"\nLast reload reason: Unknown reason\n\n\n\n"
                    "This product contains cryptographic features and is subject to United\n"
                    "States and local country laws governing import, export, transfer and\n"
                    "use. Delivery of Cisco cryptographic products does not imply\n"
                    "third-party authority to import, export, distribute or use encryption.\n"
                    "Importers, exporters, distributors and users are responsible for\n"
                    "compliance with U.S. and local country laws. By using this product you\n"
                    "agree to comply with applicable laws and regulations. If you are unable\n"
                    "to comply with U.S. and local laws, return this product immediately.\n\n"
                    "cisco C6800IA-48FPDR (APM86XXX) processor (revision D0) with 524288K bytes of memory.\n"
                    f"Processor board ID {SERIAL}\nLast reset from power-on\n1 Virtual Ethernet interface\n"
                    "1 FastEthernet interface\n50 Gigabit Ethernet interfaces\n4 Ten Gigabit Ethernet interfaces\n"
                    "The password-recovery mechanism is enabled.\n\n"
                    "512K bytes of flash-simulated non-volatile configuration memory.\n"
                    f"Base ethernet MAC Address       : {MAC.upper()}\nMotherboard assembly number     : 73-00000-00\n"
                    "Model revision number           : D0\nModel number                    : C6800IA-48FPDR\n"
                    f"System serial number            : {SERIAL}\nVersion ID                      : V03\n\n"
                    "Switch Ports Model                     SW Version            SW Image\n"
                    "------ ----- -----                     ----------            ----------\n"
                    f"*    1 54    C6800IA-48FPDR            {ver:21s} {sw}-UNIVERSALK9-M\n\n\n"
                    "Configuration register is 0xF\n\n")
        if what == "boot":
            return (f"BOOT path-list      : {self.boot_var}\nConfig file         : flash:/config.text\n"
                    "Private Config file : flash:/private-config.text\nEnable Break        : yes\n"
                    "Manual Boot         : no\n")
        if what == "post":
            return "".join(f"POST: {t} : End, Status Passed\n" for t in
                           ("MA BIST", "TCAM BIST", "Thermal Tests", "PortASIC Port Loopback Tests"))
        if what in ("env all", "environment all"):
            return ("FAN PS-1 is OK\nFAN PS-2 is NOT PRESENT\nSYSTEM TEMPERATURE is OK\n"
                    "SW  PID                 Serial#     Status           Sys Pwr  PoE Pwr  Watts\n"
                    "--  ------------------  ----------  ---------------  -------  -------  -----\n"
                    f" {self.member}A  PWR-C2-1025WAC      DCB0000T3ST  OK              Good     Good     250/775\n"
                    f" {self.member}B  PWR-C2-1025WAC      DCB0000T3SU  No Input Power  Bad      Bad      250/775\n")
        if what == "power inline":
            return ("Module   Available     Used     Remaining\n          (Watts)     (Watts)    (Watts)\n"
                    f"------   ---------   --------   ---------\n{self.member}           740.0       15.4       724.6\n")
        if what == "interfaces status":
            n = self.member
            rows = [f"Gi{n}/0/{i:<3d}                     notconnect   1            auto   auto 10/100/1000BaseTX"
                    for i in range(1, 49)]
            rows += [f"Te{n}/0/{i:<3d}                     notconnect   1            full    10G Not Present"
                     for i in range(1, 3)]
            return "Port      Name               Status       Vlan       Duplex  Speed Type\n" + "\n".join(rows) + "\n"
        if what == "inventory":
            return (f'NAME: "{self.member}", DESCR: "C6800IA-48FPDR"\nPID: C6800IA-48FPDR    , VID: V03  , SN: {SERIAL}\n\n')
        if what == "license":
            return "Index 1 Feature: iplite\n\tPeriod left: 0  minute  0  second\n"
        self.invalid("show " + what)
        return ""

    def ios_dir(self, arg: str) -> str:
        d = self.norm(arg)
        if d and d not in self.dirs:
            return f"%Error opening {arg} (No such file or directory)\n"
        rows = [f"   {i + 2:2d}  {'d' if isdir else '-'}rwx  {size:10d}   Dec 3 2026 10:00:00 +00:00  {name}"
                for i, (name, isdir, size) in enumerate(self.listing(d))]
        return (f"Directory of flash:/{d + '/' if d else ''}\n\n" + "\n".join(rows) +
                f"\n\n122185728 bytes total ({self.free()} bytes free)\n")

    def reload(self) -> str | None:
        if self.config_modified:
            q = "System configuration has been modified. Save? [yes/no]: "
            self.emit(q)
            if self.readline(q).strip().lower() not in ("no", "yes"):
                self.problems.append("bad answer to Save?")
        self.emit("Proceed with reload? [confirm]")
        ch = self.getch()
        if ch != "\r":
            self.emit("\r\n")
            return None
        self.emit("\r\n")
        if self.logging:
            self.syslog("%SYS-5-RELOAD: Reload requested by console. Reload Reason: Reload command.")
        self.mode = "booting"
        self.flush_input()
        self.post()
        self.autoboot()
        return None

    def copy(self, src: str, dst: str) -> str:
        if not self.file_prompt_quiet:
            q = f"Destination filename [{os.path.basename(self.norm(dst))}]? "
            self.emit(q)
            self.readline(q)
        data = self.tftp_read(src)
        name = re.sub(r"^tftp://[^/]+/", "", src)
        self.out_ios(f"Accessing {src}...\n")
        if data is None or not self.fa0_ip:
            return f"%Error opening {src} (Timed out)\n"
        self.add_file(dst, data)
        return (f"Loading {name} from 10.0.0.1 (via FastEthernet0): !\n[OK - {len(data)} bytes]\n\n"
                f"{len(data)} bytes copied in 0.444 secs ({len(data) * 2} bytes/sec)\n")

    def download_sw(self, w: list[str]) -> str:
        url = w[-1]
        data = self.tftp_read(url)
        if data is None or not self.fa0_ip:
            return f"%Error opening {url} (Timed out)\n"
        self.out_ios(f"Loading {url[url.rindex('/') + 1:]} from 10.0.0.1 (via FastEthernet0): ")
        for _ in range(30):
            self.emit("!")
            self.sleep(0.03 * self.scale)
        self.out_ios(f"\n[OK - {len(data)} bytes]\n\nLoading ...: !!!!!!!!!!!!!\nexamining image...\n")
        tf = tarfile.open(fileobj=io.BytesIO(data))
        image_dir = ""
        out = []
        for m in tf.getmembers():
            if m.isfile() and "/" in m.name and m.name.endswith(".bin"):
                image_dir = m.name.split("/")[0]
        self.out_ios(f"\nExtracting images from archive into flash...\n{image_dir}/ (directory)\n")
        self.sleep(2.0 * self.scale)                 # the long silence while the image is written
        for m in tf.getmembers():
            if not m.isfile() or not m.name.startswith(image_dir + "/"):
                continue
            if "/imageonly" in w and "/html/" in m.name:
                continue
            f = tf.extractfile(m)
            self.add_file(m.name, f.read() if f else b"")
            out.append(f"extracting {m.name} ({m.size} bytes)")
        self.page("\n".join(out) + "\n")
        self.boot_var = f"flash:/{image_dir}/{image_dir}.bin"
        return (f"\nInstalling (renaming): `flash:update/{image_dir}' ->\n"
                f"                                       `flash:/{image_dir}'\n\n"
                f"New software image installed in flash:/{image_dir}\n\nAll software images installed.\n")

    def tar_create(self, url: str, src: str) -> str:
        d = self.norm(src)
        name = re.sub(r"^tftp://[^/]+/", "", url)
        if d not in self.dirs:
            return f"%Error opening flash:{d} (No such file or directory)\n"
        if not self.upload_dir or not self.fa0_ip:
            return f"%Error opening {url} (Timed out)\n"
        buf = io.BytesIO()
        lines = ["!!"]
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for p in sorted(self.dirs):
                if p.startswith(d + "/"):
                    ti = tarfile.TarInfo(p[len(d) + 1:])
                    ti.type = tarfile.DIRTYPE
                    tf.addfile(ti)
                    lines.append(f"archiving {ti.name} (directory)")
            for p, b in sorted(self.files.items()):
                if p.startswith(d + "/"):
                    ti = tarfile.TarInfo(p[len(d) + 1:])
                    ti.size = len(b)
                    tf.addfile(ti, io.BytesIO(b))
                    lines.append(f"archiving {ti.name} ({len(b)} bytes)!!!!")
        self.sleep(0.5 * self.scale)
        with open(os.path.join(self.upload_dir, name), "wb") as f:
            f.write(buf.getvalue())
        return "\n".join(lines) + "\n"

    def tar_xtract(self, url: str, dst: str) -> str:
        data = self.tftp_read(url)
        if data is None or not self.fa0_ip:
            return f"%Error opening {url} (Timed out)\n"
        d = self.norm(dst)
        lines = []
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            for m in tf.getmembers():
                if m.isdir():
                    self.dirs.add(f"{d}/{m.name}")
                elif m.isfile():
                    f = tf.extractfile(m)
                    self.add_file(f"{d}/{m.name}", f.read() if f else b"")
                    lines.append(f"extracting {m.name} ({m.size} bytes)")
        self.sleep(0.5 * self.scale)
        return f"Loading {url} from 10.0.0.1 (via FastEthernet0): !\n" + "\n".join(lines) + f"\n[OK - {len(data)} bytes]\n"


def make_firmware(folder: str, seed: int = 2) -> str:
    """Write a small fake c2960x-universalk9-tar.152-7.E14.tar (same layout as Cisco's) and
    return its path. The web UI files contain the code the model-name patch rewrites."""
    rng = random.Random(seed)
    base = "c2960x-universalk9-mz.152-7.E14"
    files = {
        "info": b"version_suffix: universalk9-152-7.E14\n",
        f"{base}/info": b"version_directory: c2960x-universalk9-mz.152-7.E14\n",
        f"{base}/{base}.bin": bytes(rng.getrandbits(8) for _ in range(64 * 1024)),
        f"{base}/html/app.js": b"var app = angular.module('app', []);\n",
        f"{base}/html/utils/services/commonServices.js":
            b"var x = versionInfo.ShowVersion.name.split('-')[2];\n",
        f"{base}/html/features/common/stackConf/switchService.js": b"var m = modelNumber.split('-')[1];\n",
        f"{base}/html/features/portsMonitor/portsMonitorController.js":
            b"var p = versionInfo.ShowVersion.name.split('-')[2];\n",
        f"{base}/html/day0/wizard/StepCtrls/step2Ctrl.js": b"if (modelNumber.split('-')[2]) {}\n",
    }
    path = os.path.join(folder, "c2960x-universalk9-tar.152-7.E14.tar")
    with tarfile.open(path, "w") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return path
