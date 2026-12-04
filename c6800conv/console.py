"""Serial console driver (stdlib only: termios, no pyserial).

* A reader thread collects everything the switch prints into an in-memory buffer,
  writes it to a raw log file and mirrors it to the terminal (secrets masked).
* `Stream` objects search that output with regexes from a starting point, answering
  pagers (` -- MORE --` in the boot loader, `--More--` in IOS) automatically.
* `run()` sends one command and waits for the next prompt, answering interactive
  questions (`[confirm]`, `[yes/no]`, ...) on the way.

Commands are typed in 16-byte chunks 50 ms apart: pasting long lines at full speed
into the 9600-baud console truncated them.
"""
from __future__ import annotations

import errno
import fcntl
import os
import re
import select
import termios
import threading
import time
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, Iterable

# Prompts -------------------------------------------------------------------------
IOS_PROMPT = re.compile(r"^([A-Za-z0-9_.-]+)(\([a-z0-9-]+\))?([>#]) ?$")
LOADER_PROMPT = re.compile(r"^switch: ?$")
ANY_PROMPT = re.compile(IOS_PROMPT.pattern + "|" + LOADER_PROMPT.pattern)
PAGER_TAIL = re.compile(r"(?:-- ?MORE ?--|--More--) *$")
IOS_ERROR = re.compile(r"(?m)^% (?:Invalid input|Incomplete command|Ambiguous command|Unknown command|"
                       r"Bad (?:IP )?address|Please answer)|^%Error|^% ?ERROR|^ERROR:")
# Syslog messages IOS prints on the console whenever something happens ("logging console" is on
# until session_setup turns it off). Each starts on a new line but is NOT followed by one, so it can
# land right after a prompt or in the middle of a command being echoed, e.g.
#   "Switch#\r\nMar  1 00:12:34.567: %SYS-5-CONFIG_I: Configured from console by console"
#   "*Mar  1 00:00:34.141: Read env variable - LICENSE_BOOT_LEVEL = "
SYSLOG_LINE = re.compile(
    r"\n(?:\d+: )?[*.]?(?:[A-Z][a-z]{2} +\d+ \d\d:\d\d:\d\d(?:\.\d+)?(?: [A-Z]{2,5})?: "
    r"(?:%[A-Z0-9_]+-\d-[A-Z0-9_]+: )?|%[A-Z0-9_]+-\d-[A-Z0-9_]+: )[^\n]*")


class ConsoleError(Exception):
    pass


class ConsoleTimeout(ConsoleError):
    def __init__(self, what: str, text: str):
        super().__init__(f"timed out waiting for {what}")
        self.text = text


class PortBusy(ConsoleError):
    pass


def clean_append(prev: str, raw: str) -> str:
    """Append raw console text to already-cleaned text: apply backspaces, drop CR and
    other control characters."""
    keep = 512  # a backspace can only reach back into the recent tail
    base, tail = prev[:-keep], list(prev[-keep:])
    for ch in raw:
        if ch == "\b":
            if tail and tail[-1] != "\n":
                tail.pop()
        elif ch == "\n" or ch == "\t" or ch >= " ":
            tail.append(ch)
    return base + "".join(tail)


def strip_syslog(text: str, host: str = "Switch") -> str:
    """Cleaned console text without syslog message lines (to find prompts and parse output).
    Output that follows a message lands on the same line, so a prompt printed right after one
    ends up at the end of it ("...changed state to upSwitch#"): that prompt is kept."""
    tail = re.compile(re.escape(host) + r"(?:\([a-z0-9-]+\))?[>#] ?$")

    def drop(m: re.Match) -> str:
        p = tail.search(m.group(0))
        return "\n" + p.group(0) if p else ""
    return SYSLOG_LINE.sub(drop, text)


def last_line(text: str, host: str = "Switch") -> str:
    """The last line of cleaned console text, ignoring syslog messages."""
    return strip_syslog(text, host).rstrip("\n").rsplit("\n", 1)[-1].strip()


def other_openers(path: str) -> list[str]:
    """Best effort: our own processes (e.g. picocom, screen) that hold the tty open."""
    real = os.path.realpath(path)
    found = []
    me = os.getpid()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == me:
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                if os.readlink(f"{fd_dir}/{fd}") == real:
                    with open(f"/proc/{pid}/comm") as f:
                        found.append(f"{f.read().strip()} (pid {pid})")
                    break
        except OSError:
            continue
    return found


