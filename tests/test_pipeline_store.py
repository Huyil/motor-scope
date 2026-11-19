#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SampleStore：块、环形缓冲、游标、overrun（纯内存，不碰硬件）。"""
from __future__ import annotations

import threading
import unittest

from pipeline.store import Cursor, SampleBlock, SampleStore


def block(device="dev_a", seq=1, t0_ms=0.0, dt_us=1000,
          signals=None, values=None):
    signals = ["sig_a"] if signals is None else signals
    values = [[seq]] if values is None else values
    return SampleBlock(device=device, seq=seq, t0_ms=t0_ms, dt_us=dt_us,
                       signals=signals, values=values)


class SampleBlockTest(unittest.TestCase):
    def test_roundtrip(self):
        b = block(seq=7, t0_ms=12.5, dt_us=5000,
                  signals=["sig_rpm", "sig_iq"], values=[[1, 2], [3, 4]])
        data = b.to_dict()
        self.assertEqual(data["device"], "dev_a")
        self.assertEqual(data["seq"], 7)
        self.assertEqual(data["t0_ms"], 12.5)
        self.assertEqual(data["dt_us"], 5000)
        self.assertEqual(data["signals"], ["sig_rpm", "sig_iq"])
        self.assertEqual(data["values"], [[1, 2], [3, 4]])
        self.assertEqual(SampleBlock.from_dict(data), b)

    def test_from_dict_tolerates_missing(self):
        b = SampleBlock.from_dict({"device": "dev_a", "seq": 1})
        self.assertEqual(b.signals, [])
        self.assertEqual(b.values, [])
        self.assertEqual(b.t0_ms, 0.0)
        self.assertEqual(b.dt_us, 0)

    def test_values_must_match_signals(self):
        with self.assertRaises(ValueError):
            SampleBlock("dev_a", 1, 0.0, 1000, ["a", "b"], [[1]])
        with self.assertRaises(ValueError):
            SampleBlock.from_dict({"device": "dev_a", "seq": 1,
                                   "signals": ["a"], "values": []})

    def test_values_are_copied(self):
        values = [[1], [2]]
        b = SampleBlock("dev_a", 1, 0.0, 1000, ["a", "b"], values)
        values[0][0] = 99
        self.assertEqual(b.values, [[1], [2]])
        data = b.to_dict()
        data["values"][0][0] = 42
        self.assertEqual(b.values, [[1], [2]])


