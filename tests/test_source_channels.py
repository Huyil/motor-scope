#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通道集不能被“重复应用同一个机型”冲掉。

现场故障：SPEED 源在页面重连/点同一张机型卡时走了 switch_profile →
_assign_profile，把用户选的 motor.rpm/motor.rpm_f 换成了符号表最前面几个
变量（sleeptick/lcd.page/...），而且立刻落盘，看起来就像“一启动就变回去”。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import profiles  # noqa: E402
import scope_server  # noqa: E402


def _sig(name, addr, **kw):
    d = {"id": name, "name": name, "addr": addr, "size": 4, "source": "s",
         "key": "s::" + name}
    d.update(kw)
    return scope_server.Signal(d)


class AssignProfileKeepsChannelsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ms-chan-")
        self.app = SimpleNamespace(profiles_root=self.tmp, add_log=lambda _l: None,
                                   sync_pipeline_from_runtime=lambda: None,
                                   save_sampler_config=lambda *a, **k: None)
        self.mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        self.mgr.app = self.app
        self.mgr.sources = {}
        self.history = None
        self._orig_catalog = profiles.load_catalog
        profiles.load_catalog = lambda pid, root=None: {
            "variables": [{"name": n, "addr": 0x20000000 + i}
                          for i, n in enumerate(
                              ("sleeptick", "lcd.page", "lcd.pagelast", "lcd.rot",
                               "motor.rpm", "motor.rpm_f"))],
            "peripherals": [],
        }

    def tearDown(self):
        profiles.load_catalog = self._orig_catalog
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _inst(self):
        inst = scope_server.SourceInstance("s", "S", "openocd", "SPEED", 200.0)
        inst.profile = {"id": "SPEED", "mcu": "N32G003", "arch": "cw32"}
        inst.catalog = {"variables": [{"name": "motor.rpm"}, {"name": "motor.rpm_f"}]}
        inst.signals = [_sig("motor.rpm", 0x20000144, float=False),
                        _sig("motor.rpm_f", 0x20000148, float=True)]
        return inst

    def test_same_profile_keeps_selected_channels(self):
        inst = self._inst()
        self.mgr._assign_profile(inst, "SPEED", {"id": "SPEED", "mcu": "N32G003"})
        self.assertEqual([s.name for s in inst.signals], ["motor.rpm", "motor.rpm_f"])

    def test_same_profile_drops_signals_missing_from_catalog(self):
        inst = self._inst()
        inst.signals.append(_sig("gone.var", 0x20000200))
        self.mgr._assign_profile(inst, "SPEED", {"id": "SPEED"})
        names = [s.name for s in inst.signals]
        self.assertIn("motor.rpm", names)
        self.assertNotIn("gone.var", names)

    def test_different_profile_does_not_carry_previous_channels(self):
        # 换机型：通道选择属于目标机型。目标机型没有 config/defaults 时
        # 不能把上一个机型的同名通道带过来。
        inst = self._inst()
        self.mgr._assign_profile(inst, "OTHER", {"id": "OTHER", "mcu": "X"})
        self.assertEqual([s.name for s in inst.signals], [])

    def test_different_profile_does_not_invent_first_four(self):
        # 目标机型没有 config/defaults 时，不能自动抓符号表前几个变量
        inst = self._inst()
        profiles.load_catalog = lambda pid, root=None: {
            "variables": [{"name": n, "addr": 0x20000000 + i}
                          for i, n in enumerate(("sleeptick", "lcd.page"))],
            "peripherals": [],
        }
        self.mgr._assign_profile(inst, "OTHER", {"id": "OTHER", "mcu": "X"})
        self.assertEqual([s.name for s in inst.signals], [])


if __name__ == "__main__":
    unittest.main()


class SuspectFilterScopeTest(unittest.TestCase):
    """值级腐坏判据只给真实调试器（openocd/hid）用，TCL 桥/仿真不套用。"""

    def _inst(self, kind):
        inst = scope_server.SourceInstance("s", "S", kind, "", 200.0)
        inst.backend = None
        return inst

    def test_openocd_source_enables_filter(self):
        self.assertTrue(scope_server.suspect_filter_enabled(self._inst("openocd")))

    def test_attach_and_sim_do_not_enable_filter(self):
        for kind in ("attach", "sim"):
            with self.subTest(kind=kind):
                self.assertFalse(scope_server.suspect_filter_enabled(self._inst(kind)),
                                 "µV 级读数不能被统计判据误杀")

    def test_explicit_override_wins(self):
        inst = self._inst("attach")
        inst.filter_suspect = True
        self.assertTrue(scope_server.suspect_filter_enabled(inst))
        inst = self._inst("openocd")
        inst.filter_suspect = False
        self.assertFalse(scope_server.suspect_filter_enabled(inst))
