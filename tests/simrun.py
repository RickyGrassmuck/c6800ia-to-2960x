"""Run the real conversion / restore code against FakeSwitch, with the PC-side services
(network setup, dnsmasq, the TFTP upload receiver) replaced by stand-ins. Nothing here needs
root, a network interface or a serial adapter."""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("C6800_CODE") or os.path.dirname(HERE))

from c6800conv import firmware as fwmod          # noqa: E402
from c6800conv import procedure, webui           # noqa: E402
from c6800conv.console import Console            # noqa: E402
from c6800conv.ui import UI                      # noqa: E402

from fakeswitch import FakeSwitch, make_firmware  # noqa: E402


class SimUI(UI):
    """Non-interactive UI that does the physical steps on the fake switch."""

    def __init__(self, sim: FakeSwitch, logfile: str, echo: bool):
        super().__init__(interactive=False, logfile=logfile, mirror_console=echo)
        self.sim = sim
        self.echo = echo

    def _print(self, text: str, log: bool = True) -> None:
        if self.echo:
            super()._print(text, log)
        elif log:
            self.log(text)

    def pause(self, msg: str = "Press Enter to continue (or type q to quit)") -> None:
        if "do the steps above" in msg:              # unplug, hold MODE, plug in
            self.sim.power_cycle(mode_held=True, delay=1.0)
        elif "plug in the power" in msg:
            self.sim.power_cycle(mode_held=False, delay=1.0)
        super().pause(msg)


class FakeNet:
    iface, pc_ip, sw_ip, netmask, prefix = "sim0", "10.10.10.1", "10.10.10.2", "255.255.255.0", 24
    mac = "02:00:00:00:00:01"
    dhcp_range = None

    def ensure_ip(self, wait: float = 45) -> bool:
        return True


class FakeDns:
    def __init__(self):
        self.stops = 0

    def start(self) -> None:
        pass

    def stop(self, pid_hint=None) -> None:
        self.stops += 1

    def leases_since(self, t):
        return []


def make_receiver_class(sim: FakeSwitch):
    class FakeReceiver:
        def __init__(self, ui, net, dest: str, logpath: str):
            self.dest, self.logpath = dest, logpath
            os.makedirs(dest, exist_ok=True)

        def start(self, name: str, peer: str, max_bytes: int = 0) -> None:
            assert peer == FakeNet.sw_ip, peer
            sim.upload_dir = self.dest

        def wait_done(self, name: str, since: float, timeout: float = 60):
            path = os.path.join(self.dest, name)
            end = time.time() + timeout
            while time.time() < end:
                if os.path.isfile(path):
                    return path
                time.sleep(0.2)
            return None

        def stop(self, pid_hint=None) -> None:
            sim.upload_dir = None
    return FakeReceiver


class Session:
    def __init__(self, workdir: str, echo: bool = False, **sim_kwargs):
        self.workdir = workdir
        self.tftp = os.path.join(workdir, "tftp")
        os.makedirs(self.tftp, exist_ok=True)
        self.sim = FakeSwitch(self.tftp, **sim_kwargs)
        self.ui = SimUI(self.sim, os.path.join(workdir, "script.log"), echo)
        self.con = Console(self.sim.path, os.path.join(workdir, "console.log"), self.ui.console_write)
        self.con.on_send = lambda t: self.ui.log(f"[sent to switch] {t}")
        self.con.open()
        # stand-ins with the same methods as HostNetwork / Dnsmasq
        self.net: Any = FakeNet()
        self.dns: Any = FakeDns()
        procedure.Receiver = make_receiver_class(self.sim)
        self.error: BaseException | None = None

    def close(self) -> None:
        self.con.close()
        self.sim.stop()
        self.ui.close()

    def _run(self, fn, timeout: float) -> None:
        def target():
            try:
                fn()
            except BaseException as e:          # reported to the test
                self.error = e
        t = threading.Thread(target=target, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            raise TimeoutError(f"didn't finish within {timeout:.0f} s")
        if self.error:
            raise self.error

    def convert(self, opts: procedure.Options | None = None, timeout: float = 600) -> procedure.Converter:
        fwdir = os.path.join(self.workdir, "fw-src")
        os.makedirs(fwdir, exist_ok=True)
        tar = make_firmware(fwdir)
        fw = fwmod.load(tar, self.workdir, None, self.ui.info)
        chosen, untested = webui.select(fw.version, self.ui, False)
        ps = webui.build(chosen, untested, tar, fw.image_base, fw.version, self.workdir, self.ui.info, self.ui.warn)
        files = {fw.bin_name: fw.bin_path, os.path.basename(tar): tar, **ps.tftp_files()}
        for name, src in files.items():
            dst = os.path.join(self.tftp, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
        opts = opts or procedure.Options(tests="none")
        conv = procedure.Converter(opts, self.ui, self.con, self.net, self.dns, fw, self.workdir, ps)
        self._run(conv.run, timeout)
        return conv

    def restore(self, backup: str, opts: procedure.Options | None = None, timeout: float = 600) -> procedure.Converter:
        shutil.copyfile(backup, os.path.join(self.tftp, os.path.basename(backup)))
        conv = procedure.Converter(opts or procedure.Options(tests="none"), self.ui, self.con, self.net,
                                   self.dns, None, self.workdir, None)
        self._run(lambda: conv.restore(backup), timeout)
        return conv
