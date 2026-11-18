#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pipeline API 适配层：只读快照、history、append 转发（不启服务、不碰硬件）。"""
import json
import unittest

from pipeline import api, model


class Sig:
    def __init__(self, sid, addr=0x20000000, size=4, unit=""):
        self.id = sid
        self.name = sid
        self.addr = addr
        self.size = size
        self.signed = False
        self.is_float = False
        self.shift = 0
        self.width = 0
        self.scale = 1.0
        self.offset = 0.0
        self.unit = unit
        self.visible = True
        self.axis = "left"
        self.key = "mcu1::" + sid


class Src:
    def __init__(self):
        self.id = "mcu1"
        self.label = "主控"
        self.kind = "sim"
        self.rate = 200
        self.profile_id = "CW32L011"
        self.profile = {"id": "CW32L011", "name": "CW32L011"}
        self.connection = {}
        self.color = "#22d3ee"
        self.signals = [Sig("motor.rpm", unit="rpm")]


class Manager:
    def __init__(self):
        self.sources = {"mcu1": Src()}


class FakeHistory:
    def __init__(self):
        self.state = model.PipelineState(seq=9)
        model.fold_event(self.state, {"op": "device.add", "id": "dev_a", "body": {
            "label": "主控", "driver": "sim", "profile": "CW32L011"}})
        model.fold_event(self.state, {"op": "signal.add", "id": "sig_a", "body": {
            "device": "dev_a", "label": "motor.rpm", "symbol": "motor.rpm",
            "addr": 0x20000000, "rate": 200}})
        self.calls = []

    def history(self, since=0, limit=200):
        self.calls.append(("history", since, limit))
        return [{"seq": 9, "op": "signal.add", "id": "sig_a"}]

    def append(self, events, base_seq=None, actor="api"):
        self.calls.append(("append", list(events), base_seq, actor))
        return {"ok": True, "seq": 10, "events": events}


class App:
    def __init__(self, history=None):
        self.manager = Manager()
        self.signal_flags = {}
        self.pipeline_history = history


class ApiTest(unittest.TestCase):
    def test_live_payload(self):
        app = App()
        payload = api.pipeline_payload(app)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "live")
        self.assertEqual(payload["seq"], 0)
        self.assertEqual(len(payload["state"]["devices"]), 1)
        self.assertEqual(len(payload["state"]["signals"]), 1)
        self.assertEqual(payload["summary"]["device"]["total"], 1)
        self.assertIn("runtime", payload)
        json.dumps(payload, ensure_ascii=False)

    def test_log_payload(self):
        hist = FakeHistory()
        app = App(hist)
        payload = api.pipeline_payload(app)
        self.assertEqual(payload["mode"], "log")
        self.assertEqual(payload["seq"], 9)
        self.assertEqual(len(payload["state"]["devices"]), 1)
        json.dumps(payload, ensure_ascii=False)

    def test_history_payload(self):
        hist = FakeHistory()
        app = App(hist)
        out = api.pipeline_history_payload(app, since=3, limit=10)
        self.assertEqual(out["seq"], 9)
        self.assertEqual(len(out["events"]), 1)
        self.assertEqual(hist.calls[-1], ("history", 3, 10))

    def test_append_requires_history(self):
        with self.assertRaises(RuntimeError):
            api.pipeline_append_payload(App(), {"events": [{"op": "setting.update"}]})

    def test_append_forwards(self):
        hist = FakeHistory()
        app = App(hist)
        out = api.pipeline_append_payload(app, {
            "base_seq": 9, "actor": "tab-A",
            "events": [{"op": "setting.update", "body": {"display_rate": 60}}]})
        self.assertEqual(out["append"]["seq"], 10)
        self.assertEqual(hist.calls[-1][0], "append")
        self.assertEqual(hist.calls[-1][2], 9)
        self.assertEqual(hist.calls[-1][3], "tab-A")

    def test_empty_app(self):
        app = App()
        app.manager = None
        payload = api.pipeline_payload(app)
        self.assertEqual(payload["state"]["devices"], {})
        self.assertTrue(payload["runtime"]["valid"])


if __name__ == "__main__":
    unittest.main()
