#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sources/ 注册表：字段收窄、探针独占、机型连接配置互不污染。"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
PROJECT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import sources
from sources.base import ConnectionSpec

from support import isolate_runtime  # noqa: E402


class RegistryTest(unittest.TestCase):
    def test_three_kinds_registered(self) -> None:
        kinds = sources.kind_list()
        self.assertIn("openocd", kinds)
        self.assertIn("attach", kinds)
        self.assertIn("sim", kinds)

    def test_unknown_kind_falls_back_to_openocd(self) -> None:
        self.assertEqual(sources.kind_cls("nope").kind, "openocd")

    def test_describe_all_shape(self) -> None:
        for d in sources.describe_all():
            self.assertIn(d["kind"], ("openocd", "attach", "sim"))
            self.assertIn("title", d)
            self.assertIn("fields", d["connection"])
        openocd = next(d for d in sources.describe_all() if d["kind"] == "openocd")
        self.assertTrue(openocd["needs_probe"])


class NormalizeTest(unittest.TestCase):
    def test_attach_keeps_only_own_fields(self) -> None:
        spec = sources.kind_cls("attach").connection
        out = spec.normalize(
            {"host": "192.168.1.5", "port": 7000, "serial": "X", "junk": 1}, {})
        self.assertEqual(out["host"], "192.168.1.5")
        self.assertEqual(out["port"], 7000)
        self.assertNotIn("serial", out)
        self.assertNotIn("junk", out)

    def test_defaults_do_not_leak_between_instances(self) -> None:
        spec = sources.kind_cls("attach").connection
        a = spec.normalize({}, {})
        b = spec.normalize({}, {})
        a["host"] = "mutated"
        self.assertEqual(b["host"], "127.0.0.1")

    def test_number_clamped(self) -> None:
        out = sources.kind_cls("attach").connection.normalize({"port": 99999}, {})
        self.assertLessEqual(out["port"], 65535)


class MachineIsolationTest(unittest.TestCase):
    def test_connection_of_a_does_not_touch_b(self) -> None:
        a = sources.kind_cls("openocd").connection.normalize(
            {"serial": "AAA", "iface": "cmsis-dap.cfg"}, {})
        b = sources.kind_cls("openocd").connection.normalize(
            {"serial": "BBB"}, {})
        self.assertEqual(a["serial"], "AAA")
        self.assertEqual(b["serial"], "BBB")
        # B 只拿到自己的默认空值，不会带 A 的 iface/target
        self.assertEqual(b.get("iface", ""), "")
        b["serial"] = "CCC"
        self.assertEqual(a["serial"], "AAA")


class AddSourceExclusiveTest(unittest.TestCase):
    def setUp(self) -> None:
        from types import SimpleNamespace
        import tempfile, shutil
        import scope_server
        self.scope_server = scope_server
        self.tmp = tempfile.mkdtemp(prefix="motorscope-reg-")
        self._restore_runtime = isolate_runtime(prefix="ms-reg-rt-", profiles=False)
        args = SimpleNamespace(
            project=PROJECT_ROOT,
            axf=os.path.join(PROJECT_ROOT, "MDK", "Objects", "DR2159.axf"),
            header="", signals=os.path.join(PROJECT_ROOT, "signals.json"),
            openocd="", iface="", target="", verbose=False, rate=100.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        self.app = scope_server.App(args)
        self.app.save_sampler_config = lambda *a, **k: None
        self.app.manager._save_legacy_primary = lambda: None

    def tearDown(self) -> None:
        self._restore_runtime()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_serial_without_machine_reuses(self) -> None:
        # 新规则：调试器可被多机型指定；但未指定机型的“空闲调试器入口”
        # 同一身份只留一条（避免堆出 源A/源B 两条空绑定）
        res = self.app.manager.add_source({
            "label": "源A", "kind": "openocd",
            "connection": {"serial": "SN-001"},
        })
        self.assertTrue(res["ok"])
        second = self.app.manager.add_source({
            "label": "源B", "kind": "openocd",
            "connection": {"serial": "sn-001"},  # 大小写不敏感
        })
        self.assertTrue(second.get("reused"))
        self.assertEqual(second["source"]["id"], res["source"]["id"])
        # 指定了不同机型 = 各自的绑定（共用同一调试器，连接时才互斥）
        third = self.app.manager.add_source({
            "label": "M1-源", "kind": "openocd", "profile": "N32G003",
            "connection": {"serial": "sn-001"},
        })
        self.assertFalse(third.get("reused"))


if __name__ == "__main__":
    unittest.main()
