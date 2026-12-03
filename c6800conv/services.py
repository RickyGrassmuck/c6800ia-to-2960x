"""TFTP/DHCP for the switch link.

* dnsmasq (run in the foreground with its own settings only, `--conf-file=/dev/null`,
  dropping to the invoking user after start-up) serves files read-only over TFTP and hands out DHCP addresses to test devices plugged
  into the switch. `--bind-dynamic` lets it start before the link has an address.
* tftp_receive.py (upload-only TFTP) is swapped in briefly to back up the old firmware,
  because dnsmasq can't receive files. Both use UDP port 69, so never at the same time.
"""
from __future__ import annotations

import grp
import os
import pwd
import re
import shutil
import subprocess
import sys
import threading
import time

from .system import popen, run, which

HERE = os.path.dirname(os.path.abspath(__file__))
PIDFILE = "/run/c6800-convert-dnsmasq.pid"


def unprivileged_ids() -> tuple[int, int]:
    """The uid/gid that root-started helpers (dnsmasq, tftp_receive.py) drop to: the user
    running the script; if the script itself runs as root, the user who ran sudo, else
    'nobody'. Never root."""
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        s_uid, s_gid = os.environ.get("SUDO_UID", ""), os.environ.get("SUDO_GID", "")
        if s_uid.isdigit() and s_gid.isdigit() and int(s_uid) != 0:
            return int(s_uid), int(s_gid)
        nobody = pwd.getpwnam("nobody")
        return nobody.pw_uid, nobody.pw_gid
    return uid, gid


def unprivileged_user() -> tuple[str, str]:
    """unprivileged_ids() as names (dnsmasq's --user/--group take names)."""
    uid, gid = unprivileged_ids()
    try:
        group = grp.getgrgid(gid).gr_name
    except KeyError:
        group = str(gid)
    return pwd.getpwuid(uid).pw_name, group


