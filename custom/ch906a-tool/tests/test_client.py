import contextlib
import io
import json
import unittest

from ch906a.cli import main
from ch906a.client import CH906, DeviceMismatch
from ch906a.protocol import CurrentRange
from ch906a.simulator import SimulatedCH906
from ch906a.transport import ResponseTimeout


class FakeTransport:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.queries = []
        self.writes = []
        self.closed = False

    def write(self, command):
        self.writes.append(command)

    def query(self, command, timeout=None):
        self.queries.append(command)
        if not self.responses:
            raise AssertionError(f"意外的查询: {command}")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True


class TestClientRetry(unittest.TestCase):
    def test_query_retries_on_partial_response(self):
        transport = FakeTransport(["3.700", "5.0000", "5.0000"])
        dev = CH906(transport, retries=2)
        self.assertAlmostEqual(dev.get_voltage(), 5.0)
        self.assertEqual(len(transport.queries), 3)

    def test_query_retries_on_timeout(self):
        transport = FakeTransport([ResponseTimeout("timeout"), "3.7000", "3.7000"])
        dev = CH906(transport, retries=2)
        self.assertAlmostEqual(dev.get_voltage(), 3.7)

    def test_stable_requires_agreement(self):
        transport = FakeTransport(["1.0000", "2.0000", "2.0000", "2.0000"])
        dev = CH906(transport, retries=2)
        self.assertAlmostEqual(dev.get_voltage(), 2.0)

    def test_set_voltage_verifies(self):
        transport = FakeTransport(["5.0000", "5.0000"])
        dev = CH906(transport, retries=1)
        self.assertAlmostEqual(dev.set_voltage(5), 5.0)
        self.assertEqual(transport.writes, ["VSET 5"])

    def test_set_voltage_mismatch(self):
        transport = FakeTransport(["4.0000"] * 20)
        dev = CH906(transport, retries=2)
        with self.assertRaises(DeviceMismatch):
            dev.set_voltage(5)

    def test_no_verify_skips_readback(self):
        transport = FakeTransport()
        dev = CH906(transport, verify=False)
        self.assertIsNone(dev.set_voltage(5))
        self.assertEqual(transport.writes, ["VSET 5"])
        self.assertEqual(transport.queries, [])


class TestSimulator(unittest.TestCase):
    def test_full_scenario(self):
        sim = SimulatedCH906(load=10.0)
        dev = CH906(sim, retries=1, output_settle=0)
        self.assertAlmostEqual(dev.set_voltage(12.5), 12.5)
        self.assertAlmostEqual(dev.set_current(2.0), 2.0)
        self.assertAlmostEqual(dev.set_resistance(0.05), 0.05)
        self.assertIs(dev.set_output(True), True)
        self.assertIs(dev.get_output(), True)
        self.assertIs(dev.set_range("auto"), CurrentRange.AUTO)
        self.assertIs(dev.set_sense(False), False)

        m = dev.measure()
        self.assertAlmostEqual(m.voltage, 12.438, places=3)
        self.assertAlmostEqual(m.current, 1.2438, places=4)

        st = dev.status()
        self.assertEqual(st["range"], "auto")
        self.assertTrue(st["output"])
        self.assertAlmostEqual(st["voltage_set"], 12.5)
        self.assertAlmostEqual(st["current"], 1.2438, places=4)

    def test_open_circuit(self):
        dev = CH906(SimulatedCH906(load=None), retries=1, output_settle=0)
        dev.set_output(True)
        m = dev.measure()
        self.assertAlmostEqual(m.voltage, 3.7)
        self.assertEqual(m.current, 0.0)

    def test_document_limits(self):
        dev = CH906(SimulatedCH906(), retries=1)
        with self.assertRaises(Exception):
            dev.set_voltage(25)


class TestCLI(unittest.TestCase):
    def test_demo_status(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--demo", "status"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("CH906A", text)
        self.assertIn("设定电压", text)

    def test_json_option_after_subcommand(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--demo", "status", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["range"], "auto")

    def test_demo_measure(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--demo", "--demo-load", "10", "measure"])
        self.assertEqual(code, 0)
        self.assertIn("电压", out.getvalue())

    def test_rejects_out_of_range(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["--demo", "vset", "25"])
        self.assertEqual(code, 2)
        self.assertIn("超出范围", err.getvalue())

    def test_raw_requires_text(self):
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = main(["--demo", "raw"])
        self.assertEqual(code, 2)
        self.assertIn("raw", err.getvalue())


if __name__ == "__main__":
    unittest.main()
