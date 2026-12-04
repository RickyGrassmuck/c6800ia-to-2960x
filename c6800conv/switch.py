"""Boot-loader and IOS commands, and parsers for their output."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .ui import UI
from .console import IOS_PROMPT, LOADER_PROMPT, Console, Result, Stream, run


class SwitchError(Exception):
    pass


# Anything typed onto the console that comes from a file or from the switch goes through these
# checks: a line break (or other control character) inside a name would end the command early and
# make the switch run whatever follows, with admin rights.
_CLI_NAME = re.compile(r"[A-Za-z0-9._-]+")
_CLI_PATH = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")


def cli_name(value: str, what: str) -> str:
    """Return value if it's a plain file/folder name (letters, digits, . _ -), else raise."""
    if not _CLI_NAME.fullmatch(value or "") or value in (".", ".."):
        raise SwitchError(f"refusing to use {what} {value!r} in a switch command: only letters, "
                          f"digits and . _ - are allowed")
    return value


def cli_path(value: str, what: str) -> str:
    """Like cli_name for a relative path with / separators (no '..' parts)."""
    if not _CLI_PATH.fullmatch(value or "") or any(p in (".", "..") for p in value.split("/")):
        raise SwitchError(f"refusing to use {what} {value!r} in a switch command: only a relative path "
                          f"of letters, digits and . _ - is allowed")
    return value


@dataclass
class FlashEntry:
    name: str
    is_dir: bool
    size: int


@dataclass
class Version:
    software: str = ""        # C2960X / C6800IA
    version: str = ""         # 15.2(7)E14
    image: str = ""           # flash:/c2960x-.../c2960x-...bin
    loader: str = ""          # 15.2(7r)E
    model: str = ""
    serial: str = ""
    mac: str = ""
    uptime: str = ""
    raw: str = ""


class Switch:
    def __init__(self, con: Console, ui: UI):
        self.con = con
        self.ui = ui

    # ------------------------------------------------------------ boot loader
    def loader(self, command: str, timeout: float = 60, answers=(), heartbeat=None) -> Result:
        return run(self.con, command, prompt=LOADER_PROMPT, answers=answers, timeout=timeout,
                   heartbeat=heartbeat)

    def loader_dir(self) -> tuple[dict[str, FlashEntry], int]:
        r = self.loader("dir flash:", timeout=60)
        entries = {}
        for line in r.output.split("\n"):
            m = re.match(r"\s*\d+\s+([-d])rwx\s+(\d+)\s+.*?\s(\S+)\s*$", line)
            if m:
                entries[m.group(3)] = FlashEntry(m.group(3), m.group(1) == "d", int(m.group(2)))
        m = re.search(r"(\d+)(K?) bytes available", r.output)
        free = int(m.group(1)) * (1024 if m and m.group(2) else 1) if m else -1
        return entries, free

    # -------------------------------------------------------------------- IOS
    def ios(self, command: str, timeout: float = 60, answers=(), check: bool = True,
            heartbeat=None) -> Result:
        r = run(self.con, command, prompt=IOS_PROMPT, answers=answers, timeout=timeout,
                heartbeat=heartbeat)
        if check and r.errors:
            raise SwitchError(f"'{command}' failed: {'; '.join(r.errors)}")
        return r

    def prompt(self) -> str:
        """Press Enter and return the prompt line (raises if there's no IOS prompt)."""
        r = run(self.con, "", prompt=IOS_PROMPT, timeout=15)
        return r.prompt

    def config(self, lines: list[str], check: bool = True) -> list[Result]:
        out = [self.ios("configure terminal")]
        try:
            for line in lines:
                out.append(self.ios(line, check=check))
        finally:
            self.ios("end", check=False)
        return out

    def show_version(self) -> Version:
        raw = self.ios("show version", timeout=60).output
        v = Version(raw=raw)
        m = re.search(r"Cisco IOS Software, (\S+) Software \(([^)]+)\), Version ([^,\s]+)", raw)
        if m:
            v.software, v.version = m.group(1), m.group(3)
        for attr, rx in (("image", r'System image file is "([^"]+)"'),
                         ("loader", r"BOOTLDR: .*?Version ([^,\s]+)"),
                         ("model", r"Model [Nn]umber\s*:\s*(\S+)"),
                         ("serial", r"System [Ss]erial [Nn]umber\s*:\s*(\S+)"),
                         ("mac", r"Base [Ee]thernet MAC [Aa]ddress\s*:\s*(\S+)"),
                         ("uptime", r"uptime is ([^\n]+)")):
            m = re.search(rx, raw)
            if m:
                setattr(v, attr, m.group(1).strip())
        return v

    def dir_flash(self, path: str = "flash:") -> tuple[dict[str, FlashEntry], int]:
        r = self.ios(f"dir {path}", timeout=60, check=False)
        if r.errors:
            return {}, -1
        entries = {}
        for line in r.output.split("\n"):
            m = re.match(r"\s*\d+\s+([-d])rwx\s+(\d+)\s+.*\s(\S+)\s*$", line)
            if m:
                entries[m.group(3)] = FlashEntry(m.group(3), m.group(1) == "d", int(m.group(2)))
        m = re.search(r"(\d+) bytes total \((\d+) bytes free\)", r.output)
        return entries, int(m.group(2)) if m else -1

    def boot_path(self) -> str:
        r = self.ios("show boot", check=False)
        m = re.search(r"BOOT path-list\s*:\s*(\S*)", r.output)
        return m.group(1) if m else ""

    def verify_md5(self, path: str, heartbeat=None) -> str | None:
        r = self.ios(f"verify /md5 {path}", timeout=600, check=False, heartbeat=heartbeat)
        m = re.search(r"verify /md5 \([^)]*\) = ([0-9a-f]{32})", r.output)
        return m.group(1) if m else None

    def file_contains(self, path: str, needle: str) -> bool:
        r = self.ios(f"more {path} | include {needle}", timeout=120, check=False)
        return needle in r.output and not r.errors

    def ping(self, ip: str) -> int:
        """Success rate (percent) of a 5-packet ping from the switch."""
        r = self.ios(f"ping {ip}", timeout=40, check=False)
        m = re.search(r"Success rate is (\d+) percent", r.output)
        return int(m.group(1)) if m else 0

    def mac_port(self, mac: str) -> str | None:
        """Port where a MAC address (aa:bb:cc:dd:ee:ff) was learned."""
        h = mac.lower().replace(":", "").replace("-", "")
        dotted = f"{h[0:4]}.{h[4:8]}.{h[8:12]}"
        r = self.ios(f"show mac address-table address {dotted}", check=False)
        m = re.search(rf"{re.escape(dotted)}\s+\S+\s+(\S+/\S+)", r.output)
        return m.group(1) if m else None

    def port_status(self, port: str) -> str:
        r = self.ios(f"show interfaces {port} status", check=False)
        for line in r.output.split("\n"):
            if line.startswith(port_short(port)):
                return " ".join(line.split()[-4:-1])     # e.g. "1 a-full a-1000"
        return ""

    def connected_ports(self) -> list[str]:
        r = self.ios("show interfaces status", check=False)
        return [l.split()[0] for l in r.output.split("\n")
                if re.match(r"(Gi|Te|Fa)\d", l) and " connected " in l]

    def poe_ports(self) -> dict[str, dict]:
        """Ports drawing PoE: {port: {'watts': .., 'device': .., 'class': ..}}."""
        r = self.ios("show power inline", check=False)
        out = {}
        for line in r.output.split("\n"):
            m = re.match(r"(Gi\S+)\s+\S+\s+on\s+([\d.]+)\s+(.*?)\s+(\S+)\s+([\d.]+)\s*$", line)
            if m:
                out[m.group(1)] = {"watts": float(m.group(2)), "device": m.group(3).strip(),
                                   "class": m.group(4), "max": float(m.group(5))}
        return out


