#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""workspace 自愈：泛化「TCL 源」改名；调试器注册表中的 target 被清掉。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import scope_server  # noqa: E402
import profiles  # noqa: E402
from support import isolate_runtime, make_profile  # noqa: E402


class WorkspaceHealTest(unittest.TestCase):
    def setUp(self) -> None:
        self._restore = isolate_runtime(prefix="ms-heal-", profiles=False)
        root = scope_server.PROFILES_DIR
        shutil.rmtree(root, ignore_errors=True)
        os.makedirs(root, exist_ok=True)
        self.m1 = make_profile(root, "HEAL-A", variables=("a.x",))
        self.m2 = make_profile(root, "HEAL-B", variables=("b.x",))
        idx = profiles.load_index(root)
        idx["items"] = [self.m1, self.m2]
        idx["active"] = self.m1
        profiles.save_index(idx, root)

    def tearDown(self) -> None:
        self._restore()

    def _app(self):
        args = SimpleNamespace(
            project=ROOT, axf="", header="", signals="", openocd="",
            iface="", target="", verbose=False, rate=50.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        app = scope_server.App(args)
        app.save_sampler_config = lambda *a, **k: None
        app.manager._save_legacy_primary = lambda: None
        return app

    def test_generic_tcl_source_is_dropped(self) -> None:
        ws = {
            "schema": 1, "saved_at": time.time(), "primary": "tcl",
            "fusion_rate": 50,
            "sources": [
                {"id": "named", "label": "HEAL-A", "kind": "attach",
                 "machine": self.m1, "rate": 50,
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": []},
                {"id": "tcl", "label": "TCL 源", "kind": "attach",
                 "machine": self.m2, "rate": 50,
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": []},
            ],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(ws, f, ensure_ascii=False)
        app = self._app()
        ids = set(app.manager.sources)
        self.assertIn("named", ids)
        self.assertNotIn("tcl", ids, "泛化「TCL 源」应被移除")
        self.assertNotEqual(app.manager.primary_id, "tcl")

    def test_generic_label_renamed_when_alone(self) -> None:
        ws = {
            "schema": 1, "saved_at": time.time(), "primary": "tcl",
            "fusion_rate": 50,
            "sources": [
                {"id": "tcl", "label": "TCL 源", "kind": "attach",
                 "machine": self.m1, "rate": 50,
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": []},
            ],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(ws, f, ensure_ascii=False)
        app = self._app()
        inst = app.manager.get("tcl")
        self.assertIsNotNone(inst)
        self.assertEqual(inst.label, "HEAL-A · TCL")

    def test_delete_source_persists_across_restart(self) -> None:
        ws = {
            "schema": 2, "saved_at": time.time(), "primary": "gone",
            "fusion_rate": 50,
            "sources": [
                {"id": "gone", "label": "GONE", "kind": "attach",
                 "machine": self.m1, "rate": 50,
                 "connection": {"host": "127.0.0.1", "port": 6799},
                 "signals": []},
            ],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(ws, f, ensure_ascii=False)
        app = self._app()
        self.assertIn("gone", app.manager.sources)
        app.manager.remove_source("gone")
        app2 = self._app()
        self.assertNotIn("gone", app2.manager.sources,
                         "网页端删除必须写回 workspace.json")

    def test_prune_removes_rows_of_deleted_source(self) -> None:
        # 删除源后 config.json 里 tcl:: 前缀的行必须被清掉，否则页面每次启动
        # 都会还原成“源已移除 · N 路”的幽灵条目
        cfg_path = profiles.config_path(self.m1, scope_server.PROFILES_DIR)
        profiles.save_config(self.m1, {
            "machine": self.m1,
            "rows": [
                {"id": "default::a.x", "name": "a.x", "source": "default"},
                {"id": "tcl::led_blink", "name": "led_blink"},
                {"id": "tcl::sys.state", "name": "sys.state", "source": "tcl"},
            ],
        }, scope_server.PROFILES_DIR)
        app = self._app()
        removed = app.prune_source_refs()
        self.assertGreaterEqual(removed, 2)
        cfg = (profiles.read_config(self.m1, scope_server.PROFILES_DIR)
               .get("config") or {})
        names = [r.get("name") for r in (cfg.get("rows") or [])]
        self.assertIn("a.x", names)
        self.assertNotIn("led_blink", names)
        self.assertNotIn("sys.state", names)

    def test_foreign_signals_are_dropped(self) -> None:
        # 源里带着不属于该机型符号表的旧通道（_default_signals 兜底残留）
        ws = {
            "schema": 2, "saved_at": time.time(), "primary": "src",
            "fusion_rate": 50,
            "sources": [{
                "id": "src", "label": "HEAL-A", "kind": "sim",
                "machine": self.m1, "rate": 50, "connection": {},
                "signals": [
                    {"id": "a.x", "name": "a.x", "addr": 0x20000000, "size": 4},
                    {"id": "m_TempertureCof.nCofA",
                     "name": "m_TempertureCof.nCofA", "addr": 0x20000000, "size": 4},
                ],
            }],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(ws, f, ensure_ascii=False)
        app = self._app()
        inst = app.manager.get("src")
        names = [s.name for s in inst.signals]
        self.assertIn("a.x", names)
        self.assertNotIn("m_TempertureCof.nCofA", names,
                         "不属于机型符号表的通道必须清掉")

    def test_debugger_registry_sanitized(self) -> None:
        ws = {
            "schema": 1, "saved_at": time.time(), "primary": "ch",
            "fusion_rate": 50,
            "sources": [
                {"id": "ch", "label": "HEAL-A", "kind": "attach",
                 "machine": self.m1, "rate": 50,
                 "debugger": "tcl:127.0.0.1:6767",
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": []},
            ],
        }
        with open(scope_server.WORKSPACE_PATH, "w", encoding="utf-8") as f:
            json.dump(ws, f, ensure_ascii=False)
        dbg = {"schema": 1, "debuggers": [{
            "id": "tcl:127.0.0.1:6767", "label": "TCL 源", "kind": "attach",
            "connection": {"host": "127.0.0.1", "port": 6767},
            "launch": {},
        }, {
            "id": "dap:sn", "label": "probe", "kind": "openocd",
            "connection": {"serial": "sn", "target": "should-not-stay"},
            "launch": {},
        }]}
        with open(app_path := os.path.join(os.path.dirname(scope_server.WORKSPACE_PATH),
                                           "debuggers.json"), "w", encoding="utf-8") as f:
            json.dump(dbg, f, ensure_ascii=False)
        app = self._app()
        items = {d["id"]: d for d in app.manager.debuggers_payload()["debuggers"]}
        self.assertEqual(items["tcl:127.0.0.1:6767"]["label"], "HEAL-A · 桥")
        self.assertNotIn("target", items["dap:sn"]["connection"],
                         "target 属于机型，不能留在调试器连接里")


if __name__ == "__main__":
    unittest.main()
