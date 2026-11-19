import os
import select
import threading
import time
import tty
import unittest

from ch906a.simulator import SimulatedCH906
from ch906a.transport import SerialTransport


@unittest.skipUnless(hasattr(os, "openpty"), "需要 POSIX pty")
class TestSerialTransport(unittest.TestCase):
    """用 pty 模拟真实串口，验证 NUL 过滤与按行收帧。"""

    def setUp(self):
        self.master_fd, self.slave_fd = os.openpty()
        self.slave_name = os.ttyname(self.slave_fd)
        tty.setraw(self.master_fd)
        tty.setraw(self.slave_fd)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._device_loop, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.stop.set()
        self.thread.join(timeout=1)
        for fd in (self.master_fd, self.slave_fd):
            try:
                os.close(fd)
            except OSError:
                pass

    def _device_loop(self):
        sim = SimulatedCH906(load=10.0, current_limit=2.0)
        buffer = b""
        while not self.stop.is_set():
            ready, _, _ = select.select([self.master_fd], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(self.master_fd, 1024)
            except OSError:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                command = line.decode("ascii", "replace").strip()
                if not command:
                    continue
                response = sim.query(command)
                payload = b"\x00" * 100 + response.encode("ascii") + b"\r\n"
                os.write(self.master_fd, payload)
                time.sleep(0.002)

    def test_query_with_noise_prefix(self):
        with SerialTransport(self.slave_name, timeout=1.0) as transport:
            idn = transport.query("*IDN?")
            self.assertTrue(idn.startswith("CH906A"))
            self.assertEqual(transport.query("VSET?"), "3.7000")
            self.assertEqual(transport.query("ON?"), "0")
            self.assertGreater(transport.dropped_bytes, 0)

    def test_client_roundtrip(self):
        with SerialTransport(self.slave_name, timeout=1.0) as transport:
            from ch906a.client import CH906
            dev = CH906(transport, retries=1, output_settle=0)
            self.assertAlmostEqual(dev.set_voltage(12.5), 12.5)
            dev.set_output(True)
            m = dev.measure()
            self.assertAlmostEqual(m.voltage, 12.401, places=3)


if __name__ == "__main__":
    unittest.main()