def port_short(port: str) -> str:
    """GigabitEthernet1/0/1 -> Gi1/0/1 (show interfaces status uses short names)."""
    m = re.match(r"([A-Za-z]+)(\d.*)", port)
    if not m:
        return port
    prefix = {"gigabitethernet": "Gi", "tengigabitethernet": "Te", "fastethernet": "Fa"}.get(m.group(1).lower(),
                                                                                         m.group(1)[:2])
    return prefix + m.group(2)


def wake(con: Console, wait: float = 3.0, settle: float = 1.0, max_wait: float = 12.0) -> tuple[str, Stream]:
    """Press Enter and classify what's on the console:
    'loader', 'ios', 'dialog', 'press-return', 'busy' (output still streaming), 'silent'
    (nothing at all), 'unclear' (a few characters, then nothing: ask again).

    Waits at least `wait` seconds, and then until the output has paused for `settle` seconds
    (at most `max_wait`), so a short stall in the middle of a prompt isn't mistaken for a
    booting switch. Returns early once a prompt has been printed and the console is quiet."""
    s = Stream(con)
    con.send("\r")
    t0 = time.time()
    while True:
        time.sleep(0.3)
        s.update()
        elapsed, idle = time.time() - t0, con.idle_for()
        last = s.last_line()
        if elapsed >= 0.6 and idle >= 0.5 and s.received and (LOADER_PROMPT.match(last) or IOS_PROMPT.match(last)):
            break
        if elapsed >= wait and (idle >= settle or elapsed >= max_wait):
            break
    text = s.update()
    last = s.last_line()                  # ignores syslog messages that follow a prompt
    raw_last = text.rstrip("\n").rsplit("\n", 1)[-1].strip()   # the question may follow a syslog message
    if "initial configuration dialog" in text[-400:] and raw_last.endswith("[yes/no]:"):
        return "dialog", s
    if LOADER_PROMPT.match(last):
        return "loader", s
    if IOS_PROMPT.match(last):
        return "ios", s
    if "RETURN to get started" in text:
        return "press-return", s
    if not text.strip():
        return "silent", s
    if con.idle_for() < settle or len(text) > 40:
        return "busy", s
    return "unclear", s
