#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""时间轴：页面上的 t= 就是 /api/history 的 t_ms，且能换算成墙钟。"""
from __future__ import annotations

import os
import sys
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import scope_server  # noqa: E402
from support import isolate_runtime  # noqa: E402


class TimeAxisTest(unittest.TestCase):
    def setUp(self):
        self._restore = isolate_runtime(prefix="ms-time-", profiles=False)
        args = SimpleNamespace(
            project=os.path.dirname(HERE), axf="", header="", signals="",
            openocd="", iface="", target="", verbose=False, rate=100.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        self.app = scope_server.App(args)
        self.app.save_sampler_config = lambda *a, **k: None
        self.app.manager._save_legacy_primary = lambda: None

    def tearDown(self):
        self._restore()

    def test_payload_documents_the_axis(self):
        p = self.app.time_payload()
        self.assertEqual(p["unit"], "ms")
        self.assertEqual(p["formula"], "wall_ms = wall_start_ms + t_ms")
        self.assertIn("t=", p["axis"])
        self.assertAlmostEqual(p["wall_start_ms"],
                               time.time() * 1000.0, delta=5000.0)

    def test_roundtrip_t_and_wall(self):
        forward = self.app.time_payload(t_ms=12345.0)
        # 用响应自带的 base 校验（两次调用时间不同，base 会差亚毫秒）
        self.assertAlmostEqual(forward["wall_ms"],
                               forward["wall_start_ms"] + 12345.0, delta=0.05)
        back = self.app.time_payload(wall_ms=forward["wall_ms"])
        self.assertAlmostEqual(back["t_ms"], 12345.0, delta=0.05)

    def test_history_rows_carry_wall_base(self):
        # 采样器独立用时应能拿到墙钟起点（App 注入）
        info = self.app.sampler.retention_info()
        self.assertIsInstance(info, dict)
        self.assertIsNotNone(self.app.sampler.app_wall_start_ms())


if __name__ == "__main__":
    unittest.main()
