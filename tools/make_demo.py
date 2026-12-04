#!/usr/bin/env python3
"""Turn a finished session folder into a sped-up terminal recording (asciicast v2) for the README.

The script's own messages (script.log) and the switch's output (console.log) are merged back
into one screen: the `[sent to switch]` lines and a few well-known boot messages say where
each message belongs. Output scrolls fast, each section header is held for a moment, long
switch output keeps only its first and last lines, a wait shows only its last status line, and
progress dots are shortened. Serial numbers, MAC addresses, the PC's LAN addresses, the
console adapter's serial and the home folder are replaced before anything is written, and so are the
session folder's path, the PC's network interface names and its other NetworkManager profiles.

    python3 tools/make_demo.py SESSION_DIR demo.cast
    agg --theme monokai --font-size 14 --fps-cap 12 demo.cast docs/demo.gif     # github.com/asciinema/agg
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys

COLS, ROWS = 110, 32
MAX_LINES, HEAD, TAIL = 10, 4, 4       # switch output longer than MAX_LINES is shortened
MIN_FRAME = 0.25                        # seconds; see main()

# ---------------------------------------------------------------- scrubbing
MAC_COLON = re.compile(r"\b([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\b")
MAC_DOTTED = re.compile(r"\b([0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4})\b")
SERIAL = re.compile(r"\b([A-Z]{3}\d{4}[A-Z0-9]{3,4})\b")
IPV4 = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
ADAPTER = re.compile(r"(usb-FTDI_[A-Za-z0-9]+_USB_UART_)([A-Za-z0-9]+)")
NIC = re.compile(r"\b((?:en|wl|ww)(?:p\d+s\d+[a-z0-9]*|o\d+[a-z0-9]*|x[0-9a-f]{12}|s\d+[a-z0-9]*))\b")
NM_OTHERS = re.compile(r"(profiles can also use \S+: )[^.]*\.")


class Scrubber:
    def __init__(self, session: str = ""):
        self.macs: dict[str, str] = {}
        self.serials: dict[str, str] = {}
        self.nics: dict[str, str] = {}
        self.session = os.path.abspath(session) if session else ""

    def _nic(self, name: str) -> str:
        if name not in self.nics:
            self.nics[name] = ["enp1s0", "enx02005e000101", "enp2s0", "enp3s0"][min(len(self.nics), 3)]
        return self.nics[name]

    def _mac(self, hex12: str) -> str:
        h = hex12.lower()
        if h not in self.macs:
            self.macs[h] = f"02005e00{len(self.macs) + 1:04x}"
        return self.macs[h]

    def _serial(self, s: str) -> str:
        if s not in self.serials:
            self.serials[s] = f"{s[:3]}0000{len(self.serials) + 1:0{len(s) - 7}d}"[:len(s)]
        return self.serials[s]

    @staticmethod
    def _ip(m: re.Match) -> str:
        try:
            ip = ipaddress.ip_address(m.group(1))
        except ValueError:
            return m.group(0)
        keep = (ipaddress.ip_network("10.10.10.0/24"), ipaddress.ip_network("127.0.0.0/8"),
                ipaddress.ip_network("224.0.0.0/4"), ipaddress.ip_network("0.0.0.0/32"),
                ipaddress.ip_network("255.255.255.0/24"))
        if any(ip in n for n in keep):
            return m.group(0)
        return "192.168.1.10"

    def __call__(self, text: str) -> str:
        def colon(m):
            raw = m.group(1)
            f = self._mac(raw.replace(":", ""))
            out = ":".join(f[i:i + 2] for i in range(0, 12, 2))
            return out.upper() if raw.isupper() else out

        def dotted(m):
            f = self._mac(m.group(1).replace(".", ""))
            return f"{f[0:4]}.{f[4:8]}.{f[8:12]}"
        text = MAC_COLON.sub(colon, text)
        text = MAC_DOTTED.sub(dotted, text)
        text = SERIAL.sub(lambda m: self._serial(m.group(1)), text)
        text = IPV4.sub(self._ip, text)
        text = ADAPTER.sub(lambda m: m.group(1) + "A1B2C3D4", text)
        text = NIC.sub(lambda m: self._nic(m.group(1)), text)
        text = NM_OTHERS.sub(lambda m: m.group(1) + "Wired connection 1.", text)
        if self.session:                                  # the session folder: a neutral name
            text = text.replace(self.session, "~/c6800-session")
            text = text.replace(os.path.dirname(self.session) + "/", "~/")
        text = re.sub(r"/home/[^/\s]+", "~", text)
        return text


# ------------------------------------------------------------ script.log
STEP_BAR = re.compile(r"^={20,}$")
DANGER_BAR = re.compile(r"^#{40,}$")
BEAT = re.compile(r"^   \[\d\d:\d\d:\d\d\] ")
PROMPT = re.compile(r"(\[Y/n\]|\[y/N\])\s*\S*\s*$|(?i:press enter)|^Choice( \[\d+\])?:")

# messages that belong right after something the switch printed (no command was typed then)
ANCHORS = [
    (re.compile(r"^>> IOS \S+ \S+ is starting"), re.compile(r"Cisco IOS Software, [^\n]*\n")),
    (re.compile(r"^RELEASE the MODE"), re.compile(r"USB Console INIT")),
    (re.compile(r"^OK Boot loader prompt reached"), re.compile(r"switch: ")),
    (re.compile(r"^Upgrading the BOOT LOADER"), re.compile(r"Upgrading Boot Loader[^\n]*\n")),
    (re.compile(r"^>> Boot loader upgrade finished"), re.compile(r"will now restart[^\n]*\n")),
    (re.compile(r"^Programming PoE/PHY microcode"), re.compile(r"Programming device[^\n]*")),
    (re.compile(r"^OK Microcode programming complete"), re.compile(r"Microcode programming complete\.[^\n]*\n")),
    (re.compile(r"^OK IOS has finished starting"), re.compile(r"Press RETURN to get started[^\n]*\n")),
    (re.compile(r"^>> Declining the initial configuration dialog"), re.compile(r"\[yes/no\]: ")),
]


def parse_script_log(path: str) -> list[tuple[str, object]]:
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().split("\n")
    items: list[tuple[str, object]] = []
    i = 0
    while i < len(lines):
        l = lines[i]
        if l.startswith("===== session start") or l.startswith("** [message"):
            i += 1
        elif l.startswith("[sent to switch] "):
            items.append(("send", l[len("[sent to switch] "):]))
            i += 1
        elif l.startswith("$ "):                     # a command run on the PC: log only
            i += 1
            while i < len(lines) and lines[i].startswith("  ") and not BEAT.match(lines[i]):
                i += 1
        elif STEP_BAR.match(l) and i + 2 < len(lines) and STEP_BAR.match(lines[i + 2]):
            items.append(("step", lines[i + 1].strip()))
            i += 3
        elif DANGER_BAR.match(l) and i + 2 < len(lines) and DANGER_BAR.match(lines[i + 2]):
            items.append(("danger", lines[i + 1].strip()))
            i += 3
        elif l.startswith(">>> "):
            block = [l]
            i += 1
            while i < len(lines) and re.match(r"^    \d+\. ", lines[i]):
                block.append(lines[i])
                i += 1
            items.append(("instruct", block))
        elif BEAT.match(l):
            items.append(("beat", l))
            i += 1
        elif PROMPT.search(l):
            items.append(("prompt", l))
            i += 1
        elif not l.strip():
            i += 1
        else:
            items.append(("msg", l))
            i += 1
    return items


# --------------------------------------------------------------- rendering
UNSAFE = {c: None for c in [*range(0x00, 0x08), *range(0x0b, 0x20), 0x7f, *range(0x80, 0xa0)]}


class Cast:
    def __init__(self, scrub: Scrubber):
        self.t = 0.0
        self.events: list[tuple[float, str]] = []
        self.scrub = scrub
        self.midline = False

    def out(self, text: str, delay: float = 0.0) -> None:
        self.t += delay
        text = self.scrub(text).replace("\n", "\r\n")
        self.events.append((round(self.t, 3), text))

    def console(self, raw: str) -> None:
        text = raw.translate(UNSAFE)
        if not text:
            return
        text = re.sub(r"([.@!])\1{80,}", lambda m: m.group(1) * 60 + " ... " + m.group(1) * 10, text)
        lines = [l if len(l) <= 240 else l[:200] + " ... " + l[-20:] for l in text.split("\n")]
        text = "\n".join(lines)
        if len(lines) > MAX_LINES:                     # long output: keep the start and the end
            cut = len(lines) - HEAD - TAIL
            text = "\n".join(lines[:HEAD] + [f"  \u22ee {cut} lines"] + lines[-TAIL:])
        for i in range(0, len(text), 400):           # fast scroll
            self.out("\x1b[2m" + text[i:i + 400] + "\x1b[0m", 0.03)
        self.midline = not text.endswith("\n")

    def line(self, text: str, delay: float, hold: float = 0.0) -> None:
        pre = "\n" if self.midline else ""
        self.midline = False
        self.out(pre + text + "\n", delay)
        self.t += hold


def color(code: str, s: str) -> str:
    return f"\x1b[{code}m{s}\x1b[0m"


def render_msg(cast: Cast, kind: str, v) -> None:
    if kind == "step":
        bar = "=" * max(20, len(v) + 4)
        cast.line(color("1;36", f"\n{bar}\n  {v}\n{bar}"), 0.2, hold=1.5)
    elif kind == "danger":
        bar = "#" * 72
        cast.line(color("1;41;97", f"\n{bar}\n  {v}\n{bar}"), 0.2, hold=1.2)
    elif kind == "instruct":
        lines = [color("1;33", "\n" + v[0])]
        for l in v[1:]:
            num, rest = l.split(". ", 1)
            lines.append(color("33", num + ". ") + rest)
        cast.line("\n".join(lines), 0.2, hold=1.5)
    elif kind == "beat":
        cast.line(color("34", v[:14]) + v[14:], 0.25)
    elif kind == "prompt":
        cast.line(color("1;33", v), 0.3, hold=0.5)
    else:
        for pre, code in (("OK ", "32"), ("!! ", "33"), ("XX ", "1;31"), (">> ", "36"), ("** ", "35")):
            if v.startswith(pre):
                cast.line(color(code, pre) + v[len(pre):], 0.15 if pre == ">> " else 0.3)
                return
        cast.line(v, 0.15)


def build(session: str) -> Cast:
    items = parse_script_log(os.path.join(session, "script.log"))
    with open(os.path.join(session, "console.log"), "rb") as f:
        con = f.read().decode("latin-1")
    cast = Cast(Scrubber(session))
    cp = 0
    pending: list[tuple[str, object]] = []

    def flush_console(upto: int, beats: list[tuple[str, object]]) -> None:
        """Console text up to `upto`, with waiting messages spread through it (they were printed
        while it was arriving)."""
        nonlocal cp
        chunk = con[cp:upto]
        beats = beats[-1:]                 # a wait shows only its last status line
        if beats and len(chunk) > 200:
            step = len(chunk) // (len(beats) + 1)
            pos = 0
            for n, b in enumerate(beats, 1):
                cut = chunk.find("\n", step * n)
                cut = step * n if cut < 0 or cut > step * n + 300 else cut + 1
                cast.console(chunk[pos:cut])
                render_msg(cast, *b)
                pos = cut
            cast.console(chunk[pos:])
        else:
            cast.console(chunk)
            for b in beats:
                render_msg(cast, *b)
        cp = max(cp, upto)

    for kind, v in items:
        if kind == "send":
            cmd = str(v).strip()
            pos = -1
            for n in (16, 10, 6, 3):
                if len(cmd) >= 1:
                    pos = con.find(cmd[:n], cp)
                    if pos >= 0 and pos - cp < 200000:
                        break
            if pos < 0:
                pos = cp
            beats = [p for p in pending if p[0] == "beat"]
            rest = [p for p in pending if p[0] != "beat"]
            flush_console(pos, beats)
            for p in rest:
                render_msg(cast, *p)
            pending = []
            continue
        anchor = None
        for msg_rx, con_rx in ANCHORS:
            text = v if isinstance(v, str) else ""
            if msg_rx.search(text):
                anchor = con_rx
                break
        if anchor is not None:
            m = anchor.search(con, cp)
            if m:
                beats = [p for p in pending if p[0] == "beat"]
                for p in pending:
                    if p[0] != "beat":
                        render_msg(cast, *p)
                pending = []
                flush_console(m.end(), beats)
            render_msg(cast, kind, v)
            continue
        if kind in ("step", "prompt", "instruct", "danger") and not pending:
            render_msg(cast, kind, v)
        else:
            pending.append((kind, v))
    flush_console(len(con), [p for p in pending if p[0] == "beat"])
    for p in pending:
        if p[0] != "beat":
            render_msg(cast, *p)
    cast.t += 3.0
    cast.out("", 0)
    return cast


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("session", help="session folder (with script.log and console.log)")
    ap.add_argument("output", help="asciicast file to write")
    a = ap.parse_args()
    cast = build(a.session)
    # events closer together than MIN_FRAME become one frame: fast scrolling then shows as a few
    # jumps instead of dozens of full-screen GIF frames (most of the file size)
    events: list[tuple[float, str]] = []
    for t, text in cast.events:
        if events and t - events[-1][0] < MIN_FRAME:
            events[-1] = (events[-1][0], events[-1][1] + text)
        else:
            events.append((t, text))
    with open(a.output, "w", encoding="utf-8") as f:
        f.write(json.dumps({"version": 2, "width": COLS, "height": ROWS,
                            "title": "c6800-convert: C6800IA-48FPDR -> Catalyst 2960-X",
                            "env": {"TERM": "xterm-256color"}}) + "\n")
        for t, text in events:
            f.write(json.dumps([t, "o", text]) + "\n")
    print(f"{a.output}: {len(events)} frames, {cast.t:.0f} s; replaced {len(cast.scrub.macs)} MAC "
          f"and {len(cast.scrub.serials)} serial numbers", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