class _Proc:
    """A sudo'd background process whose output lines are logged and kept for searching."""

    def __init__(self, label: str, logpath: str):
        self.label = label
        self.logpath = logpath
        self.proc: subprocess.Popen | None = None
        self.lines: list[tuple[float, str]] = []
        self._lock = threading.Lock()

    def _start(self, cmd: list[str]) -> None:
        self.proc = popen(cmd, sudo=True)
        threading.Thread(target=self._pump, daemon=True, name=f"{self.label}-out").start()

    def _pump(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        with open(self.logpath, "a") as log:
            for line in proc.stdout:
                line = line.rstrip("\n")
                log.write(f"{time.strftime('%H:%M:%S')} {line}\n")
                log.flush()
                with self._lock:
                    self.lines.append((time.time(), line))

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def since(self, t: float) -> list[str]:
        with self._lock:
            return [l for ts, l in self.lines if ts >= t]

    def tail(self, n: int = 5) -> str:
        with self._lock:
            return "\n".join(l for _, l in self.lines[-n:])

    def stop(self, pid_hint: int | None = None) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()                 # sudo relays SIGTERM to the command
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            # Fallback for a command that ignored the relayed SIGTERM. Only kill a PID that is
            # really ours (a child of our sudo process): a stale PID file could name anything.
            if pid_hint and _descends_from(pid_hint, proc.pid):
                run(["kill", str(pid_hint)], sudo=True, check=False)
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()


def _descends_from(pid: int, ancestor: int, depth: int = 6) -> bool:
    """True if `pid` is `ancestor` or one of its descendants (checked via /proc)."""
    for _ in range(depth):
        if pid == ancestor:
            return True
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            pid = int(stat.rsplit(")", 1)[1].split()[1])    # field 4: parent PID
        except (OSError, ValueError, IndexError):
            return False
        if pid <= 1:
            return False
    return False


class Dnsmasq(_Proc):
    def __init__(self, ui, net, tftp_root: str, logpath: str, dhcp: bool = True):
        super().__init__("dnsmasq", logpath)
        self.ui, self.net, self.tftp_root, self.dhcp = ui, net, tftp_root, dhcp

    def start(self) -> None:
        exe = which("dnsmasq")
        if not exe:
            raise RuntimeError("dnsmasq is not installed (Fedora: sudo dnf install dnsmasq; "
                               "Debian/Ubuntu: sudo apt install dnsmasq-base)")
        # Drop to the invoking user after binding the ports, so it can read the TFTP root in the
        # session folder (home directories usually aren't readable by the 'dnsmasq' user).
        user, group = unprivileged_user()
        cmd = [exe, "--no-daemon", "--conf-file=/dev/null", "--port=0", f"--user={user}", f"--group={group}",
               f"--interface={self.net.iface}", "--bind-dynamic", f"--pid-file={PIDFILE}",
               "--log-facility=-", "--enable-tftp", f"--tftp-root={self.tftp_root}"]
        if self.dhcp and self.net.dhcp_range:
            lo, hi = self.net.dhcp_range
            # created by us (owned by the user) so dnsmasq can still rewrite it after dropping root
            leasefile = os.path.join(os.path.dirname(os.path.abspath(self.logpath)), "dnsmasq.leases")
            open(leasefile, "a").close()
            if os.getuid() == 0:
                os.chown(leasefile, *unprivileged_ids())
            cmd += [f"--dhcp-range={lo},{hi},{self.net.netmask},1h",
                    "--dhcp-option=3", "--dhcp-option=6",            # no gateway, no DNS
                    f"--dhcp-leasefile={leasefile}"]
        self._start(cmd)
        time.sleep(1.5)
        if not self.running():
            raise RuntimeError(f"dnsmasq exited immediately:\n{self.tail(10)}\n"
                               f"(Another TFTP/DHCP server using port 69/67 on all interfaces? "
                               f"Check: sudo ss -ulpn | grep -E ':(69|67) ')")
        self.ui.ok(f"dnsmasq running: TFTP from {self.tftp_root}"
                   + (f", DHCP {self.net.dhcp_range[0]}-{self.net.dhcp_range[1]}" if self.dhcp and self.net.dhcp_range else "")
                   + f" (log: {self.logpath})")

    def stop(self, pid_hint: int | None = None) -> None:
        pid = pid_hint
        try:
            with open(PIDFILE) as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            pass
        super().stop(pid)

    def leases_since(self, t: float) -> list[tuple[str, str, str]]:
        """[(ip, mac, hostname)] from DHCPACK lines logged after time t."""
        out = []
        for line in self.since(t):
            m = re.search(r"DHCPACK\([^)]*\) (\d+\.\d+\.\d+\.\d+) ([0-9a-f:]{17}) ?(\S*)", line)
            if m:
                out.append((m.group(1), m.group(2), m.group(3)))
        return out


class Receiver(_Proc):
    """Upload-only TFTP server (tftp_receive.py) bound to the PC's link address."""

    def __init__(self, ui, net, dest: str, logpath: str):
        super().__init__("tftp-receive", logpath)
        self.ui, self.net, self.dest = ui, net, dest
        self.pid: int | None = None

    def start(self, name: str, peer: str, max_bytes: int = 128 * 1024 * 1024) -> None:
        """Accept exactly `name` from `peer` (the switch). The server drops root to this
        user right after binding port 69, and exits after one complete upload."""
        os.makedirs(self.dest, exist_ok=True)
        uid, gid = unprivileged_ids()
        if os.getuid() == 0:
            os.chown(self.dest, uid, gid)     # the server writes here after dropping root
        self._start([sys.executable, "-I", os.path.join(HERE, "tftp_receive.py"),
                     self.net.pc_ip, self.dest, "--name", name, "--peer", peer,
                     "--uid", str(uid), "--gid", str(gid), "--max-bytes", str(max_bytes)])
        t0 = time.time()
        while time.time() - t0 < 5:
            for line in self.since(t0 - 1):
                m = re.search(r"listening .* pid (\d+)", line)
                if m:
                    self.pid = int(m.group(1))
                    return
            if not self.running():
                break
            time.sleep(0.2)
        raise RuntimeError(f"upload TFTP server didn't start:\n{self.tail(10)}")

    def wait_done(self, name: str, since: float, timeout: float = 60) -> str | None:
        """Wait for 'DONE <name>' (returns the saved path) or a failure line (returns None)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for line in self.since(since):
                if line.startswith(f"DONE {name}:"):
                    return line.rsplit("-> ", 1)[-1]
                if "TIMEOUT" in line or "client error" in line:
                    return None
            time.sleep(0.5)
        return None

    def stop(self, pid_hint: int | None = None) -> None:
        super().stop(pid_hint or self.pid)


def stage_tftp_root(ui, root: str, files: dict[str, str]) -> None:
    """Put files into the TFTP root. files: {path relative to the root: local source}.

    dnsmasq runs as the invoking user (see Dnsmasq.start), so a folder the user owns works;
    the default is <workdir>/tftp. Files are hard-linked when possible, else copied. A root
    the user can't write (e.g. /var/lib/tftpboot/...) is filled with sudo instead."""
    try:
        os.makedirs(root, exist_ok=True)
        writable = os.access(root, os.W_OK)
    except PermissionError:
        writable = False
    for rel, src in files.items():
        dst = os.path.join(root, rel)
        if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src) and _same(src, dst):
            continue
        if writable:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.lexists(dst):
                os.remove(dst)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
        else:
            run(["install", "-D", "-m", "0644", src, dst], sudo=True)
    if not writable and which("restorecon"):
        run(["restorecon", "-R", root], sudo=True, check=False)   # SELinux label in system tftp dirs
    ui.ok(f"TFTP root {root}: {', '.join(sorted(files))}")


def _same(a: str, b: str) -> bool:
    if os.path.samefile(a, b):
        return True
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            x, y = fa.read(1 << 20), fb.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def remove_tftp_root(root: str, workdir: str) -> bool:
    """Delete the TFTP folder only if it's the default one this script creates
    (<workdir>/tftp). A folder given with --tftp-root is never deleted."""
    default = os.path.join(workdir, "tftp")
    if os.path.isdir(root) and not os.path.islink(root) and \
            os.path.realpath(root) == os.path.realpath(default):
        shutil.rmtree(root, ignore_errors=True)
        return True
    return False


def port_conflicts() -> list[str]:
    """Listeners on UDP 69 that would stop dnsmasq's TFTP from binding."""
    if not shutil.which("ss"):
        return []
    p = run(["ss", "-H", "-uln"], check=False)
    bad = []
    for line in p.stdout.splitlines():
        cols = line.split()
        if len(cols) >= 4:
            host, _, port = cols[3].rpartition(":")
            if port == "69" and host.split("%")[0] in ("0.0.0.0", "*", "[::]"):
                bad.append(cols[3])
    return bad
