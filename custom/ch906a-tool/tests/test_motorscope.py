import json
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ch906a.motorscope import (
    COUNTER_ADDR,
    CTRL_ADDR,
    CURRENT_ADDR,
    FLAGS_ADDR,
    ID_ADDR,
    ISET_ADDR,
    POWER_ADDR,
    RES_ADDR,
    SCALE,
    STATUS_ADDR,
    VMEAS_ADDR,
    VOLTAGE_ADDR,
    VSET_ADDR,
    MotorScopeClient,
    RegisterWriter,
    SamplerThread,
    TclBridge,
)
from ch906a.protocol import Measurement
from ch906a.transport import TransportError


DELIM = b"\x1a"


def _tcl(port: int, command: str) -> str:
    with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
        sock.sendall(command.encode("utf-8") + DELIM)
        data = b""
        while DELIM not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    return data.split(DELIM)[0].decode("utf-8")


class FakeDevice:
    def __init__(self):
        self.vset = 3.7
        self.iset = 0.01
        self.res = 0.08
        self.rng = 2
        self.output = False
        self.sense = False
        self.sense_writes = []

    def get_voltage(self): return self.vset
    def set_voltage(self, value): self.vset = value; return value
    def get_current(self): return self.iset
    def set_current(self, value): self.iset = value; return value
    def get_resistance(self): return self.res
    def set_resistance(self, value): self.res = value; return value
    def get_range(self): return self.rng
    def set_range(self, value): self.rng = int(value); return self.rng
    def get_output(self): return self.output
    def set_output(self, value): self.output = bool(value); return self.output
    def get_sense(self): return self.sense
    def set_sense(self, value):
        self.sense = bool(value)
        self.sense_writes.append(self.sense)
        return self.sense


