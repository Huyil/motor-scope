#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁止 OpenOCD 自动选择探针：ARM 调试必须显式 serial。

回归背景：机器上同时插着 H7-TOOL + WCH-Link，没指定 serial 时 OpenOCD
会连第一颗、读另一块板的内存，得到恒定异常值 0x000F156F(988527)。
"""
import os
import sys
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import scope_server  # noqa: E402


class NoAutoProbeTest(unittest.TestCase):
    def _mgr(self, inst):
        mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        mgr.sources = {inst.id: inst}
        mgr.app = SimpleNamespace(source=None, add_log=lambda line: None,
                                  last_connect_error="", profile={},
                                  openocd_override="", iface_override="",
                                  target_override="", project=ROOT,
                                  args=SimpleNamespace(verbose=False))
        return mgr

    def test_arm_connect_without_serial_is_rejected(self):
        inst = scope_server.SourceInstance("speed", "SPEED", "openocd", "SPEED", 20.0)
        inst.arch = "cw32"
        inst.connection = {}                 # 没有 serial
        mgr = self._mgr(inst)
        # 走到 _openocd_session 时应直接拒绝，而不是让 OpenOCD 自动选探针。
        with self.assertRaises(RuntimeError) as cm:
            mgr._openocd_session(inst, {"mode": "openocd"})
        msg = str(cm.exception)
        self.assertIn("禁止自动选择探针", msg)
        self.assertIn("serial", msg)

    def test_empty_serial_variants_still_only_empty(self):
        # 工具函数本身不变；拒绝逻辑在 _openocd_session 层，避免误伤其它调用。
        self.assertEqual(scope_server._serial_case_variants(""), [""])


if __name__ == "__main__":
    unittest.main()
