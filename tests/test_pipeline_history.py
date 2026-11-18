#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pipeline.history 的事件、冲突、撤销、快照与加载测试."""
import json
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from pipeline.history import ConflictError, PipelineError, PipelineHistory  # noqa: E402
from pipeline.model import PipelineState  # noqa: E402


def ev(op, node=None, body=None):
    """构造客户端事件（不带 seq/ts/actor，由 append 分配）."""
    event = {"op": op}
    if node is not None:
        event["id"] = node
    if body is not None:
        event["body"] = body
    return event


def device_body(label="dev", **extra):
    body = {
        "label": label,
        "driver": "openocd",
        "connection": {},
        "profile": "",
        "enabled": True,
        "color": "",
    }
    body.update(extra)
    return body


def signal_body(device="dev_a", label="rpm", addr=0x20000000, **extra):
    body = {
        "device": device,
        "label": label,
        "symbol": "rpm",
        "addr": addr,
        "decode": {"size": 4, "signed": False, "float": False},
        "rate": 100.0,
        "enabled": True,
    }
    body.update(extra)
    return body


class HistoryTestCase(unittest.TestCase):
    snapshot_every = 200
    keep_events = 1000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "runtime")
        self.h = self.new_history()

    def new_history(self):
        return PipelineHistory(self.root, snapshot_every=self.snapshot_every,
                               keep_events=self.keep_events)


class AddReloadTest(HistoryTestCase):
    def test_add_devices_and_signal_seq_and_reload(self):
        result = self.h.append([
            ev("device.add", "dev_a", device_body("A")),
            ev("device.add", "dev_b", device_body("B")),
            ev("signal.add", "sig_rpm", signal_body()),
        ])

        self.assertTrue(result["ok"])
        self.assertEqual(result["seq"], 3)
        self.assertEqual([item["seq"] for item in result["events"]], [1, 2, 3])
        self.assertEqual([item["actor"] for item in result["events"]], ["api"] * 3)
        self.assertTrue(all(item["ts"] for item in result["events"]))
        self.assertEqual([item["prev"] for item in result["events"]], [None, None, None])

        self.assertEqual(self.h.seq, 3)
        self.assertIsInstance(self.h.state, PipelineState)
        self.assertEqual(set(self.h.state.devices), {"dev_a", "dev_b"})
        self.assertEqual(self.h.state.signals["sig_rpm"].addr, 0x20000000)
        self.assertEqual(self.h.state.signals["sig_rpm"].device, "dev_a")

        expected = self.h.state.to_dict()
        reloaded = self.new_history()
        self.assertEqual(reloaded.seq, 3)
        self.assertEqual(reloaded.state.to_dict(), expected)
        self.assertEqual([item["seq"] for item in reloaded.history()], [1, 2, 3])


class UndoTest(HistoryTestCase):
    def test_update_undo_restores_old_value(self):
        self.h.append([ev("device.add", "dev_a", device_body("old"))])
        self.h.append([ev("device.update", "dev_a", {"label": "new"})])
        self.assertEqual(self.h.state.devices["dev_a"].label, "new")

        result = self.h.undo(2)

        self.assertTrue(result["ok"])
        self.assertEqual(result["seq"], 3)
        undo_event = result["events"][0]
        self.assertEqual(undo_event["op"], "device.update")
        self.assertEqual(undo_event["body"], {"label": "old"})
        self.assertIsInstance(undo_event["prev"], dict)
        self.assertEqual(undo_event["prev"]["label"], "new")
        self.assertEqual(self.h.state.devices["dev_a"].label, "old")
        self.assertEqual([item["seq"] for item in self.h.history()], [1, 2, 3])
        self.assertEqual(self.new_history().state.devices["dev_a"].label, "old")

    def test_remove_undo_restores_node_from_prev(self):
        self.h.append([ev("device.add", "dev_a",
                          device_body("A", connection={"serial": "X"}))])
        self.h.append([ev("device.remove", "dev_a", {})])
        self.assertNotIn("dev_a", self.h.state.devices)

        result = self.h.undo(2)

        self.assertEqual(result["events"][0]["op"], "device.add")
        restored = self.h.state.devices["dev_a"]
        self.assertEqual(restored.label, "A")
        self.assertEqual(restored.connection, {"serial": "X"})
        self.assertEqual(self.new_history().state.devices["dev_a"].label, "A")

    def test_setting_update_undo_restores_previous_settings(self):
        self.h.append([ev("setting.update", body={"display_rate": 30})])
        self.assertEqual(self.h.state.settings["display_rate"], 30)

        result = self.h.undo(1)

        self.assertEqual(result["events"][0]["op"], "setting.update")
        self.assertEqual(self.h.state.settings["display_rate"], 60)