class TestTclBridge(unittest.TestCase):
    def test_address_map(self):
        bridge = TclBridge()
        bridge.update(3.7, 0.5)
        self.assertEqual(bridge.word_at(VOLTAGE_ADDR), 3_700_000)
        self.assertEqual(bridge.word_at(CURRENT_ADDR), 500_000)
        self.assertEqual(bridge.word_at(COUNTER_ADDR), 1)
        self.assertEqual(bridge.word_at(FLAGS_ADDR), 1)
        self.assertEqual(bridge.word_at(0xE000ED00), 0)

    def test_negative_current(self):
        bridge = TclBridge()
        bridge.update(3.7, -0.0001)
        raw = bridge.word_at(CURRENT_ADDR)
        self.assertEqual(raw & 0xFFFFFFFF, raw)
        self.assertEqual(raw - (1 << 32), -100)

    def test_dispatch(self):
        bridge = TclBridge()
        bridge.update(5.0, 0.25)
        self.assertEqual(bridge.dispatch("ms_read {{0x20000000 2}}"),
                         "5000000 250000")
        self.assertEqual(bridge.dispatch("ms_read {{0x20000000 1} {0x20000004 1}}"),
                         "5000000 250000")
        self.assertEqual(bridge.dispatch("read_memory 0x20000004 32 1"), "250000")
        self.assertEqual(bridge.dispatch("proc ms_read {regions} {...}"), "")
        self.assertEqual(bridge.dispatch("version"), "CH906A-TCL-Bridge 2.0")
        self.assertEqual(bridge.dispatch("halt"), "")
        self.assertEqual(bridge.dispatch("unknown-command"), "")

    def test_sfr_registers(self):
        bridge = TclBridge()
        bridge.update(3.7, 0.5)
        bridge.update_state(vset=5.0, iset=0.5, resistance=0.08,
                            range_mode=2, output=True, sense=False)
        self.assertEqual(bridge.word_at(VMEAS_ADDR), 3_700_000)
        self.assertEqual(bridge.word_at(VSET_ADDR), 5000)
        self.assertEqual(bridge.word_at(ISET_ADDR), 500)
        self.assertEqual(bridge.word_at(RES_ADDR), 80)
        self.assertEqual(bridge.word_at(CTRL_ADDR), 1 | (2 << 1))
        self.assertEqual(bridge.word_at(STATUS_ADDR), 1 | (1 << 2))
        self.assertEqual(bridge.word_at(POWER_ADDR), 1_850_000)
        self.assertEqual(bridge.word_at(ID_ADDR), 0x906A)

    def test_register_writes(self):
        bridge = TclBridge()
        dev = FakeDevice()
        writer = RegisterWriter(dev, bridge, threading.Lock())
        writer.sync()
        self.assertAlmostEqual(bridge.snapshot.vset, 3.7)

        writer(VSET_ADDR, 4, 5000)
        self.assertAlmostEqual(dev.vset, 5.0)
        self.assertEqual(bridge.word_at(VSET_ADDR), 5000)

        writer(ISET_ADDR, 4, 500)
        self.assertAlmostEqual(dev.iset, 0.5)
        writer(RES_ADDR, 4, 50)
        self.assertAlmostEqual(dev.res, 0.05)

        writer(CTRL_ADDR, 4, 1)  # output on, range=0? bits: out=1, range=0
        self.assertTrue(dev.output)
        self.assertEqual(dev.rng, 0)

        writer(CTRL_ADDR, 4, (2 << 1))  # output off, range=2
        self.assertFalse(dev.output)
        self.assertEqual(dev.rng, 2)

        dev.sense = True
        writer(CTRL_ADDR, 4, 0)  # 任何 CTRL 写都应确保 SENSE 关闭
        self.assertFalse(dev.sense)

    def test_register_write_via_dispatch(self):
        bridge = TclBridge()
        dev = FakeDevice()
        bridge.writer = RegisterWriter(dev, bridge, threading.Lock())
        bridge.dispatch("mww 0x40000008 0x1388")
        self.assertAlmostEqual(dev.vset, 5.0)

    def test_sense_write_blocked(self):
        bridge = TclBridge()
        dev = FakeDevice()
        dev.output = True
        writer = RegisterWriter(dev, bridge, threading.Lock())
        writer(CTRL_ADDR, 4, 1 | (2 << 1) | (1 << 3))  # 试图打开 SENSE
        self.assertFalse(dev.sense)
        self.assertTrue(dev.sense_writes)
        self.assertFalse(bridge.snapshot.sense)
        self.assertTrue(dev.output)  # 输出状态未被修改

    def test_mark_error_clears_fresh_flag(self):
        bridge = TclBridge()
        bridge.update(3.7, 0.5)
        bridge.mark_error("timeout")
        self.assertEqual(bridge.word_at(FLAGS_ADDR), 0)
        self.assertEqual(bridge.word_at(VOLTAGE_ADDR), 3_700_000)

    def test_server_roundtrip(self):
        bridge = TclBridge(port=0)
        port = bridge.start()
        try:
            bridge.update(3.7, 0.5)
            self.assertEqual(_tcl(port, "ms_read {{0x20000000 2}}"),
                             "3700000 500000")
            self.assertEqual(_tcl(port, "version"), "CH906A-TCL-Bridge 2.0")
            self.assertEqual(_tcl(port, "read_memory 0x20000000 32 1"),
                             "3700000")
        finally:
            bridge.stop()

    def test_port_in_use_rejected(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            with self.assertRaises(OSError):
                TclBridge(port=port).start()
        finally:
            listener.close()

    def test_sampler_reconnects(self):
        class FlakyClient:
            def __init__(self):
                self.calls = 0
                self.reconnects = 0

            def measure(self):
                self.calls += 1
                if self.calls <= 2:
                    raise TransportError("PermissionError 13")
                return Measurement(3.7, 0.5)

            def reconnect(self):
                self.reconnects += 1

        client = FlakyClient()
        bridge = TclBridge()
        sampler = SamplerThread(client, bridge, rate=50)
        sampler.start()
        try:
            time.sleep(0.3)
        finally:
            sampler.stop()
        self.assertGreaterEqual(client.reconnects, 1)
        self.assertTrue(bridge.snapshot.valid)
        self.assertAlmostEqual(bridge.snapshot.voltage, 3.7)

    def test_sampler(self):
        class FakeClient:
            def measure(self):
                return Measurement(3.7, 0.5)

        bridge = TclBridge()
        sampler = SamplerThread(FakeClient(), bridge, rate=50)
        sampler.start()
        try:
            time.sleep(0.15)
        finally:
            sampler.stop()
        snapshot = bridge.snapshot
        self.assertTrue(snapshot.valid)
        self.assertGreater(snapshot.count, 0)
        self.assertAlmostEqual(snapshot.voltage, 3.7)
        self.assertAlmostEqual(snapshot.current, 0.5)


class _FakeServer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/sources":
            self._send({"ok": True, "sources": []})
        elif self.path == "/api/profiles":
            self._send({"ok": True, "items": (
                [{"id": "CH906A", "available": True}]
                if getattr(self.server, "profile_available", False) else []
            )})
        elif self.path == "/api/config":
            signals = [{
                "id": "motor.x", "key": "default::motor.x",
                "source": "default", "addr": 0x20000010, "size": 1,
                "scale": 1.0, "unit": "",
            }]
            if getattr(self.server, "profile_available", False):
                signals.append({
                    "id": "voltage", "key": "ch906a::voltage",
                    "source": "ch906a", "addr": 0x40000000, "size": 4,
                    "scale": 1e-6, "unit": "V",
                })
            self._send({
                "ok": True,
                "fusion_rate": 200.0,
                "sources": [{"id": "default", "rate": 200.0}],
                "signals": signals,
            })
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append((self.path, body))
        if self.path == "/api/sources":
            self._send({"ok": True, "source": {
                "id": "ch906a", "label": "CH906A", "kind": "attach",
                "connection": body.get("connection", {}),
            }})
        elif self.path == "/api/config":
            self.server.config_payload = body
            self._send({"ok": True, "signals": body.get("signals", [])})
        else:
            self._send({"ok": True})


class TestMotorScopeClient(unittest.TestCase):
    def test_signal_defs(self):
        defs = MotorScopeClient.signal_defs("ch906a")
        self.assertEqual(defs[0]["addr"], VOLTAGE_ADDR)
        self.assertEqual(defs[1]["addr"], CURRENT_ADDR)
        self.assertEqual(defs[0]["scale"], SCALE)
        self.assertEqual(defs[0]["unit"], "V")
        self.assertEqual(defs[1]["unit"], "A")
        self.assertEqual(defs[0]["key"], "ch906a::voltage")

    def test_ensure_source_flow(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeServer)
        server.requests = []
        server.config_payload = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = MotorScopeClient(f"http://127.0.0.1:{server.server_address[1]}")
            info = client.ensure_ch906a_source(tcl_port=6767, rate=20)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(info["id"], "ch906a")
        paths = [path for path, _ in server.requests]
        self.assertIn("/api/sources", paths)
        self.assertIn("/api/sources/ch906a/connect", paths)
        self.assertIn("/api/config", paths)
        payload = server.config_payload
        keys = {s["key"] for s in payload["signals"]}
        self.assertIn("ch906a::voltage", keys)
        self.assertIn("ch906a::current", keys)
        self.assertIn("default::motor.x", keys)
        self.assertEqual(payload["fusion_rate"], 200.0)
        self.assertIn({"id": "ch906a", "rate": 20.0}, payload["sources"])

    def test_ensure_source_uses_profile(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeServer)
        server.requests = []
        server.config_payload = None
        server.profile_available = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = MotorScopeClient(f"http://127.0.0.1:{server.server_address[1]}")
            info = client.ensure_ch906a_source(tcl_port=6767, rate=20)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(info["profile"], "CH906A")
        create = [body for path, body in server.requests if path == "/api/sources"][0]
        self.assertEqual(create.get("profile"), "CH906A")
        self.assertNotIn("signals", create)
        # 型号路径会下发 profile 信号（voltage/current/vset/iset...）
        self.assertTrue(any(path == "/api/config" for path, _ in server.requests))

    def test_find_source_by_label(self):
        client = MotorScopeClient("http://127.0.0.1:1")
        found = client._find_source([
            {"id": "x", "label": "CH906A", "kind": "attach",
             "connection": {"host": "127.0.0.1", "port": 6767}},
        ], "CH906A", 6767)
        self.assertEqual(found["id"], "x")


if __name__ == "__main__":
    unittest.main()
