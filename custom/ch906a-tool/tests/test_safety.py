import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ch906a.cli import main
from ch906a.client import CH906
from ch906a.config import (
    ConfigError,
    SafetyError,
    load_safety_config,
)
from ch906a.simulator import SimulatedCH906


def _write_config(directory: str, value: str) -> Path:
    path = Path(directory) / "ch906a.conf"
    path.write_text(
        f"[safety]\nallow_remote_sense = {value}\n",
        encoding="utf-8",
    )
    return path


class TestConfigLoading(unittest.TestCase):
    def test_explicit_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(tmp, "false")
            cfg = load_safety_config(path)
            self.assertFalse(cfg.allow_remote_sense)
            self.assertEqual(cfg.source, path)

    def test_explicit_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(tmp, "true")
            self.assertTrue(load_safety_config(path).allow_remote_sense)

    def test_invalid_value_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(tmp, "maybe")
            with self.assertRaises(ConfigError):
                load_safety_config(path)

    def test_missing_explicit_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load_safety_config(Path(tmp) / "nope.conf")

    def test_env_var(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(tmp, "true")
            with mock.patch.dict(os.environ, {"CH906A_CONFIG": str(path)}):
                self.assertTrue(load_safety_config().allow_remote_sense)

    def test_default_is_locked(self):
        # 项目根目录的 ch906a.conf 默认是 false
        self.assertFalse(load_safety_config().allow_remote_sense)


class TestClientSafety(unittest.TestCase):
    def test_sense_on_is_rejected(self):
        sim = SimulatedCH906()
        dev = CH906(sim, retries=1, output_settle=0)
        with self.assertRaises(SafetyError):
            dev.set_sense(True)
        self.assertFalse(sim.sense)

    def test_sense_off_is_allowed(self):
        sim = SimulatedCH906(sense=True)
        dev = CH906(sim, retries=1, output_settle=0)
        dev.set_sense(False)
        self.assertFalse(sim.sense)

    def test_output_forces_sense_off(self):
        sim = SimulatedCH906(sense=True)
        dev = CH906(sim, retries=1, output_settle=0)
        self.assertTrue(dev.set_output(True))
        self.assertFalse(sim.sense)
        self.assertTrue(dev.forced_sense_off)
        self.assertTrue(dev.get_output())

    def test_no_verify_still_confirms_sense_off(self):
        sim = SimulatedCH906(sense=True)
        dev = CH906(sim, retries=1, verify=False, output_settle=0)
        dev.set_output(True)
        self.assertFalse(sim.sense)
        self.assertTrue(sim.output)

    def test_raw_guard(self):
        sim = SimulatedCH906()
        dev = CH906(sim, retries=1, output_settle=0)
        for command in ("SENSE 1", "SENSE ON", "ON 1", "VSET 5; SENSE 1"):
            with self.assertRaises(SafetyError):
                dev.raw(command)
        self.assertEqual(dev.raw("ON?"), "0")
        dev.raw("SENSE 0")
        self.assertFalse(sim.sense)

    def test_unlocked_config_allows_sense(self):
        sim = SimulatedCH906()
        dev = CH906(sim, retries=1, allow_remote_sense=True, output_settle=0)
        self.assertTrue(dev.set_sense(True))
        self.assertTrue(sim.sense)
        dev.set_output(True)
        self.assertTrue(sim.sense)  # 解锁后不再强制关闭

    def test_unlock_allows_raw_sense(self):
        sim = SimulatedCH906()
        dev = CH906(sim, retries=1, allow_remote_sense=True, output_settle=0)
        dev.raw("SENSE 1")
        self.assertTrue(sim.sense)


class TestCLISafety(unittest.TestCase):
    def test_sense_on_rejected_by_default(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["--demo", "sense", "on"])
        self.assertEqual(code, 2)
        self.assertIn("安全策略", err.getvalue())

    def test_sense_off_allowed(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--demo", "sense", "off"]), 0)

    def test_status_reports_lock(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--demo", "--json", "status"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertFalse(data["allow_remote_sense"])
        self.assertTrue(data["sense_locked"])

    def test_config_file_can_unlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(tmp, "true")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--demo", "--config", str(path), "sense", "on"])
            self.assertEqual(code, 0)
            self.assertIn("远端测量已打开", out.getvalue())

    def test_cli_output_on_with_zero_settle(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--demo", "--output-settle", "0", "output", "on"])
        self.assertEqual(code, 0)
        self.assertIn("输出已打开", out.getvalue())

    def test_raw_on_rejected(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["--demo", "raw", "ON", "1"])
        self.assertEqual(code, 2)
        self.assertIn("output on", err.getvalue())


if __name__ == "__main__":
    unittest.main()