class ConflictTest(HistoryTestCase):
    def test_same_id_same_field_conflict_keeps_state(self):
        self.h.append([ev("device.add", "dev_a", device_body("base"))])
        self.h.append([ev("device.update", "dev_a", {"label": "A"})], base_seq=1)
        before = self.h.state.to_dict()

        with self.assertRaises(ConflictError) as caught:
            self.h.append([ev("device.update", "dev_a", {"label": "B"})],
                          base_seq=1, actor="tab-B")

        self.assertIsInstance(caught.exception, PipelineError)
        self.assertEqual(caught.exception.conflict, {
            "id": "dev_a",
            "path": "label",
            "server": "A",
            "client": "B",
            "event_seq": 2,
        })
        self.assertEqual(self.h.seq, 2)
        self.assertEqual(self.h.state.to_dict(), before)
        self.assertEqual(len(self.h.history()), 2)

    def test_different_id_with_stale_base_merges(self):
        self.h.append([
            ev("device.add", "dev_a", device_body("A")),
            ev("device.add", "dev_b", device_body("B")),
        ])
        self.h.append([ev("device.update", "dev_a", {"label": "A2"})], base_seq=2)

        result = self.h.append(
            [ev("device.update", "dev_b", {"label": "B2"})], base_seq=2)

        self.assertEqual(result["seq"], 4)
        self.assertEqual(self.h.state.devices["dev_a"].label, "A2")
        self.assertEqual(self.h.state.devices["dev_b"].label, "B2")

    def test_same_id_different_field_merges(self):
        self.h.append([ev("device.add", "dev_a", device_body("A"))])
        self.h.append([ev("device.update", "dev_a", {"label": "A2"})], base_seq=1)

        result = self.h.append(
            [ev("device.update", "dev_a", {"color": "#ff0000"})], base_seq=1)

        self.assertEqual(result["seq"], 3)
        self.assertEqual(self.h.state.devices["dev_a"].label, "A2")
        self.assertEqual(self.h.state.devices["dev_a"].color, "#ff0000")

    def test_undo_conflicts_when_later_event_changed_same_field(self):
        self.h.append([ev("device.add", "dev_a", device_body("A"))])
        self.h.append([ev("device.update", "dev_a", {"label": "B"})])
        self.h.append([ev("device.update", "dev_a", {"label": "C"})])

        with self.assertRaises(ConflictError) as caught:
            self.h.undo(2)

        self.assertEqual(caught.exception.conflict["id"], "dev_a")
        self.assertEqual(caught.exception.conflict["path"], "label")
        self.assertEqual(caught.exception.conflict["server"], "C")
        self.assertEqual(caught.exception.conflict["client"], "A")
        self.assertEqual(caught.exception.conflict["event_seq"], 3)
        self.assertEqual(self.h.state.devices["dev_a"].label, "C")
        self.assertEqual(self.h.seq, 3)

    def test_undo_missing_seq_raises_key_error(self):
        with self.assertRaises(KeyError):
            self.h.undo(99)


class ValidationTest(HistoryTestCase):
    def test_unknown_device_profile_raises_value_error(self):
        self.h.append([ev("device.add", "dev_a", device_body("A"))])
        before = self.h.state.to_dict()

        with self.assertRaises(ValueError) as caught:
            self.h.append([ev("device.profile", "dev_missing", {"profile": "p"})])

        self.assertNotIsInstance(caught.exception, ConflictError)
        self.assertIn("dev_missing", str(caught.exception))
        self.assertEqual(self.h.seq, 1)
        self.assertEqual(self.h.state.to_dict(), before)
        self.assertEqual([item["seq"] for item in self.h.history()], [1])

    def test_invalid_batch_does_not_partially_apply(self):
        self.h.append([ev("device.add", "dev_a", device_body("A"))])

        with self.assertRaises(ValueError):
            self.h.append([
                ev("device.add", "dev_b", device_body("B")),
                ev("signal.update", "sig_missing", {"rate": 5}),
            ])

        self.assertNotIn("dev_b", self.h.state.devices)
        self.assertEqual(self.h.seq, 1)
        self.assertEqual([item["seq"] for item in self.h.history()], [1])

    def test_unknown_op_is_value_error(self):
        with self.assertRaises(ValueError):
            self.h.append([ev("bogus.op", "x", {})])
        self.assertEqual(self.h.seq, 0)
        self.assertEqual(self.h.history(), [])


class SnapshotTest(HistoryTestCase):
    snapshot_every = 3

    def test_snapshot_then_log_tail_reload(self):
        self.h.append([
            ev("device.add", "dev_a", device_body("A")),
            ev("device.add", "dev_b", device_body("B")),
            ev("signal.add", "sig_rpm", signal_body()),
        ])

        self.assertTrue(os.path.exists(self.h.snapshot_path))
        with open(self.h.snapshot_path, "r", encoding="utf-8") as handle:
            snapshot = json.load(handle)
        self.assertEqual(snapshot["seq"], 3)
        self.assertEqual(set(snapshot["state"]["devices"]), {"dev_a", "dev_b"})

        with open(self.h.log_path, "r", encoding="utf-8") as handle:
            lines = [line for line in handle if line.strip()]
        self.assertEqual(len(lines), 3)

        # 快照之后再来一条：reload 只回放日志里 seq > snapshot.seq 的部分
        self.h.append([ev("device.update", "dev_a", {"label": "A2"})])

        reloaded = self.new_history()
        self.assertEqual(reloaded.seq, 4)
        self.assertEqual(reloaded.state.devices["dev_a"].label, "A2")
        self.assertEqual(reloaded.state.devices["dev_b"].label, "B")
        self.assertEqual([item["seq"] for item in reloaded.history()], [1, 2, 3, 4])