class Console:
    def __init__(self, path: str, raw_log: str, mirror: Callable[[str], None]):
        self.path = path
        self.mirror = mirror
        self.secrets: list[str] = []
        self.on_send: Callable[[str], None] | None = None
        self.host = "Switch"          # hostname from the last IOS prompt (see strip_syslog)
        self._raw = bytearray()
        self._lock = threading.Lock()
        self._log: BinaryIO | None = open(raw_log, "ab")
        self._out_lock = threading.Lock()   # reader thread and close() both flush output
        self._thread: threading.Thread | None = None
        self._pending = ""
        self.last_rx = time.time()
        self.fd = -1
        self.error: OSError | None = None
        self._running = False

    # -------------------------------------------------------------- open/close
    def open(self) -> None:
        busy = other_openers(self.path)
        if busy:
            raise PortBusy(f"{self.path} is already open in: {', '.join(busy)}. Close it first "
                           f"(picocom: Ctrl-A Ctrl-X; screen: Ctrl-A k).")
        fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise PortBusy(f"{self.path} is locked by another program (picocom/minicom/screen?). Close it first.")
        attrs = termios.tcgetattr(fd)
        attrs[0] = termios.IGNPAR                      # iflag: no XON/XOFF, no CR translation
        attrs[1] = 0                                   # oflag: raw output
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # 8N1, no modem control
        attrs[3] = 0                                   # lflag: no echo, non-canonical
        attrs[4] = attrs[5] = termios.B9600
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        self.fd = fd
        self._running = True
        self._thread = threading.Thread(target=self._reader, args=(fd,), name="console-reader", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop reading, flush what's pending, and close the port and the log. Safe to call
        more than once, and on a console that never opened."""
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._flush_out(final=True)
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
        with self._out_lock:
            if self._log is not None:
                try:
                    self._log.close()
                except OSError:
                    pass
                self._log = None

    # ------------------------------------------------------------------ reader
    def _reader(self, fd: int) -> None:
        # uses its own copy of the descriptor: close() only closes it after this thread ends
        while self._running:
            try:
                r, _, _ = select.select([fd], [], [], 0.3)
                data = os.read(fd, 4096) if r else b""
            except BlockingIOError:
                continue
            except (OSError, ValueError) as e:   # EIO: USB console adapter unplugged
                self.error = e if isinstance(e, OSError) else OSError(str(e))
                self._running = False
                break
            if data:
                with self._lock:
                    self._raw += data
                    self.last_rx = time.time()
                self._pending += data.decode("latin-1")
                self._flush_out()
            elif self._pending and time.time() - self.last_rx > 0.5:
                self._flush_out(final=True)

    def _mask(self, s: str) -> str:
        for sec in self.secrets:
            if sec:
                s = s.replace(sec, "********")
        return s

    def _flush_out(self, final: bool = False) -> None:
        """Write pending output to log + terminal, holding back a tail that could be the
        start of a secret (the echo of a typed password arrives in 16-byte pieces)."""
        with self._out_lock:
            self._flush_out_locked(final)

    def _flush_out_locked(self, final: bool) -> None:
        s = self._mask(self._pending)
        hold = 0
        if not final:
            for sec in self.secrets:
                for k in range(min(len(sec) - 1, len(s)), 0, -1):
                    if s.endswith(sec[:k]):
                        hold = max(hold, k)
                        break
        out, self._pending = (s[:len(s) - hold], s[len(s) - hold:]) if hold else (s, "")
        if out:
            if self._log is not None:
                try:
                    self._log.write(out.encode("latin-1", "replace"))
                    self._log.flush()
                except OSError:
                    pass          # a full disk must not stop the conversion; output is still mirrored
            self.mirror(out)

    # ------------------------------------------------------------------ access
    def mark(self) -> int:
        with self._lock:
            return len(self._raw)

    def raw_since(self, pos: int) -> str:
        with self._lock:
            return bytes(self._raw[pos:]).decode("latin-1")

    def idle_for(self) -> float:
        return time.time() - self.last_rx

    def check_alive(self) -> None:
        if self.fd < 0:
            raise ConsoleError(f"console port {self.path} isn't open")
        if self.error:
            raise ConsoleError(f"console port {self.path} stopped working ({self.error}). "
                               f"Was the USB console cable unplugged?")

    # -------------------------------------------------------------------- send
    def send(self, text: str, chunk: int = 16, delay: float = 0.05) -> None:
        self.check_alive()
        if self.on_send and text.strip():
            self.on_send(self._mask(text.strip()))
        fd = self.fd
        data = text.encode("latin-1", "replace")
        for i in range(0, len(data), chunk):
            piece = data[i:i + chunk]
            while piece:
                try:
                    n = os.write(fd, piece)
                    piece = piece[n:]
                except BlockingIOError:
                    time.sleep(0.02)
                except OSError as e:
                    if e.errno == errno.EIO:
                        self.error = e
                        self.check_alive()
                    raise
            time.sleep(delay)


# ------------------------------------------------------------------------ Stream
@dataclass
class Rule:
    """Answer `answer` (then Enter) when `pattern` appears. `once` rules fire one time."""
    pattern: re.Pattern
    answer: str
    once: bool = True


class Stream:
    """Cleaned console output from a fixed starting point, searched incrementally."""

    def __init__(self, con: Console, start: int | None = None, pager: bool = True):
        self.con = con
        self.start = con.mark() if start is None else start
        self.pager = pager
        self._rawlen = 0
        self.text = ""
        self.pos = 0            # everything before this offset has been consumed by expect()
        self._pager_at = -1     # bytes received when the last pager was answered

    @property
    def received(self) -> int:
        """Bytes received since the start (grows even when backspaces shorten `text`)."""
        return self._rawlen

    def update(self) -> str:
        raw = self.con.raw_since(self.start + self._rawlen)
        if raw:
            self._rawlen += len(raw)
            self.text = clean_append(self.text, raw)
        # IOS erases "--More--" with backspaces once it's answered, so pagers can't be counted in
        # the text: answer one whenever it's at the end and output has arrived since the last answer.
        if self.pager and self._rawlen != self._pager_at and \
                PAGER_TAIL.search(strip_syslog(self.text[-400:], self.con.host)[-30:]) and self.con.idle_for() > 0.3:
            self._pager_at = self._rawlen
            self.con.send(" ")
        return self.text

    def last_line(self) -> str:
        return last_line(self.text, self.con.host)

    def expect(self, patterns: Iterable[tuple[str, re.Pattern | str]], timeout: float,
               heartbeat: Callable[[float, float], None] | None = None,
               rules: list[Rule] | None = None) -> tuple[str, re.Match]:
        """Wait for the first (earliest in the output) of several patterns after `pos`.
        Returns (name, match) and advances `pos` past the match.
        `heartbeat(elapsed, idle)` is called every 2 s while waiting."""
        pats = [(n, re.compile(p) if isinstance(p, str) else p) for n, p in patterns]
        t0 = time.time()
        deadline = t0 + timeout
        last_beat = t0
        fired: set[int] = set()
        while True:
            self.con.check_alive()
            text = self.update()
            window = text[self.pos:]
            best = None
            for name, rx in pats:
                m = rx.search(window)
                if m and (best is None or m.start() < best[1].start()):
                    best = (name, m)
            if best:
                name, m = best          # note: offsets in m are relative to the window
                self.pos += m.end()
                return name, m
            for i, r in enumerate(rules or []):
                if (i not in fired or not r.once) and r.pattern.search(window):
                    fired.add(i)
                    time.sleep(0.3)
                    self.con.send(r.answer + "\r")
                    if not r.once:
                        self.pos = len(text)
            now = time.time()
            if now > deadline:
                raise ConsoleTimeout(", ".join(n for n, _ in pats), text[self.pos:])
            if heartbeat and now - last_beat >= 2:
                last_beat = now
                heartbeat(now - t0, self.con.idle_for())
            time.sleep(0.15)


# --------------------------------------------------------------------- commands
@dataclass
class Result:
    command: str
    text: str                  # everything from the echo to the final prompt
    output: str                # lines between the echo and the final prompt
    prompt: str
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def run(con: Console, command: str, *, prompt: re.Pattern = ANY_PROMPT,
        answers: Iterable[tuple[str, str]] = (), timeout: float = 60,
        heartbeat: Callable[[float, float], None] | None = None,
        return_on: Iterable[str] = (), expect_echo: bool = True) -> Result:
    """Type `command`, answer questions, and return when a prompt follows the output.

    answers:   (regex, answer) pairs, each answered once, in any order.
    return_on: regexes that end the command without a prompt (e.g. a reload starting).
    expect_echo: False for input the switch doesn't echo (passwords).
    """
    rules = [(re.compile(p), a) for p, a in answers]
    ends = [re.compile(p) for p in return_on]
    s = Stream(con)
    con.send(command + "\r")
    echo_tail = command.strip()[-10:] if expect_echo else ""
    t0 = time.time()
    deadline = t0 + timeout
    last_beat = t0
    used: set[int] = set()
    while True:
        con.check_alive()
        text = s.update()
        view = strip_syslog(text, con.host)
        for i, (rx, ans) in enumerate(rules):
            if i not in used and rx.search(view):
                used.add(i)
                time.sleep(0.3)
                con.send(ans + "\r")
                deadline = time.time() + timeout
        lines = view.rstrip("\n").split("\n")
        last = lines[-1].strip()
        idle = con.idle_for()
        # A syslog message can split the echo; then a prompt after 2 quiet seconds is accepted.
        echoed = not echo_tail or echo_tail in text or idle > 2
        if len(lines) >= 2 and echoed and prompt.match(last) and idle > 0.25:
            m = IOS_PROMPT.match(last)
            if m and m.group(1) != con.host and not lines[-1].startswith(" "):
                con.host = m.group(1)
            return _result(command, text, view, last)
        if any(e.search(view) for e in ends):
            return _result(command, text, view, "")
        now = time.time()
        if now > deadline:
            raise ConsoleTimeout(f"the prompt after '{command}'", text)
        if heartbeat and now - last_beat >= 2:
            last_beat = now
            heartbeat(now - t0, con.idle_for())
        time.sleep(0.15)


def _result(command: str, text: str, view: str, prompt: str) -> Result:
    lines = view.rstrip("\n").split("\n")
    body = lines[1:-1] if prompt else lines[1:]
    output = "\n".join(l.replace(" --More-- ", "") for l in body)
    errors = [l.strip() for l in output.split("\n") if IOS_ERROR.match(l.strip())]
    return Result(command, text, output, prompt, errors)