class SampleStoreTest(unittest.TestCase):
    def test_append_latest(self):
        store = SampleStore()
        self.assertIsNone(store.latest("dev_a"))
        store.append(block(seq=1))
        store.append(block(seq=2))
        self.assertEqual(store.latest("dev_a").seq, 2)
        self.assertIsNone(store.latest("dev_b"))

    def test_read_since(self):
        store = SampleStore()
        for i in range(1, 6):
            store.append(block(seq=i))
        blocks, overrun = store.read_since("dev_a", 2)
        self.assertFalse(overrun)
        self.assertEqual([b.seq for b in blocks], [3, 4, 5])
        blocks, overrun = store.read_since("dev_a", 5)
        self.assertEqual(blocks, [])
        self.assertFalse(overrun)
        blocks, overrun = store.read_since("dev_a", 0, limit=2)
        self.assertEqual([b.seq for b in blocks], [1, 2])
        self.assertFalse(overrun)

    def test_ring_eviction_and_overrun(self):
        store = SampleStore(ring_size=3)
        for i in range(1, 6):
            store.append(block(seq=i))
        self.assertEqual(store.latest("dev_a").seq, 5)
        blocks, overrun = store.read_since("dev_a", 0)
        self.assertTrue(overrun)
        self.assertEqual([b.seq for b in blocks], [3, 4, 5])
        # seq == oldest-1：下一块正好是最老块，没有丢块
        blocks, overrun = store.read_since("dev_a", 2)
        self.assertFalse(overrun)
        self.assertEqual([b.seq for b in blocks], [3, 4, 5])
        # seq == oldest-2：seq 3 已被淘汰，必须报 overrun
        blocks, overrun = store.read_since("dev_a", 1)
        self.assertTrue(overrun)
        self.assertEqual([b.seq for b in blocks], [3, 4, 5])
        # overrun 与 limit 同时生效：从最老块开始截断
        blocks, overrun = store.read_since("dev_a", 0, limit=1)
        self.assertTrue(overrun)
        self.assertEqual([b.seq for b in blocks], [3])

    def test_stats(self):
        store = SampleStore(ring_size=2)
        for i in range(1, 4):
            store.append(block(seq=i))
        stats = store.stats()["dev_a"]
        self.assertEqual(stats["count"], 3)
        self.assertEqual(stats["oldest_seq"], 2)
        self.assertEqual(stats["latest_seq"], 3)
        self.assertEqual(stats["overrun"], 0)
        store.read_since("dev_a", 0)
        self.assertEqual(store.stats()["dev_a"]["overrun"], 1)

    def test_seq_must_increase(self):
        store = SampleStore()
        store.append(block(seq=1))
        with self.assertRaises(ValueError):
            store.append(block(seq=1))
        with self.assertRaises(ValueError):
            store.append(block(seq=0))
        store.append(block(seq=3))  # 允许跳号
        self.assertEqual(store.latest("dev_a").seq, 3)

    def test_seq_starts_at_one(self):
        store = SampleStore()
        with self.assertRaises(ValueError):
            store.append(block(seq=0))
        store.append(block(seq=1))

    def test_devices_are_independent(self):
        store = SampleStore()
        store.append(block(device="dev_a", seq=1))
        store.append(block(device="dev_b", seq=1))
        store.append(block(device="dev_a", seq=2))
        self.assertEqual(store.latest("dev_a").seq, 2)
        self.assertEqual(store.latest("dev_b").seq, 1)
        self.assertEqual(set(store.stats()), {"dev_a", "dev_b"})

    def test_cursor_advances(self):
        store = SampleStore()
        for i in range(1, 4):
            store.append(block(seq=i))
        cur = store.cursor("ui", "dev_a")
        self.assertEqual(cur.next_seq, 0)
        blocks, overrun = cur.read(store)
        self.assertEqual([b.seq for b in blocks], [1, 2, 3])
        self.assertFalse(overrun)
        self.assertEqual(cur.next_seq, 3)
        blocks, overrun = cur.read(store)
        self.assertEqual(blocks, [])
        self.assertFalse(overrun)
        store.append(block(seq=4))
        blocks, overrun = cur.read(store)
        self.assertEqual([b.seq for b in blocks], [4])
        self.assertEqual(cur.next_seq, 4)

    def test_cursor_reset(self):
        store = SampleStore()
        for i in range(1, 4):
            store.append(block(seq=i))
        cur = store.cursor("ui", "dev_a")
        cur.read(store)
        cur.reset()
        self.assertEqual(cur.next_seq, 0)
        self.assertFalse(cur.overrun)
        blocks, _ = cur.read(store)
        self.assertEqual([b.seq for b in blocks], [1, 2, 3])
        cur.reset(2)
        blocks, _ = cur.read(store)
        self.assertEqual([b.seq for b in blocks], [3])

    def test_cursor_overrun_latches(self):
        store = SampleStore(ring_size=2)
        cur = store.cursor("ui", "dev_a")
        for i in range(1, 6):
            store.append(block(seq=i))
        blocks, overrun = cur.read(store)
        self.assertTrue(overrun)
        self.assertTrue(cur.overrun)
        self.assertEqual([b.seq for b in blocks], [4, 5])
        self.assertEqual(cur.next_seq, 5)
        blocks, overrun = cur.read(store)
        self.assertFalse(overrun)       # 本次没有新的丢块
        self.assertTrue(cur.overrun)    # 粘滞状态保持
        cur.reset()
        self.assertFalse(cur.overrun)

    def test_cursor_start_seq(self):
        store = SampleStore()
        for i in range(1, 4):
            store.append(block(seq=i))
        cur = store.cursor("rec", "dev_a", start_seq=store.latest_seq("dev_a"))
        self.assertEqual(cur.next_seq, 3)
        self.assertEqual(cur.read(store), ([], False))
        store.append(block(seq=4))
        blocks, _ = cur.read(store)
        self.assertEqual([b.seq for b in blocks], [4])

    def test_clear(self):
        store = SampleStore()
        store.append(block(device="dev_a", seq=1))
        store.append(block(device="dev_b", seq=1))
        store.clear("dev_a")
        self.assertIsNone(store.latest("dev_a"))
        self.assertEqual(store.latest("dev_b").seq, 1)
        self.assertEqual(set(store.stats()), {"dev_b"})
        store.clear()
        self.assertEqual(store.stats(), {})
        self.assertEqual(store.read_since("dev_b", 0), ([], False))

    def test_unknown_device(self):
        store = SampleStore()
        self.assertIsNone(store.latest("nope"))
        self.assertEqual(store.read_since("nope", 0), ([], False))
        self.assertEqual(store.stats(), {})

    def test_append_dict(self):
        store = SampleStore()
        store.append({"device": "dev_a", "seq": 1, "t0_ms": 1.0,
                      "dt_us": 1000, "signals": ["a"], "values": [[1]]})
        self.assertEqual(store.latest("dev_a").seq, 1)

    def test_append_rejects_bad_input(self):
        store = SampleStore()
        with self.assertRaises(TypeError):
            store.append(object())
        with self.assertRaises(ValueError):
            store.append(block(device="", seq=1))

    def test_ring_size_must_be_positive(self):
        with self.assertRaises(ValueError):
            SampleStore(ring_size=0)

    def test_thread_safety(self):
        store = SampleStore(ring_size=10000)
        errors = []

        def writer(index):
            try:
                for seq in range(1, 101):
                    store.append(block(device="dev_%d" % index, seq=seq))
            except Exception as exc:  # pragma: no cover - 失败时给断言用
                errors.append(exc)

        def reader():
            try:
                for _ in range(100):
                    store.latest("dev_0")
                    store.read_since("dev_0", 0, limit=10)
                    store.stats()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        threads += [threading.Thread(target=reader) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        stats = store.stats()
        self.assertEqual(len(stats), 4)
        for i in range(4):
            self.assertEqual(stats["dev_%d" % i]["count"], 100)
            self.assertEqual(stats["dev_%d" % i]["latest_seq"], 100)


if __name__ == "__main__":
    unittest.main()