class ExplicitSnapshotTest(HistoryTestCase):
    def test_snapshot_and_reload_methods(self):
        self.h.append([
            ev("device.add", "dev_a", device_body("A")),
            ev("device.add", "dev_b", device_body("B")),
        ])

        self.h.snapshot()
        self.assertTrue(os.path.exists(self.h.snapshot_path))
        expected = self.h.state.to_dict()

        self.h.reload()
        self.assertEqual(self.h.seq, 2)
        self.assertEqual(self.h.state.to_dict(), expected)
        self.assertEqual([item["seq"] for item in self.h.history()], [1, 2])


class BoundedLogTest(HistoryTestCase):
    snapshot_every = 2
    keep_events = 4

    def test_snapshot_keeps_log_bounded(self):
        for index in range(6):
            self.h.append([ev("device.add", "dev_%d" % index,
                              device_body("D%d" % index))])

        with open(self.h.log_path, "r", encoding="utf-8") as handle:
            lines = [line for line in handle if line.strip()]
        self.assertLessEqual(len(lines), self.keep_events)

        reloaded = self.new_history()
        self.assertEqual(reloaded.seq, 6)
        self.assertEqual(len(reloaded.state.devices), 6)
        self.assertEqual([item["seq"] for item in reloaded.history()], [3, 4, 5, 6])


class HistoryQueryTest(HistoryTestCase):
    def test_since_and_limit_filter(self):
        for index in range(5):
            self.h.append([ev("device.add", "dev_%d" % index,
                              device_body("D%d" % index))])

        self.assertEqual([item["seq"] for item in self.h.history()], [1, 2, 3, 4, 5])
        self.assertEqual([item["seq"] for item in self.h.history(since=2)], [3, 4, 5])
        self.assertEqual(
            [item["seq"] for item in self.h.history(since=2, limit=2)], [3, 4])
        self.assertEqual(self.h.history(since=5), [])
        self.assertEqual(self.h.history(limit=0), [])

        only = self.h.history(since=1, limit=1)
        self.assertEqual(only[0]["seq"], 2)
        self.assertIn("prev", only[0])
        self.assertIsNone(only[0]["prev"])


class PrevLogTest(HistoryTestCase):
    def test_add_prev_none_and_update_prev_is_old_node(self):
        self.h.append([ev("device.add", "dev_a", device_body("A"))])
        self.h.append([ev("device.update", "dev_a", {"label": "B"})])

        with open(self.h.log_path, "r", encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle if line.strip()]

        self.assertIsNone(lines[0]["prev"])
        self.assertEqual(lines[1]["prev"]["id"], "dev_a")
        self.assertEqual(lines[1]["prev"]["label"], "A")
        self.assertEqual(lines[1]["prev"]["driver"], "openocd")


class CorruptionTest(HistoryTestCase):
    def test_corrupt_log_lines_are_skipped_and_recorded(self):
        self.h.append([ev("device.add", "dev_a", device_body("A"))])
        with open(self.h.log_path, "a", encoding="utf-8") as handle:
            handle.write("{not json}\n")
            handle.write(json.dumps({
                "seq": 2, "op": "signal.add", "id": "sig_x", "body": {},
            }) + "\n")
            handle.write("[]\n")
            handle.write(json.dumps({
                "seq": "bad", "op": "device.add", "id": "dev_b",
            }) + "\n")

        reloaded = self.new_history()

        self.assertEqual(reloaded.seq, 2)
        self.assertIn("dev_a", reloaded.state.devices)
        self.assertIn("sig_x", reloaded.state.signals)
        self.assertNotIn("dev_b", reloaded.state.devices)
        self.assertEqual([item["seq"] for item in reloaded.history()], [1, 2])
        self.assertEqual(len(reloaded.load_errors), 3)
        self.assertTrue(all("line" in item for item in reloaded.load_errors))


class ThreadSafetyTest(HistoryTestCase):
    def test_concurrent_appends_are_serialized(self):
        errors = []
        barrier = threading.Barrier(4)

        def worker(worker_id):
            barrier.wait()
            try:
                for index in range(5):
                    self.h.append([
                        ev("device.add", "dev_%d_%d" % (worker_id, index),
                           device_body("d%d%d" % (worker_id, index))),
                    ])
            except Exception as exc:  # 主线程统一断言，避免线程里静默吞错
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,))
                   for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)

        self.assertEqual(errors, [])
        self.assertEqual(self.h.seq, 20)
        self.assertEqual(len(self.h.state.devices), 20)
        self.assertEqual([item["seq"] for item in self.h.history(limit=100)],
                         list(range(1, 21)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
