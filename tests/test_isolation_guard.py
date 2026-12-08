#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试隔离守则（这就是"测试不要用真实通道"的护栏）。

- 任何构造 App 的用例都必须先 ``isolate_runtime()``：workspace 与 profiles
  都指向临时沙箱，跑测试不会碰用户的机型/通道/录制配置；
- 需要机型就用 ``make_profile()`` 造假机型，需要数据就用 SimSource / 假桥，
  绝不依赖真实 AXF、真实调试器或用户选好的通道。
"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import scope_server  # noqa: E402
from support import isolate_runtime, make_profile  # noqa: E402

REAL_WS = os.path.join(ROOT, "runtime", "workspace.json")
REAL_PROFILES = os.path.join(ROOT, "profiles")


class IsolationGuardTest(unittest.TestCase):
    def setUp(self):
        self._restore = isolate_runtime(prefix="ms-guard-")

    def tearDown(self):
        self._restore()

    def test_sandbox_is_not_the_real_tree(self):
        self.assertNotEqual(os.path.abspath(scope_server.WORKSPACE_PATH),
                            os.path.abspath(REAL_WS))
        self.assertNotEqual(os.path.abspath(scope_server.PROFILES_DIR),
                            os.path.abspath(REAL_PROFILES))
        self.assertIn(os.sep + "ms-", scope_server.WORKSPACE_PATH)

    def test_app_uses_sandbox_paths(self):
        args = SimpleNamespace(
            project=ROOT, axf="", header="", signals="",
            openocd="", iface="", target="", verbose=False, rate=100.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        app = scope_server.App(args)
        app.save_sampler_config = lambda *a, **k: None
        app.manager._save_legacy_primary = lambda: None
        self.assertNotEqual(os.path.abspath(app.profiles_root),
                            os.path.abspath(REAL_PROFILES))
        self.assertNotEqual(os.path.abspath(app.manager.workspace_path),
                            os.path.abspath(REAL_WS))

    def test_synthetic_profile_end_to_end(self):
        """假机型 + 仿真源：通道、地址、值全部来自测试自己造的数据。"""
        pid = make_profile(scope_server.PROFILES_DIR, "TESTMCU",
                           variables=("probe.a", "probe.b", "probe.c"))
        args = SimpleNamespace(
            project=ROOT, axf="", header="", signals="",
            openocd="", iface="", target="", verbose=False, rate=50.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        app = scope_server.App(args)
        app.save_sampler_config = lambda *a, **k: None
        app.manager._save_legacy_primary = lambda: None
        res = app.manager.add_source({"label": "T", "kind": "sim",
                                      "profile": pid, "rate": 50})
        sid = res["source"]["id"]
        app.manager.connect_source(sid, {"mode": "sim"})
        inst = app.manager.get(sid)
        names = [s.name for s in inst.signals]
        self.assertEqual(names, ["probe.a", "probe.b"], "默认通道来自假机型")
        self.assertTrue(all(s.addr >= 0x20000000 for s in inst.signals))
        for _ in range(50):
            if inst.last_values:
                break
            import time
            time.sleep(0.02)
        self.assertTrue(inst.last_values, "仿真源应当有值")
        self.assertNotIn(pid, os.listdir(REAL_PROFILES), "假机型不能落到真实目录")


if __name__ == "__main__":
    unittest.main()
