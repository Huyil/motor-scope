import json
import threading
import time
import unittest
import urllib.error
import urllib.request

from ch906a.motorscope import TclBridge
from ch906a.webpanel import ControlError, WebPanel


class FakeClient:
    def __init__(self, voltage=3.7):
        self.voltage = voltage
        self.writes = []

    def get_voltage(self):
        return self.voltage

    def set_voltage(self, value):
        self.voltage = value
        self.writes.append(value)
        return value


def _post(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return json.loads(response.read().decode("utf-8"))


class TestWebPanelLogic(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.bridge = TclBridge()
        self.bridge.update(3.7, 0.001)
        self.panel = WebPanel(self.client, self.bridge, threading.Lock())

    def test_requires_both_inputs(self):
        self.panel.set_candidate("a", {"voltage": 5.0})
        with self.assertRaises(ControlError):
            self.panel.arm()
        self.panel.set_candidate("b", {"voltage": 5.0})
        result = self.panel.arm()
        self.assertTrue(result["ok"])
        self.assertEqual(result["armed"], 5.0)

    def test_mismatch_rejected(self):
        self.panel.set_candidate("a", {"voltage": 5.0})
        self.panel.set_candidate("b", {"voltage": 5.1})
        with self.assertRaises(ControlError):
            self.panel.arm()
        self.assertEqual(self.client.writes, [])

    def test_commit_requires_arm_and_writes_once(self):
        self.panel.set_candidate("a", {"voltage": 5.0})
        self.panel.set_candidate("b", {"voltage": 5.0})
        with self.assertRaises(ControlError):
            self.panel.commit()
        self.panel.arm()
        result = self.panel.commit()
        self.assertTrue(result["ok"])
        self.assertEqual(result["voltage"], 5.0)
        self.assertEqual(self.client.writes, [5.0])
        with self.assertRaises(ControlError):
            self.panel.commit()

    def test_candidate_change_disarms(self):
        self.panel.set_candidate("a", {"voltage": 5.0})
        self.panel.set_candidate("b", {"voltage": 5.0})
        self.panel.arm()
        self.panel.set_candidate("a", {"voltage": 5.1})
        with self.assertRaises(ControlError):
            self.panel.commit()
        self.assertEqual(self.client.writes, [])

    def test_range_and_type(self):
        for bad in ({"voltage": 21}, {"voltage": -0.1}, {"voltage": "abc"},
                    {"voltage": float("nan")}):
            with self.assertRaises(ControlError):
                self.panel.set_candidate("a", bad)

    def test_clear_candidate(self):
        self.panel.set_candidate("a", {"voltage": 5.0})
        self.panel.set_candidate("b", {"voltage": 5.0})
        self.panel.set_candidate("a", {"voltage": None})
        with self.assertRaises(ControlError):
            self.panel.arm()

    def test_ttl_expiry(self):
        panel = WebPanel(self.client, self.bridge, threading.Lock(), arm_ttl=1.0)
        panel.set_candidate("a", {"voltage": 5.0})
        panel.set_candidate("b", {"voltage": 5.0})
        panel.arm()
        # 直接把截止时间改到过去，验证过期检查
        panel._armed_until = time.monotonic() - 0.01
        with self.assertRaises(ControlError):
            panel.commit()
        self.assertEqual(self.client.writes, [])

    def test_status(self):
        status = self.panel.status()
        self.assertAlmostEqual(status["voltage"], 3.7)
        self.assertAlmostEqual(status["current"], 0.001)
        self.assertAlmostEqual(status["voltage_set"], 3.7)
        self.assertFalse(status["match"])
        self.assertIsNone(status["armed"])
        self.assertTrue(status["valid"])


class TestWebPanelHTTP(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.bridge = TclBridge()
        self.bridge.update(3.7, 0.001)
        self.panel = WebPanel(self.client, self.bridge, threading.Lock(), port=0)
        self.port = self.panel.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.panel.stop()

    def test_index_page(self):
        with urllib.request.urlopen(self.base + "/", timeout=3) as response:
            text = response.read().decode("utf-8")
        self.assertIn("电压输入 A", text)
        self.assertIn("/api/commit", text)

    def test_http_interlock_flow(self):
        self.assertEqual(_post(self.base + "/api/voltage/a", {"voltage": 5.0})["ok"], True)
        self.assertEqual(_post(self.base + "/api/voltage/b", {"voltage": 5.0})["ok"], True)
        armed = _post(self.base + "/api/arm", {})
        self.assertEqual(armed["armed"], 5.0)
        committed = _post(self.base + "/api/commit", {})
        self.assertEqual(committed["voltage"], 5.0)
        self.assertEqual(self.client.writes, [5.0])

        with urllib.request.urlopen(self.base + "/api/status", timeout=3) as response:
            status = json.loads(response.read().decode("utf-8"))
        self.assertIsNone(status["armed"])
        self.assertTrue(status["match"])

    def test_restart_same_port(self):
        first = WebPanel(self.client, self.bridge, threading.Lock(), port=0)
        port = first.start()
        first.stop()
        second = WebPanel(self.client, self.bridge, threading.Lock(), port=port)
        try:
            self.assertEqual(second.start(), port)
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/status", timeout=3) as response:
                self.assertEqual(response.status, 200)
        finally:
            second.stop()

    def test_http_mismatch_returns_400(self):
        _post(self.base + "/api/voltage/a", {"voltage": 5.0})
        _post(self.base + "/api/voltage/b", {"voltage": 5.1})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            _post(self.base + "/api/arm", {})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.client.writes, [])


if __name__ == "__main__":
    unittest.main()
