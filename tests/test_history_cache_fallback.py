#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""越界回看：内存环形缓冲不够时，/api/history 自动从录制缓存补前面那段。

现场反复出现的问题：脚本按 t 往回翻，翻过内存缓冲就只剩空数组，看起来像
“服务端把数据丢了”。缓存开着的时候不该有这堵墙。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import scope_server  # noqa: E402
from record_cache import RecordCache  # noqa: E402


def _sig(key, addr):
    return scope_server.Signal({"id": key.split("::")[-1], "name": key, "addr": addr,
                                "size": 4, "source": key.split("::")[0], "key": key})


class HistoryCacheFallbackTest(unittest.TestCase):
    """内存只留 1000 点（最小容量），缓存留全部，模拟“翻过缓冲要接着读”。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ms-hist-cache-")
        self.cache = RecordCache(self.tmp, limit_bytes=32 * 1024 * 1024,
                                 block_points=200, enabled=True, flush_seconds=0.05)
        self.sampler = scope_server.Sampler(scope_server.Hub(), cache=self.cache,
                                            history_points=1000)
        self.sigs = [_sig("a::x", 0x20000000), _sig("b::y", 0x40000000)]
        self.sampler.set_signals(self.sigs, 100.0)

    def tearDown(self):
        try:
            self.cache.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _feed(self, start_ms, count, dt=10.0, cache=True, memory=True):
        for i in range(count):
            t = start_ms + i * dt
            vals = [round(t), round(t) + 1]
            if cache:
                self.cache.append(t, vals)
            if memory:
                self.sampler.history.append([t, vals])
                self.sampler.last_t = t
        if cache:
            self.assertTrue(self.cache.flush(3.0))

    def test_old_window_comes_from_cache(self):
        self._feed(1000.0, 2500)          # 1000..25990 ms，内存只留最后 1000 点
        rows, origin = self.sampler.history_snapshot_ext(25.0)
        self.assertEqual(origin, "mixed")
        self.assertGreater(len(rows), len(self.sampler.history))
        stamps = [r[0] for r in rows]
        self.assertEqual(stamps, sorted(stamps), "拼接后时间必须单调")
        self.assertLessEqual(rows[0][0], self.sampler.history[0][0])
        self.assertGreaterEqual(rows[0][0], self.sampler.last_t - 25000.0)
        self.assertEqual(len(rows[0][1]), 2)
        self.assertEqual(rows[0][1][1], rows[0][1][0] + 1)

    def test_memory_only_when_cache_disabled(self):
        self._feed(1000.0, 2500, cache=False)
        rows, origin = self.sampler.history_snapshot_ext(25.0)
        self.assertEqual(origin, "memory")
        self.assertLessEqual(len(rows), 1000)

    def test_paging_before_oldest_falls_back_to_cache(self):
        self._feed(1000.0, 2500)
        oldest = self.sampler.history[0][0]
        res = self.sampler.history_before(before=oldest - 50.0, limit=100)
        self.assertTrue(res["samples"], "内存外的时间点应能从缓存读到")
        self.assertEqual(res["source"], "cache")
        self.assertFalse(res["gap"])
        self.assertLessEqual(res["samples"][-1][0], oldest)

    def test_gap_true_when_nothing_anywhere(self):
        self._feed(1000.0, 2500)
        self.cache.close()
        res = self.sampler.history_before(before=1.0, limit=50)
        self.assertEqual(res["samples"], [])
        self.assertTrue(res["gap"])

    def test_cache_columns_remapped_to_current_set(self):
        # 缓存块只有 2 列，而当前采样集有 3 列：多出来那列必须是 None
        third = _sig("c::z", 0x20000100)
        self.sampler.set_signals(self.sigs + [third], 100.0)
        self.cache.configure(self.sigs)      # 缓存按“当时”的 2 列存
        self._feed(1000.0, 2500)
        rows, origin = self.sampler.history_snapshot_ext(25.0)
        self.assertEqual(origin, "mixed")
        self.assertEqual(len(rows[0][1]), 3)
        self.assertIsNone(rows[0][1][2])
        self.assertIsNotNone(rows[0][1][0])


if __name__ == "__main__":
    unittest.main()


class UnifiedWindowTest(HistoryCacheFallbackTest):
    """/api/history 的统一窗口语义：两种时间轴、跨内存+缓存、抽稀不缩窗口。"""

    def test_window_spanning_memory_and_cache(self):
        self._feed(1000.0, 2500)
        res = self.sampler.history_between(1000.0, 25990.0, 50000)
        self.assertEqual(res["source"], "mixed")
        self.assertEqual(res["start"], 1000.0)
        self.assertEqual(res["end"], 25990.0)
        self.assertGreater(res["count"], len(self.sampler.history))
        self.assertFalse(res["decimated"])

    def test_window_only_inside_cache(self):
        self._feed(1000.0, 2500)
        oldest = self.sampler.history[0][0]
        res = self.sampler.history_between(1000.0, oldest - 100.0, 50000)
        self.assertEqual(res["source"], "cache")
        self.assertTrue(res["samples"])
        self.assertLess(res["end"], oldest)

    def test_decimation_keeps_window_not_tail(self):
        self._feed(1000.0, 2500)
        res = self.sampler.history_between(1000.0, 25990.0, 100)
        self.assertTrue(res["decimated"])
        self.assertEqual(len(res["samples"]), 100)
        # 关键：窗口首尾都保留，不是"只给最后 100 点"
        self.assertEqual(res["samples"][0][0], 1000.0)
        self.assertEqual(res["samples"][-1][0], 25990.0)

    def test_open_ended_window_uses_latest(self):
        self._feed(1000.0, 2500)
        res = self.sampler.history_between(20000.0, None, 50000)
        self.assertEqual(res["end"], self.sampler.last_t)
        self.assertGreaterEqual(res["start"], 20000.0)

    def test_empty_when_no_data_at_all(self):
        res = self.sampler.history_between(0.0, 5000.0, 1000)
        self.assertEqual(res["samples"], [])
        self.assertEqual(res["count"], 0)
