"""Terminal output, prompts and the script's own log.

Console output from the switch is mirrored to the terminal dimmed; the script's own
messages are coloured so they stand out. While the script waits for keyboard input,
console output is held back and shown afterwards so it doesn't overwrite the question.
"""
from __future__ import annotations

import re
import sys
import threading
import time
from typing import TextIO

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Switch output is mirrored to the terminal. Delete control characters (ESC, which starts
# terminal escape sequences such as title or clipboard writes; other C0/C1 codes; DEL) but
# keep backspace, tab and newline, which the switch uses for normal output and spinners.
_UNSAFE_CTRL = {c: None for c in [*range(0x00, 0x08), *range(0x0b, 0x20), 0x7f, *range(0x80, 0xa0)]}


class Abort(Exception):
    """The user chose to stop, or a non-interactive run hit a decision it can't make."""


class UI:
    def __init__(self, interactive: bool, logfile: str, mirror_console: bool = True):
        self.interactive = interactive
        self.mirror_console = mirror_console
        self.color = sys.stdout.isatty()
        self._log: TextIO | None = open(logfile, "a", encoding="utf-8")
        self._lock = threading.RLock()
        self._console_midline = False
        self._holding = False
        self._held: list[str] = []
        self.log(f"===== session start {time.strftime('%Y-%m-%d %H:%M:%S')} "
                 f"({'interactive' if interactive else 'non-interactive'})")

    # ------------------------------------------------------------------ output
    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def log(self, text: str) -> None:
        with self._lock:
            if self._log is None:
                return
            try:
                self._log.write(_ANSI.sub("", text) + "\n")
                self._log.flush()
            except OSError:
                pass              # a full disk must not stop the conversion

    def close(self) -> None:
        with self._lock:
            if self._log is not None:
                try:
                    self._log.close()
                except OSError:
                    pass
                self._log = None

    def _print(self, text: str, log: bool = True) -> None:
        with self._lock:
            if self._console_midline:
                sys.stdout.write("\n")
                self._console_midline = False
            print(text, flush=True)
            if log:
                self.log(text)

    def console_write(self, text: str) -> None:
        """Mirror (already secret-masked) switch console output."""
        if not self.mirror_console or not text:
            return
        text = text.translate(_UNSAFE_CTRL)    # also drops \r
        if not text:
            return
        with self._lock:
            if self._holding:
                self._held.append(text)
                return
            sys.stdout.write(self._c("2", text))
            sys.stdout.flush()
            self._console_midline = not text.endswith("\n")

    def step(self, title: str) -> None:
        bar = "=" * max(20, len(title) + 4)
        self._print("\n" + self._c("1;36", f"{bar}\n  {title}\n{bar}"))

    def info(self, msg: str) -> None:
        self._print(self._c("36", ">> ") + msg)

    def ok(self, msg: str) -> None:
        self._print(self._c("32", "OK ") + msg)

    def warn(self, msg: str) -> None:
        self._print(self._c("33", "!! ") + msg)

    def error(self, msg: str) -> None:
        self._print(self._c("1;31", "XX ") + msg)

    def danger(self, msg: str) -> None:
        """Big red banner for 'do not power off' moments."""
        line = "#" * 72
        self._print(self._c("1;41;97", f"\n{line}\n  {msg}\n{line}"))

    def secret_note(self, msg: str) -> None:
        """Shown on screen but never written to the log file."""
        self._print(self._c("35", "** ") + msg, log=False)
        self.log("** [message containing a temporary password: not logged]")

    def instruct(self, title: str, steps: list[str]) -> None:
        lines = [self._c("1;33", f"\n>>> {title}")]
        for i, s in enumerate(steps, 1):
            lines.append(self._c("33", f"    {i}. ") + s)
        self._print("\n".join(lines))

    def heartbeat(self, msg: str) -> None:
        self._print(self._c("34", f"   [{time.strftime('%H:%M:%S')}] ") + msg)

    # ------------------------------------------------------------------- input
    def _input(self, prompt: str) -> str:
        with self._lock:
            self._holding = True
            if self._console_midline:
                sys.stdout.write("\n")
                self._console_midline = False
        try:
            ans = input(self._c("1;33", prompt))
        except EOFError:
            raise Abort("input closed")
        finally:
            with self._lock:
                self._holding = False
                held, self._held = "".join(self._held), []
            if held:
                self.console_write(held)
        self.log(f"{prompt}{ans}")
        return ans.strip()

    def pause(self, msg: str = "Press Enter to continue (or type q to quit)") -> None:
        if not self.interactive:
            self.info(msg.split("Press Enter")[0].strip() or "continuing (non-interactive)")
            return
        if self._input(f"{msg} ").lower() in ("q", "quit", "exit"):
            raise Abort("stopped by user")

    def yes_no(self, question: str, default: bool) -> bool:
        if not self.interactive:
            self.info(f"{question} -> {'yes' if default else 'no'} (non-interactive default)")
            return default
        hint = "[Y/n]" if default else "[y/N]"
        while True:
            a = self._input(f"{question} {hint} ").lower()
            if not a:
                return default
            if a in ("y", "yes"):
                return True
            if a in ("n", "no"):
                return False
            if a in ("q", "quit"):
                raise Abort("stopped by user")

    def ask(self, question: str, default: str | None = None) -> str:
        if not self.interactive:
            if default is None:
                raise Abort(f"non-interactive mode needs an answer for: {question}")
            return default
        suffix = f" [{default}]" if default else ""
        a = self._input(f"{question}{suffix}: ")
        return a or (default or "")

    def ask_secret(self, question: str) -> str:
        if not self.interactive:
            raise Abort(f"non-interactive mode can't answer: {question}")
        import getpass
        with self._lock:
            self._holding = True
        try:
            return getpass.getpass(self._c("1;33", question + ": "))
        except EOFError:
            raise Abort("input closed")
        finally:
            with self._lock:
                self._holding = False
                held, self._held = "".join(self._held), []
            if held:
                self.console_write(held)

    def choose(self, question: str, options: list[str], default: int | None = 0) -> int:
        """Return the index of the chosen option."""
        if not self.interactive:
            if default is None:
                raise Abort(f"non-interactive mode needs an answer for: {question}")
            return default
        self._print(self._c("1;33", question))
        for i, o in enumerate(options, 1):
            self._print(f"   {i}) {o}")
        while True:
            d = f" [{default + 1}]" if default is not None else ""
            a = self._input(f"Choice{d}: ")
            if not a and default is not None:
                return default
            if a.lower() in ("q", "quit"):
                raise Abort("stopped by user")
            if a.isdigit() and 1 <= int(a) <= len(options):
                return int(a) - 1


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"
