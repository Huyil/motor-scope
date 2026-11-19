#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""关闭的输入源：不参与采样、不写录制；历史仍可回看。"""
import unittest
from types import SimpleNamespace

import scope_server


def make_inst(sid, enabled=True, signals=None):
    inst = scope_server.SourceInstance(sid, sid, "sim", "", 100.0)
    inst.enabled = enabled
    inst.signals = signals or []
    return inst


class SourceEnabledTest(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(add_log=lambda *a, **k: None)
        self.manager = scope_server.SourceManager.__new__(scope_server.SourceManager)
        self.manager.app = self.app
        self.manager.sources = {}
        self.manager.fusion_rate = 100.0

    def test_flat_signals_keeps_disabled_columns(self):
        # 关闭的源仍保留列，避免历史列重排/丢列；读取时返回 None。
        a = make_inst("a", True, [scope_server.Signal({"id": "x", "addr": 0x20000000, "source": "a"})])
        b = make_inst("b", False, [scope_server.Signal({"id": "y", "addr": 0x20000004, "source": "b"})])
        self.manager.sources = {"a": a, "b": b}
        keys = [s.key for s in self.manager._flat_signals()]
        self.assertEqual(keys, ["a::x", "b::y"])

    def test_fusion_rate_ignores_disabled(self):
        a = make_inst("a", True, [scope_server.Signal({"id": "x", "addr": 0x20000000, "source": "a"})])
        a.rate = 100
        b = make_inst("b", False, [scope_server.Signal({"id": "y", "addr": 0x20000004, "source": "b"})])
        b.rate = 300
        self.manager.sources = {"a": a, "b": b}
        self.assertEqual(self.manager._fusion_rate(), 100.0)

    def test_status_exposes_enabled(self):
        inst = make_inst("a", False)
        self.assertFalse(inst.status()["enabled"])
        self.assertTrue(make_inst("b", True).status()["enabled"])

    def test_workspace_roundtrip(self):
        inst = make_inst("a", False)
        data = inst.to_workspace()
        self.assertFalse(data["enabled"])
        inst2 = make_inst("a", True)
        inst2.enabled = data.get("enabled", True) is not False
        self.assertFalse(inst2.enabled)


if __name__ == "__main__":
    unittest.main()
