#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号链四层视图（信号源/MCU/机型/寄存器）+ 连接不中断采样 回归测试."""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import scope_server  # noqa: E402
from pipeline import adapter, api as pipeline_api  # noqa: E402
from support import isolate_runtime, make_profile  # noqa: E402


def _make_app() -> scope_server.App:
    args = SimpleNamespace(
        project=ROOT, axf="", header="", signals="",
        openocd="", iface="", target="", verbose=False, rate=100.0,
        record_cache_dir=None, no_record_cache=True,
        record_cache_limit_mb=1, record_cache_block_points=100,
    )
    app = scope_server.App(args)
    app.save_sampler_config = lambda *a, **k: None
    app.manager._save_legacy_primary = lambda: None
    return app


class ConnectNonInterruptionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._restore = isolate_runtime(prefix="ms-conn-noint-")
        root = scope_server.PROFILES_DIR
        self.A = make_profile(root, "MACH-A", variables=("a0", "a1"), mcu="CW32L011")
        self.B = make_profile(root, "MACH-B", variables=("b0", "b1"), mcu="LKS32MC07x")
        self.app = _make_app()

    def tearDown(self) -> None:
        try:
            self.app.manager.disconnect_all()
        except Exception:
            pass
        self._restore()

    def test_sampler_set_source_same_instance_keeps_generation(self) -> None:
        hub = scope_server.Hub()
        sampler = scope_server.Sampler(hub)
        src = scope_server.SimSource()
        sampler.set_source(src)
        gen1 = sampler.generation
        # 重复设置同一 source 不应推高 generation（避免丢弃在途样本或触发 long-poll reset）
        sampler.set_source(src)
        self.assertEqual(sampler.generation, gen1)
        # 换成另一个 source 时才推高 generation
        sampler.set_source(None)
        self.assertEqual(sampler.generation, gen1 + 1)

    def test_sampler_set_signals_noop_does_not_reconfigure_cache(self) -> None:
        calls = []

        class SpyCache:
            def configure(self, sigs):
                calls.append(len(sigs))

        hub = scope_server.Hub()
        sampler = scope_server.Sampler(hub, cache=SpyCache())
        sigs = [scope_server.Signal({
            "id": "rpm", "key": "s1::rpm", "source": "s1",
            "addr": 0x20000000, "size": 4, "scale": 1.0, "unit": "rpm",
        })]
        sampler.set_signals(sigs, 100.0)
        self.assertEqual(len(calls), 1)
        gen1 = sampler.generation

        # 相同信号集与速率重复下发：不 bump generation、不触发 cache.configure
        sampler.set_signals(sigs, 100.0)
        self.assertEqual(sampler.generation, gen1)
        self.assertEqual(len(calls), 1)

        # 仅改标定（scale/unit）：不 bump generation，但会更新 signals 并通知 cache
        sigs_scaled = [scope_server.Signal({
            "id": "rpm", "key": "s1::rpm", "source": "s1",
            "addr": 0x20000000, "size": 4, "scale": 0.1, "unit": "krpm",
        })]
        sampler.set_signals(sigs_scaled, 100.0)
        self.assertEqual(sampler.generation, gen1)
        self.assertEqual(len(calls), 2)
        self.assertAlmostEqual(sampler.signals[0].scale, 0.1)

    def test_connecting_second_source_does_not_bump_generation_or_interrupt_first(self) -> None:
        a = self.app.manager.add_source({
            "label": "src-A", "kind": "sim", "profile": self.A, "rate": 50,
        })
        b = self.app.manager.add_source({
            "label": "src-B", "kind": "sim", "profile": self.B, "rate": 50,
        })
        sid_a = str(a["source"]["id"])
        sid_b = str(b["source"]["id"])

        self.app.manager.connect_source(sid_a, {"mode": "sim"})
        inst_a = self.app.manager.get(sid_a)
        session_a = inst_a.session
        gen_before = self.app.sampler.generation

        # 连接第二源 B：第一源 A 的 session 不变，Sampler.generation 不跳变
        self.app.manager.connect_source(sid_b, {"mode": "sim"})
        self.assertEqual(self.app.sampler.generation, gen_before,
                         "连接第二源不应推高 Sampler.generation 导致第一源在途样本被丢弃")
        self.assertTrue(inst_a.connected)
        self.assertEqual(inst_a.session, session_a)

    def test_canonical_connect_sig_ignores_case_and_iface_path_form(self) -> None:
        sig1 = scope_server.SourceManager._canonical_connect_sig("openocd", {
            "serial": "9CF28F062290",
            "iface": r"D:\Code\motor-scope\tools\openocd\share\openocd\scripts\interface\cmsis-dap-v1.cfg",
            "openocd": "",
            "tcl_port": 0,
        })
        sig2 = scope_server.SourceManager._canonical_connect_sig("openocd", {
            "serial": "9cf28f062290",
            "iface": "cmsis-dap-v1.cfg",
        })
        self.assertEqual(sig1, sig2)

    def test_failed_mode_switch_preserves_existing_live_session(self) -> None:
        a = self.app.manager.add_source({
            "label": "src-A", "kind": "sim", "profile": self.A, "rate": 50,
        })
        sid = str(a["source"]["id"])
        self.app.manager.connect_source(sid, {"mode": "sim"})
        inst = self.app.manager.get(sid)
        old_backend = inst.backend
        old_session = inst.session

        # 尝试切到不可达的 attach 端口：打开失败时必须保留原 sim 会话不中断
        with self.assertRaises(Exception):
            self.app.manager.connect_source(
                sid, {"mode": "attach", "host": "127.0.0.1", "port": 1})

        self.assertTrue(inst.connected, "切换失败后原会话应保持在线")
        self.assertIs(inst.backend, old_backend, "原后端不应被提前关闭")
        self.assertEqual(inst.session, old_session)
        self.assertEqual(inst.kind, "sim")

    def test_probe_exclusive_failure_does_not_mutate_connection(self) -> None:
        other = scope_server.SourceInstance("s1", "H7Tool", kind="openocd",
                                            connection={"serial": "ABC123"})
        other.connected = True
        other.arch = "cw32"
        other.profile = {"arch": "cw32"}
        target = scope_server.SourceInstance("s2", "WCH", kind="openocd",
                                             connection={"serial": "ORIG999"})
        target.connected = False
        target.arch = "cw32"
        target.profile = {"arch": "cw32"}
        mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        mgr.sources = {"s1": other, "s2": target}
        mgr.app = SimpleNamespace(source=None, add_log=lambda line: None,
                                  last_connect_error="")

        with self.assertRaises(RuntimeError):
            scope_server.SourceManager.connect_source(
                mgr, "s2", {"mode": "openocd", "serial": "abc123"})
        self.assertEqual(target.connection.get("serial"), "ORIG999",
                         "互斥拒绝不应污染目标源原有连接参数")


