#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重启后机型/当前源恢复：以 profiles/index.json 里“上次明确选的机型”为准。

回归背景：多源工作区的 primary 只是“最后点过的源”，而且以前启动时
``_sync_app_primary()`` 会用 primary 的机型覆盖 app.profile，导致无论上次在哪个
机型上工作，重启后都会退回第一个源（N32G003）的机型配置。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import profiles
import scope_server

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _catalog(names, mcu="TEST"):
    return {
        "meta": {"mcu": mcu, "generated_at": "2026-01-01 00:00:00"},
        "variables": [{"name": n, "addr": 0x20000000 + i * 4, "size": 4,
                       "type": "u32"} for i, n in enumerate(names)],
        "peripherals": [],
        "defaults": list(names),
        "stall": {},
    }


class MachineRestoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ms-machine-")
        self.root = os.path.join(self.tmp, "profiles")
        os.makedirs(self.root, exist_ok=True)
        for pid, names in (("ALPHA", ["a0", "a1"]), ("BETA", ["b0", "b1", "b2"])):
            profiles.write_profile({"id": pid, "name": pid, "mcu": pid,
                                    "arch": "cw32", "source": {}}, self.root)
            profiles.save_catalog(pid, _catalog(names, mcu=pid), self.root)
        self.old_profiles_root = scope_server.PROFILES_DIR
        self.old_ws = scope_server.WORKSPACE_PATH
        scope_server.PROFILES_DIR = self.root
        scope_server.WORKSPACE_PATH = os.path.join(self.tmp, "workspace.json")
        self._write_workspace()

    def tearDown(self) -> None:
        scope_server.PROFILES_DIR = self.old_profiles_root
        scope_server.WORKSPACE_PATH = self.old_ws
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_workspace(self, primary: str = "m1") -> None:
        data = {
            "schema": 2, "primary": primary, "fusion_rate": 100.0,
            "sources": [
                {"id": "m1", "label": "m1", "kind": "sim", "profile": "ALPHA",
                 "rate": 100.0, "connection": {}, "color": "#22d3ee",
                 "signals": [{"id": "a0", "addr": 0x20000000, "size": 4}]},
                {"id": "m2", "label": "m2", "kind": "sim", "profile": "BETA",
                 "rate": 100.0, "connection": {}, "color": "#f59e0b",
                 "signals": [{"id": "b0", "addr": 0x20000000, "size": 4}]},
            ],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def _app(self):
        args = SimpleNamespace(
            project=PROJECT_ROOT, axf="", header="", signals="",
            openocd="", iface="", target="", verbose=False, rate=100.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        app = scope_server.App(args)
        app.save_sampler_config = lambda *a, **k: None
        app.manager._save_legacy_primary = lambda: None
        return app

    def test_restores_last_machine_and_its_source(self) -> None:
        # 上次明确选的机型是 BETA，但 workspace 的 primary 仍停在 m1(ALPHA)
        profiles.set_active("BETA", self.root)
        app = self._app()
        self.assertEqual(app.manager.primary_id, "m2",
                         "应把绑定 BETA 的源恢复成当前源")
        self.assertEqual((app.profile or {}).get("id"), "BETA")
        self.assertEqual(app.profile_summary().get("id"), "BETA")
        # 落盘的 workspace 也同步到 m2，避免下次又退回 m1
        with open(scope_server.WORKSPACE_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["primary"], "m2")

    def test_machine_without_source_is_applied_to_primary(self) -> None:
        # 机型 BETA 没有源绑定：把机型装到当前源上，保证“机型卡=符号表”
        profiles.set_active("BETA", self.root)
        self._write_workspace_single()
        app = self._app()
        inst = app.manager.primary()
        self.assertEqual(inst.profile_id, "BETA")
        self.assertEqual((app.profile or {}).get("id"), "BETA")
        self.assertTrue(all(s.id.startswith("b") for s in inst.signals))

    def test_set_primary_persists_for_next_boot(self) -> None:
        profiles.set_active("ALPHA", self.root)
        app = self._app()
        self.assertEqual(app.manager.primary_id, "m1")
        res = app.manager.set_primary("m2")
        self.assertTrue(res["ok"])
        self.assertEqual(res["primary"], "m2")
        self.assertEqual(profiles.get_active(self.root), "BETA")
        with open(scope_server.WORKSPACE_PATH, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["primary"], "m2")
        # 重启：机型回到 BETA（因为它就是 m2 的机型）
        app2 = self._app()
        self.assertEqual(app2.manager.primary_id, "m2")
        self.assertEqual((app2.profile or {}).get("id"), "BETA")

    def test_unknown_primary_falls_back(self) -> None:
        profiles.set_active("ALPHA", self.root)
        self._write_workspace(primary="nope")
        app = self._app()
        self.assertIn(app.manager.primary_id, ("m1", "m2"))
        self.assertIn((app.profile or {}).get("id"), ("ALPHA", "BETA"))

    def _write_workspace_single(self) -> None:
        data = {
            "schema": 2, "primary": "m1", "fusion_rate": 100.0,
            "sources": [
                {"id": "m1", "label": "m1", "kind": "sim", "profile": "ALPHA",
                 "rate": 100.0, "connection": {}, "color": "#22d3ee",
                 "signals": [{"id": "a0", "addr": 0x20000000, "size": 4}]},
            ],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
