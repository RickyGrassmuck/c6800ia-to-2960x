"""Console-handling tests against the simulated switch (fast: a few seconds each).

    python3 -m unittest discover -s tests -p 'test_console.py' -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from c6800conv.console import (IOS_PROMPT, Console, clean_append, last_line, run,  # noqa: E402
                               strip_syslog)
from c6800conv.switch import wake                                                  # noqa: E402
from fakeswitch import FakeSwitch                                                  # noqa: E402


class TextHelpers(unittest.TestCase):
    def test_pager_erase_leaves_no_trace(self):
        raw = "line1\r\n --More-- " + "\b" * 9 + " " * 8 + "\b" * 9 + "line2\r\n"
        self.assertEqual(clean_append("", raw), "line1\nline2\n")

    def test_syslog_after_prompt(self):
        t = "show x\nout\nSwitch#\nMar  1 00:12:34.567: %SYS-5-CONFIG_I: Configured from console by console"
        self.assertEqual(last_line(t), "Switch#")

    def test_prompt_glued_to_syslog(self):
        t = "pnpa service discovery stop\n\nDec  3 01:02:24.677: %LINK-3-UPDOWN: Interface Fa0, changed state to upSwitch#"
        self.assertEqual(last_line(t), "Switch#")
        t2 = "x\nDec  3 01:02:24.677: %LINK-3-UPDOWN: Interface Fa0, changed state to upSwitch(config-if)#"
        self.assertEqual(last_line(t2), "Switch(config-if)#")

    def test_syslog_without_percent_tag(self):
        t = "Press RETURN to get started!\n\n*Mar  1 00:00:34.141: Read env variable - LICENSE_BOOT_LEVEL = "
        self.assertEqual(strip_syslog(t).strip(), "Press RETURN to get started!")

    def test_normal_output_kept(self):
        t = ("Directory of flash:/\n\n   10  drwx         512   Dec 2 2026 14:34:20 +00:00  pnp-info\n"
             "%Error deleting flash:fex-vlan.dat (No such file or directory)\nSwitch#")
        self.assertEqual(strip_syslog(t), t)


class SimConsole(unittest.TestCase):
    """Each test gets a fresh fake switch at the 2960-X IOS prompt."""
    sim_kwargs: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        kw: dict = dict(state="ios-ia", baud=9600)
        kw.update(self.sim_kwargs)
        self.sim = FakeSwitch(self.tmp.name, **kw)
        self.sim.software = "2960x"
        self.con = Console(self.sim.path, os.path.join(self.tmp.name, "console.log"), lambda s: None)
        self.con.open()

    def tearDown(self):
        self.con.close()
        self.sim.stop()
        self.tmp.cleanup()

    def ios(self, cmd, **kw):
        kw.setdefault("timeout", 30)
        return run(self.con, cmd, prompt=IOS_PROMPT, **kw)


class Paging(SimConsole):
    def test_several_pages_answered(self):
        """show version is ~50 lines: two --More-- pagers at terminal length 24. IOS erases each
        with backspaces, so the second used to be left unanswered (timeout)."""
        self.ios("enable")
        r = self.ios("show version")
        self.assertIn("Configuration register is 0xF", r.output)
        self.assertNotIn("More", r.output)
        self.assertEqual(r.prompt, "Switch#")


class LongLines(SimConsole):
    def test_horizontal_scroll(self):
        """At the default width 80, IOS scrolls long command lines ('$' + backspaces)."""
        self.ios("enable")
        cmd = "verify /md5 flash:/c6800ia-universalk9-mz.152-4t.E1/c6800ia-universalk9-mz.152-4t.E1.bin"
        self.assertGreater(len(cmd), 80)
        r = self.ios(cmd)
        self.assertIn("verify /md5 (flash:/c6800ia", r.output)
        self.assertIn("\b", self.sim.log.decode("latin-1"))


class Syslog(SimConsole):
    sim_kwargs = dict(chatter=1.5, prompt_syslog=0.7, seed=5)

    def test_commands_with_syslog_noise(self):
        self.ios("enable")
        for _ in range(12):
            r = self.ios("show boot")
            self.assertIn("BOOT path-list", r.output)
            self.assertFalse(any("%" in l and "-" in l and ":" in l for l in r.output.split("\n")
                                 if l.startswith(("Dec", "*"))), r.output)
            p = run(self.con, "", prompt=IOS_PROMPT, timeout=15)
            self.assertEqual(p.prompt, "Switch#")

    def test_wake_sees_prompt_through_syslog(self):
        for _ in range(6):
            what, _ = wake(self.con)
            self.assertEqual(what, "ios")


class Latency(SimConsole):
    sim_kwargs = dict(stalls=1.0, stall_max=2.5, cmd_delay=1.0, seed=7)

    def test_wake_with_stalls(self):
        for _ in range(8):
            what, _ = wake(self.con)
            self.assertIn(what, ("ios", "unclear"))      # never 'busy' or 'silent' for a stall

    def test_commands_with_stalls(self):
        self.ios("enable")
        self.ios("terminal length 0")
        for _ in range(6):
            r = self.ios("show version", timeout=60)
            self.assertIn("Configuration register is 0xF", r.output)
            self.assertEqual(r.prompt, "Switch#")


class Off(unittest.TestCase):
    def test_off_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = FakeSwitch(tmp, state="off")
            con = Console(sim.path, os.path.join(tmp, "c.log"), lambda s: None)
            con.open()
            try:
                t = time.time()
                what, _ = wake(con)
                self.assertEqual(what, "silent")
                self.assertLess(time.time() - t, 5)
            finally:
                con.close()
                sim.stop()


if __name__ == "__main__":
    unittest.main()