class SignalChainModelTest(unittest.TestCase):
    def setUp(self) -> None:
        self._restore = isolate_runtime(prefix="ms-chain-")
        root = scope_server.PROFILES_DIR
        self.M1 = make_profile(root, "CH906A-TEST", variables=("CH906A.voltage",), mcu="CH906A")
        self.M2 = make_profile(root, "FOC-TEST", variables=("motor.rpm", "motor.iq"), mcu="LKS32MC07x")
        self.M3 = make_profile(root, "IDLE-MACH", variables=("v0",), mcu="CW32L012")
        self.app = _make_app()

    def tearDown(self) -> None:
        try:
            self.app.manager.disconnect_all()
        except Exception:
            pass
        self._restore()

    def test_chain_reflects_sources_mcus_machines_registers_and_signals(self) -> None:
        # 注册一颗空闲调试器（未绑定机型）
        self.app.manager.save_debugger({
            "label": "H7Tool-Idle",
            "kind": "openocd",
            "connection": {"serial": "002B0031", "iface": "cmsis-dap-v1.cfg"},
        })
        # 添加并连接一个仿真源，混合 SFR 寄存器 (0x40000000) 与 RAM 变量 (0x20000100)
        added = self.app.manager.add_source({
            "label": "FOC 主控",
            "kind": "sim",
            "profile": self.M2,
            "rate": 200,
            "signals": [
                {"id": "motor.rpm", "name": "motor.rpm", "addr": 0x20000100,
                 "size": 4, "signed": True, "scale": 0.1, "unit": "rpm"},
                {"id": "TIM1.CNT", "name": "TIM1.CNT", "addr": 0x40012C24,
                 "size": 4, "signed": False, "bit": [0, 16], "unit": "cnt"},
                {"id": "missing.sym", "name": "missing.sym", "addr": 0, "size": 4},
            ],
        })
        sid = str(added["source"]["id"])
        self.app.manager.connect_source(sid, {"mode": "sim"})
        inst = self.app.manager.get(sid)
        inst.chip = {
            "detected": "LKS32MC07x", "expected": "LKS32MC07x",
            "match": True, "evidence": {"cpuid": 0x410CC200, "flash_kb": 128},
        }
        with inst.lock:
            inst.last_values[sid + "::motor.rpm"] = 12340
            inst.last_values[sid + "::TIM1.CNT"] = 512
            inst.last_read_at = time.monotonic()

        self.app.signal_flags = {
            sid + "::TIM1.CNT": {"plot": True, "table": True, "write": True},
        }

        payload = pipeline_api.pipeline_payload(self.app)
        self.assertTrue(payload["ok"])
        self.assertIn("chain", payload)
        # 确保完整 payload 可 JSON 序列化
        json.dumps(payload, ensure_ascii=False)

        chain = payload["chain"]
        counts = chain["counts"]
        self.assertGreaterEqual(counts["debuggers"], 2)
        self.assertEqual(counts["debuggers_online"], 1)
        self.assertGreaterEqual(counts["debuggers_idle"], 1)
        self.assertGreaterEqual(counts["mcus"], 3)
        self.assertGreaterEqual(counts["machines"], 3)
        self.assertGreaterEqual(counts["registers"], 1)
        self.assertGreaterEqual(counts["variables"], 2)   # motor.rpm + missing.sym
        self.assertEqual(counts["unresolved"], 1)

        # 验证信号源包含空闲调试器
        idle_dbg = [d for d in chain["sources"] if d["label"] == "H7Tool-Idle"]
        self.assertEqual(len(idle_dbg), 1)
        self.assertEqual(idle_dbg[0]["bindings"], [])
        self.assertFalse(idle_dbg[0]["connected"])

        # 验证 MCU 携带实测芯片 ID
        lks = next(m for m in chain["mcus"] if m["mcu"] == "LKS32MC07x")
        self.assertTrue(lks["detected_chips"])
        self.assertEqual(lks["detected_chips"][0]["cpuid_hex"], "0x410CC200")
        self.assertTrue(lks["detected_chips"][0]["match"])

        # 验证寄存器 vs RAM 变量分类、实时物理值、位域类型与角色
        by_name = {s["name"]: s for s in chain["signals"]}
        self.assertEqual(by_name["TIM1.CNT"]["category"], "register")
        self.assertEqual(by_name["TIM1.CNT"]["type_str"], "u32[0:16]")
        self.assertEqual(by_name["TIM1.CNT"]["addr_hex"], "0x40012C24")
        self.assertEqual(by_name["TIM1.CNT"]["phys_value"], 512.0)
        self.assertTrue(by_name["TIM1.CNT"]["roles"]["write"])

        self.assertEqual(by_name["motor.rpm"]["category"], "variable")
        self.assertEqual(by_name["motor.rpm"]["type_str"], "s32")
        self.assertAlmostEqual(by_name["motor.rpm"]["phys_value"], 1234.0)

        self.assertFalse(by_name["missing.sym"]["resolved"])

        # 验证端到端链路 links
        link = next(l for l in chain["links"] if l["source_id"] == sid)
        self.assertEqual(link["status"], "sampling")
        self.assertEqual(link["machine"]["id"], self.M2)
        self.assertEqual(link["mcu"]["mcu"], "LKS32MC07x")
        self.assertEqual(link["signals"]["registers"], 1)
        self.assertEqual(link["signals"]["variables"], 2)
        self.assertIn("sampler", chain["capture"])


if __name__ == "__main__":
    unittest.main()
