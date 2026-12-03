"""Whole conversions (and a restore) against the simulated switch, ~2-4 minutes each.

    python3 -m unittest tests.test_scenarios -v             # all, one after the other
    python3 tests/test_scenarios.py noisy /tmp/somewhere     # one scenario, keeping its logs
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import simrun                                   # noqa: E402
from fakeswitch import IA_DIR, IA_BIN           # noqa: E402

IMAGE_DIR = "c2960x-universalk9-mz.152-7.E14"
EXPECTED_WARNING = "the console goes SILENT for ~13 minutes"   # printed before archive download-sw

SCENARIOS = {
    # name: FakeSwitch arguments
    "quiet": dict(state="ios-ia"),
    "noisy": dict(state="ios-ia", chatter=0.7, prompt_syslog=0.5, seed=3, member=2),
    "latency": dict(state="ios-ia", stalls=0.5, stall_max=2.5, cmd_delay=1.0, seed=11),
    "off-noisy-latency": dict(state="off", chatter=0.5, prompt_syslog=0.4, stalls=0.4, stall_max=2.0,
                              cmd_delay=0.7, seed=21),
    "loader": dict(state="loader", seed=4),
    "storm-1": dict(state="ios-ia", chatter=1.5, prompt_syslog=0.8, stalls=1.0, stall_max=3.0,
                    cmd_delay=1.5, seed=101),
    "storm-2": dict(state="off", chatter=1.5, prompt_syslog=0.8, stalls=1.0, stall_max=3.0,
                    cmd_delay=1.5, seed=202, member=2),
    "storm-3": dict(state="loader", chatter=1.5, prompt_syslog=0.8, stalls=1.0, stall_max=3.0,
                    cmd_delay=1.5, seed=303),
}


def check_converted(tc: unittest.TestCase, s: simrun.Session, conv) -> None:
    sim = s.sim
    tc.assertEqual(sim.problems, [], "the switch saw unexpected input")
    tc.assertIn(f"{IMAGE_DIR}/{IMAGE_DIR}.bin", sim.files)
    tc.assertNotIn(IA_DIR, sim.dirs, "old firmware not deleted")
    tc.assertNotIn(f"{IMAGE_DIR}.bin", sim.files, "loose image not deleted")
    tc.assertEqual(sim.boot_var, f"flash:/{IMAGE_DIR}/{IMAGE_DIR}.bin")
    for rel in ("utils/services/commonServices.js", "features/common/stackConf/switchService.js",
                "features/portsMonitor/portsMonitorController.js", "day0/wizard/StepCtrls/step2Ctrl.js"):
        tc.assertIn(b"cdModelSeg", sim.files[f"{IMAGE_DIR}/html/{rel}"], rel)
    tc.assertNotIn("vlan.dat", sim.files)
    tc.assertEqual(conv.report.problems, [])
    health = dict(conv.report.sections).get("Switch", [])
    for want in ("PoE budget 740.0 W", "Ports: 48 x 1G, 2 x 10G", "POST: 4 passed, 0 failed"):
        tc.assertTrue(any(l.startswith(want) for l in health), f"health check missing {want!r}: {health}")
    # the image is checked on the switch both where the boot loader put it and where it's installed
    for path in (f"flash:{IMAGE_DIR}.bin", f"flash:/{IMAGE_DIR}/{IMAGE_DIR}.bin"):
        tc.assertTrue(any(c.endswith(f"verify /md5 {path}") for c in sim.commands), f"no MD5 check of {path}")
    # a correct end state isn't enough: the run must not have needed extra trips to the switch
    tc.assertLessEqual(sum(b.startswith("power-on") for b in sim.boots), 1,
                       f"asked for more than one power cycle: {sim.boots}")
    with open(os.path.join(s.workdir, "script.log"), encoding="utf-8") as f:
        warnings = [l.rstrip() for l in f if l.startswith(("!! ", "XX ")) and EXPECTED_WARNING not in l]
    tc.assertEqual(warnings, [], "unexpected warnings")
    meta = os.path.join(s.workdir, "backup", f"{IA_DIR}.tar.json")
    if os.path.isfile(meta):
        with open(meta) as f:
            tc.assertEqual(json.load(f)["switch_serial"], "FOC0000T3ST")


def run_scenario(name: str, workdir: str, echo: bool = False):
    s = simrun.Session(workdir, echo=echo, **SCENARIOS[name])
    t0 = time.time()
    try:
        conv = s.convert(timeout=900)
    except BaseException:
        s.close()
        raise
    return s, conv, time.time() - t0


class Scenarios(unittest.TestCase):
    def _scenario(self, name):
        with tempfile.TemporaryDirectory() as tmp:
            s, conv, _ = run_scenario(name, tmp)
            try:
                check_converted(self, s, conv)
            finally:
                s.close()

    def test_quiet(self):
        self._scenario("quiet")

    def test_noisy(self):
        self._scenario("noisy")

    def test_latency(self):
        self._scenario("latency")

    def test_off_noisy_latency(self):
        self._scenario("off-noisy-latency")

    def test_from_loader(self):
        self._scenario("loader")

    def test_rerun_after_conversion(self):
        """Run again straight away: the switch is restarting (PnP wait, then the setup dialog)
        after the final reset; everything should be found done and nothing redone."""
        with tempfile.TemporaryDirectory() as tmp:
            s, conv, _ = run_scenario("noisy", tmp)
            try:
                n = len(s.sim.commands)
                conv2 = s.convert(timeout=900)
                check_converted(self, s, conv2)
                again = [c for c in s.sim.commands[n:] if "archive download-sw" in c or "copy tftp" in c]
                self.assertEqual(again, [], "re-run repeated a finished step")
            finally:
                s.close()

    def test_convert_then_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            s, conv, _ = run_scenario("noisy", tmp)
            try:
                check_converted(self, s, conv)
                backup = os.path.join(tmp, "backup", f"{IA_DIR}.tar")
                self.assertTrue(os.path.isfile(backup))
                s.restore(backup, timeout=900)
                self.assertEqual(s.sim.problems, [])
                self.assertIn(f"{IA_DIR}/{IA_BIN}", s.sim.files)
                self.assertEqual(s.sim.software, "ia")
                self.assertEqual(s.sim.boot_var, f"flash:/{IA_DIR}/{IA_BIN}")
            finally:
                s.close()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1].startswith("test_"):
        suite = unittest.TestSuite([Scenarios(sys.argv[1])])
        sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
    if len(sys.argv) >= 3 and sys.argv[1] in SCENARIOS:
        os.makedirs(sys.argv[2], exist_ok=True)
        try:
            sess, c, secs = run_scenario(sys.argv[1], sys.argv[2])
        except BaseException as e:
            print(f"RESULT {sys.argv[1]} FAIL {type(e).__name__}: {str(e)[:400]}")
            sys.exit(1)
        tc = unittest.TestCase()
        try:
            check_converted(tc, sess, c)
            print(f"RESULT {sys.argv[1]} OK {secs:.0f}s stalls={len(sess.sim.stall_log)} "
                  f"boots={sess.sim.boots}")
        except AssertionError as e:
            print(f"RESULT {sys.argv[1]} CHECK-FAIL {e}")
            sys.exit(1)
        finally:
            sess.close()
    else:
        unittest.main()
