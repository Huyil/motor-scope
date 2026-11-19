#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P2 端到端（无 HTTP）：真实 PipelineHistory + API 适配层。"""
import tempfile
import unittest

from pipeline import api
from pipeline.history import ConflictError, PipelineHistory


class App:
    def __init__(self, hist):
        self.manager = None
        self.signal_flags = {}
        self.pipeline_history = hist


def seed(hist):
    hist.append([
        {"op": "device.add", "id": "dev_a", "body": {
            "label": "主控", "driver": "sim", "profile": "CW32L011"}},
        {"op": "signal.add", "id": "sig_a", "body": {
            "device": "dev_a", "label": "motor.rpm", "symbol": "motor.rpm",
            "addr": 0x20000000, "rate": 200}},
    ], actor="test")


class AppendFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ms-pipeline-flow-")
        self.hist = PipelineHistory(self.tmp.name)
        seed(self.hist)
        self.app = App(self.hist)

    def tearDown(self):
        self.tmp.cleanup()

    def test_log_payload_and_append(self):
        payload = api.pipeline_payload(self.app)
        self.assertEqual(payload["mode"], "log")
        self.assertEqual(payload["seq"], 2)
        self.assertEqual(payload["state"]["signals"]["sig_a"]["rate"], 200)

        out = api.pipeline_append_payload(self.app, {
            "base_seq": 2, "actor": "tab-A",
            "events": [{"op": "signal.update", "id": "sig_a",
                        "body": {"rate": 100}}]})
        self.assertEqual(out["seq"], 3)
        self.assertEqual(out["state"]["signals"]["sig_a"]["rate"], 100)
        self.assertEqual(out["append"]["seq"], 3)

    def test_stale_same_field_conflicts(self):
        api.pipeline_append_payload(self.app, {
            "base_seq": 2, "actor": "tab-A",
            "events": [{"op": "signal.update", "id": "sig_a",
                        "body": {"rate": 100}}]})
        with self.assertRaises(ConflictError) as ctx:
            api.pipeline_append_payload(self.app, {
                "base_seq": 2, "actor": "tab-B",
                "events": [{"op": "signal.update", "id": "sig_a",
                            "body": {"rate": 50}}]})
        self.assertEqual(ctx.exception.conflict["id"], "sig_a")
        self.assertEqual(ctx.exception.conflict["path"], "rate")
        self.assertEqual(self.hist.seq, 3)
        self.assertEqual(self.hist.state.signals["sig_a"].rate, 100)

    def test_stale_different_field_merges(self):
        api.pipeline_append_payload(self.app, {
            "base_seq": 2, "actor": "tab-A",
            "events": [{"op": "signal.update", "id": "sig_a",
                        "body": {"rate": 100}}]})
        out = api.pipeline_append_payload(self.app, {
            "base_seq": 2, "actor": "tab-B",
            "events": [{"op": "signal.update", "id": "sig_a",
                        "body": {"enabled": False}}]})
        self.assertEqual(out["seq"], 4)
        self.assertEqual(out["state"]["signals"]["sig_a"]["rate"], 100)
        self.assertFalse(out["state"]["signals"]["sig_a"]["enabled"])

    def test_undo(self):
        out = api.pipeline_append_payload(self.app, {
            "base_seq": 2, "actor": "tab-A",
            "events": [{"op": "signal.update", "id": "sig_a",
                        "body": {"rate": 100}}]})
        seq = out["seq"]
        undone = api.pipeline_undo_payload(self.app, {"seq": seq, "actor": "tab-A"})
        self.assertEqual(undone["state"]["signals"]["sig_a"]["rate"], 200)
        self.assertEqual(undone["seq"], seq + 1)


if __name__ == "__main__":
    unittest.main()
