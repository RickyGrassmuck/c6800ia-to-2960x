"""Running host commands, with sudo where needed (credentials cached once, kept fresh)."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading

_log = None


def set_logger(fn) -> None:
    global _log
    _log = fn


def which(cmd: str) -> str | None:
    """shutil.which that also looks in sbin dirs (often not on a normal user's PATH)."""
    return shutil.which(cmd) or shutil.which(cmd, path="/usr/local/sbin:/usr/sbin:/sbin")


def run(cmd: list[str], sudo: bool = False, check: bool = True, timeout: float = 120,
        input: str | None = None) -> subprocess.CompletedProcess:
    if sudo and os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    if _log:
        _log("$ " + " ".join(shlex.quote(c) for c in cmd))
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input,
                       stdin=None if input is not None else subprocess.DEVNULL)
    if _log and (p.stdout.strip() or p.stderr.strip()):
        _log("  " + (p.stdout + p.stderr).strip().replace("\n", "\n  "))
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{(p.stderr or p.stdout).strip()}")
    return p


def popen(cmd: list[str], sudo: bool = False) -> subprocess.Popen:
    if sudo and os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    if _log:
        _log("$ (background) " + " ".join(shlex.quote(c) for c in cmd))
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)


class SudoKeeper:
    """Ask for the sudo password once at the start, then keep the timestamp fresh so
    commands much later (cleanup after a 1-hour run) don't prompt or fail."""

    def __init__(self):
        self._stop = threading.Event()

    def start(self) -> None:
        if os.geteuid() == 0:
            return
        if not which("sudo"):
            raise RuntimeError("sudo is not installed; run this script as root instead")
        print("Some steps need administrator rights (network setup, TFTP/DHCP server). "
              "sudo may ask for your password now.")
        if subprocess.run(["sudo", "-v"]).returncode != 0:
            raise RuntimeError("sudo authentication failed")
        threading.Thread(target=self._loop, daemon=True, name="sudo-keepalive").start()

    def _loop(self) -> None:
        while not self._stop.wait(60):
            subprocess.run(["sudo", "-n", "-v"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self) -> None:
        self._stop.set()
