#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Recorder：meta 冻结、无损 JSONL、overrun 记录（不碰硬件）。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from pipeline.recorder import Recording, Recorder
from pipeline.store import SampleBlock, SampleStore


def block(device="dev_a", seq=1, t0_ms=0.0, dt_us=1000,
          signals=None, values=None):
    signals = ["sig_a"] if signals is None else signals
    values = [[seq]] if values is None else values
    return SampleBlock(device=device, seq=seq, t0_ms=t0_ms, dt_us=dt_us,
                       signals=signals, values=values)


def read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def read_text(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


class RecordingTest(unittest.TestCase):
    def test_to_dict(self):
        rec = Recording(
            id="rec_x", created_at="2026-01-01T00:00:00+08:00",
            pipeline_seq=3, runtime_seq=4,
            signals=[{"id": "sig_a"}],
            filters=[{"id": "flt_a", "version": 2}],
            path="/tmp/rec_x")
        data = rec.to_dict()
        self.assertEqual(data["id"], "rec_x")
        self.assertEqual(data["created_at"], "2026-01-01T00:00:00+08:00")
        self.assertEqual(data["pipeline_seq"], 3)
        self.assertEqual(data["runtime_seq"], 4)
        self.assertEqual(data["signals"], [{"id": "sig_a"}])
        self.assertEqual(data["filters"], [{"id": "flt_a", "version": 2}])
        self.assertEqual(data["path"], "/tmp/rec_x")


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.store = SampleStore()
        self.rec = Recorder(self.root)

    def tearDown(self):
        self.rec.stop()
        self._tmp.cleanup()

    def meta_path(self, rec):
        return os.path.join(rec.path, "meta.json")

    def test_start_writes_frozen_meta(self):
        meta = {
            "pipeline_seq": 7, "runtime_seq": 7,
            "signals": [{"id": "sig_a", "name": "转速",
                         "decode": {"size": 4}}],
            "filters": [{"id": "flt_a", "version": 3,
                         "ops": [{"op": "scale", "k": 0.1}]}],
            "devices": ["dev_a"],
        }
        rec = self.rec.start(self.store, meta)
        self.assertTrue(self.rec.active)
        self.assertTrue(rec.id.startswith("rec_"))
        self.assertTrue(os.path.isdir(rec.path))
        before = read_json(self.meta_path(rec))
        self.assertEqual(before["pipeline_seq"], 7)
        self.assertEqual(before["runtime_seq"], 7)
        self.assertEqual(before["signals"], meta["signals"])
        self.assertEqual(before["filters"], meta["filters"])
        self.assertEqual(before["devices"], ["dev_a"])
        self.assertEqual(before["overruns"], [])
        self.assertNotIn("stopped_at", before)

        self.store.append(block(seq=1))
        self.rec.pump()
        after = read_json(self.meta_path(rec))
        for key in ("id", "created_at", "pipeline_seq", "runtime_seq",
                    "signals", "filters", "devices"):
            self.assertEqual(after[key], before[key])

        self.rec.stop()
        final = read_json(self.meta_path(rec))
        self.assertIn("stopped_at", final)
        for key in ("id", "created_at", "pipeline_seq", "runtime_seq",
                    "signals", "filters", "devices"):
            self.assertEqual(final[key], before[key])
        self.assertFalse(self.rec.active)

    def test_pump_writes_every_block(self):
        rec = self.rec.start(self.store, {"devices": ["dev_a"]})
        blocks = [block(seq=i, t0_ms=i * 5.0) for i in range(1, 4)]
        for item in blocks:
            self.store.append(item)
        self.assertEqual(self.rec.pump(), 3)
        self.assertEqual(self.rec.pump(), 0)
        lines = read_text(os.path.join(rec.path, "dev_a.jsonl")).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual([json.loads(line) for line in lines],
                         [item.to_dict() for item in blocks])

    def test_pump_does_not_record_before_start(self):
        self.store.append(block(seq=1))
        self.store.append(block(seq=2))
        rec = self.rec.start(self.store, {"devices": ["dev_a"]})
        self.store.append(block(seq=3))
        self.assertEqual(self.rec.pump(), 1)
        lines = read_text(os.path.join(rec.path, "dev_a.jsonl")).splitlines()
        self.assertEqual([json.loads(line)["seq"] for line in lines], [3])

    def test_stop_then_load(self):
        rec = self.rec.start(self.store, {"devices": ["dev_a", "dev_b"]})
        for i in range(1, 4):
            self.store.append(block(device="dev_a", seq=i))
        for i in range(1, 3):
            self.store.append(block(device="dev_b", seq=i))
        self.rec.pump()
        self.rec.stop()
        loaded, data = self.rec.load(rec.id)
        self.assertEqual(loaded.id, rec.id)
        self.assertEqual(loaded.pipeline_seq, rec.pipeline_seq)
        self.assertEqual([item.seq for item in data["dev_a"]], [1, 2, 3])
        self.assertEqual([item.seq for item in data["dev_b"]], [1, 2])
        self.assertEqual(data["dev_a"][0].to_dict(), block(seq=1).to_dict())

    def test_load_keeps_empty_devices(self):
        rec = self.rec.start(self.store, {"devices": ["dev_a", "dev_b"]})
        self.store.append(block(device="dev_a", seq=1))
        self.rec.pump()
        self.rec.stop()
        _, data = self.rec.load(rec.id)
        self.assertEqual(data["dev_a"][0].seq, 1)
        self.assertEqual(data["dev_b"], [])

    def test_list(self):
        rec = self.rec.start(self.store, {"devices": []})
        self.rec.stop()
        items = self.rec.list()
        self.assertEqual([item.id for item in items], [rec.id])
        self.assertEqual(items[0].path, rec.path)

    def test_overrun_is_recorded(self):
        self.store = SampleStore(ring_size=2)
        rec = self.rec.start(self.store, {"devices": ["dev_a"]})
        for i in range(1, 6):
            self.store.append(block(seq=i))
        self.assertEqual(self.rec.pump(), 2)
        meta = read_json(self.meta_path(rec))
        self.assertEqual(len(meta["overruns"]), 1)
        self.assertEqual(meta["overruns"][0]["device"], "dev_a")
        self.assertEqual(meta["overruns"][0]["dropped"], 3)
        self.assertEqual(self.rec.stats()["overruns"], 1)

    def test_empty_store_pump_returns_zero(self):
        self.rec.start(self.store, {"devices": ["dev_a"]})
        self.assertEqual(self.rec.pump(), 0)

    def test_duplicate_start_ids_differ(self):
        first = self.rec.start(self.store, {"devices": []})
        self.rec.stop()
        second = self.rec.start(self.store, {"devices": []})
        self.rec.stop()
        self.assertNotEqual(first.id, second.id)
        self.assertTrue(os.path.isdir(first.path))
        self.assertTrue(os.path.isdir(second.path))

    def test_two_recorders_same_root(self):
        other = Recorder(self.root)
        self.addCleanup(other.stop)
        first = self.rec.start(self.store, {"devices": []})
        second = other.start(self.store, {"devices": []})
        other.stop()
        self.assertNotEqual(first.id, second.id)

    def test_start_while_active_raises(self):
        self.rec.start(self.store, {"devices": []})
        with self.assertRaises(RuntimeError):
            self.rec.start(self.store, {"devices": []})

    def test_pump_after_stop_raises(self):
        self.rec.start(self.store, {"devices": []})
        self.rec.stop()
        with self.assertRaises(RuntimeError):
            self.rec.pump()

    def test_stop_is_idempotent(self):
        self.rec.start(self.store, {"devices": []})
        self.assertIsNotNone(self.rec.stop())
        self.assertIsNone(self.rec.stop())

    def test_load_missing_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.rec.load("rec_20260101_000000")

    def test_load_corrupt_meta_raises(self):
        rec = self.rec.start(self.store, {"devices": []})
        self.rec.stop()
        with open(self.meta_path(rec), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(ValueError):
            self.rec.load(rec.id)

    def test_load_rejects_path_traversal(self):
        with self.assertRaises(ValueError):
            self.rec.load("../etc")

    def test_ensure_ascii_false(self):
        rec = self.rec.start(self.store, {
            "devices": ["dev_a"],
            "signals": [{"id": "sig_a", "name": "转速"}],
        })
        self.store.append(block(seq=1, signals=["转速"], values=[[1]]))
        self.rec.pump()
        self.assertIn("转速", read_text(self.meta_path(rec)))
        self.assertIn("转速", read_text(os.path.join(rec.path, "dev_a.jsonl")))

    def test_stats(self):
        rec = self.rec.start(self.store, {"devices": ["dev_a"]})
        stats = self.rec.stats()
        self.assertTrue(stats["active"])
        self.assertEqual(stats["id"], rec.id)
        self.assertEqual(stats["blocks"], 0)
        self.assertEqual(stats["pumps"], 0)
        self.assertEqual(stats["devices"]["dev_a"]["next_seq"], 0)
        self.store.append(block(seq=1))
        self.rec.pump()
        stats = self.rec.stats()
        self.assertEqual(stats["blocks"], 1)
        self.assertEqual(stats["pumps"], 1)
        self.assertEqual(stats["devices"]["dev_a"]["blocks"], 1)
        self.assertEqual(stats["devices"]["dev_a"]["next_seq"], 1)
        self.rec.stop()
        self.assertFalse(self.rec.stats()["active"])
        self.assertEqual(self.rec.stats()["id"], rec.id)


if __name__ == "__main__":
    unittest.main()
