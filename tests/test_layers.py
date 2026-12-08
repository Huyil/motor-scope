#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分层模型回归：机型 / 调试器 / 调试参数 / 页面 互不误伤。

对应 docs/architecture-layers.md 的不变量：

1. 切机型不重连调试器，采样集按名字重映射地址；
2. 重复 connect 幂等，不制造采样空洞；
3. 空 signals 不能清空后台采样集（必须显式 allow_empty）；
4. 绑定/解绑机型不动调试器连接；
5. 只改调试参数才允许重连。
"""
from __future__ import annotations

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
import sources as sources_mod  # noqa: E402
from support import isolate_runtime, make_profile  # noqa: E402


def _app() -> scope_server.App:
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


class LayerSeparationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._restore = isolate_runtime(prefix="ms-layers-")
        root = scope_server.PROFILES_DIR
        # A: a0 a1 a2；B 与 A 共享 a1（地址不同），另有 b0；C 只认 c0。
        self.A = make_profile(root, "MACH-A", variables=("a0", "a1", "a2"),
                              mcu="A")
        self.B = make_profile(root, "MACH-B", variables=("a1", "b0", "b1"),
                              mcu="B")
        self.C = make_profile(root, "MACH-C", variables=("c0", "c1"),
                              mcu="C")
        self.app = _app()
        added = self.app.manager.add_source({
            "label": "probe-A", "kind": "sim", "profile": self.A, "rate": 50,
            "connection": {},
        })
        self.sid = str(added["source"]["id"])
        self.app.manager.connect_source(self.sid, {"mode": "sim"})
        self.inst = self.app.manager.get(self.sid)

    def tearDown(self) -> None:
        try:
            self.app.manager.disconnect_source(self.sid, quiet=True)
        except Exception:
            pass
        self._restore()

    def test_switch_machine_keeps_debugger_connection(self) -> None:
        import profiles
        # B 机型在 config.json 里保存了自己的通道选择：a1（不是 A 的整套）
        profiles.save_config(self.B, {
            "machine": self.B,
            "rows": [{"id": "a1", "name": "a1", "table": True, "plot": True}],
        }, scope_server.PROFILES_DIR)
        session = self.inst.session
        old_a1 = next(s for s in self.inst.signals if s.name == "a1")
        self.assertEqual(old_a1.addr, 0x20000004)
        self.inst.started_at_ms = 123.0

        res = self.app.manager.switch_profile(self.sid, self.B)

        self.assertTrue(res["still_connected"])
        self.assertTrue(self.inst.connected)
        self.assertEqual(self.inst.session, session, "切机型不能重建调试器会话")
        self.assertEqual(self.inst.started_at_ms, 123.0, "时间锚点不能被清")
        # 只有 A/B 都存在的 a1 保留；地址换成 B 的 a1（0x20000000）
        self.assertEqual([s.name for s in self.inst.signals], ["a1"])
        self.assertEqual(self.inst.signals[0].addr, 0x20000000)
        self.assertEqual(self.inst.signals[0].key, self.sid + "::a1")
        self.assertEqual(self.inst.profile_id, self.B)

    def test_app_switch_profile_prefers_bound_source(self) -> None:
        # 机型唯一：A 已有绑定（setUp 的 probe-a）。给 B 建第二颗调试器，
        # 把 probe-a 切到 B = 与 B 的绑定交换机型；再切回 A 时用的还是 A 自己的绑定。
        added = self.app.manager.add_source({
            "label": "probe-B", "kind": "sim", "profile": self.B, "rate": 20,
            "connection": {},
        })
        sidB = str(added["source"]["id"])
        self.app.manager.connect_source(sidB, {"mode": "sim"})
        instB = self.app.manager.get(sidB)
        # probe-a(在 A) ↔ probe-B(在 B)：切 probe-a 到 B = 交换
        res = self.app.manager.switch_profile(self.sid, self.B)
        self.assertEqual(res.get("swapped_with"), sidB)
        self.assertEqual(self.inst.profile_id, self.B)
        self.assertEqual(instB.profile_id, self.A, "对方拿走 A，不留空")
        # 切回 A：A 的绑定现在是 probe-B
        res2 = self.app.switch_profile(self.A)
        self.assertEqual(res2["source"], sidB)
        self.assertEqual(self.app.manager.primary_id, sidB)
        self.assertEqual((self.app.profile or {}).get("id"), self.A)
        # probe-a 保持 B
        self.assertEqual(self.inst.profile_id, self.B)

    def test_switch_to_a_disconnected_binding_keeps_other_sources(self) -> None:
        # 目标机型 B 有自己的绑定（未连接）；切到 B 不能把 A 的已连接源断掉。
        added = self.app.manager.add_source({
            "label": "probe-B-idle", "kind": "sim", "profile": self.B, "rate": 20,
            "connection": {},
        })
        sid_b = str(added["source"]["id"])
        # B 保持未连接
        session_a = self.inst.session
        self.app.manager.set_primary(self.sid)

        res = self.app.switch_profile(self.B)

        self.assertTrue(res["bound"])
        self.assertFalse(res["still_connected"])
        self.assertTrue(self.inst.connected, "A 的调试器不能被断开")
        self.assertEqual(self.inst.session, session_a)
        self.assertEqual(self.inst.profile_id, self.A)
        self.assertEqual(self.app.manager.get(sid_b).profile_id, self.B)
        self.assertEqual((self.app.profile or {}).get("id"), self.B)

    def test_switch_to_unbound_machine_binds_only_current_debugger(self) -> None:
        # 另建一条绑定 B 的源；切到未绑定的 C 时，只把“当前调试器”绑到 C，
        # 不能动 B 的绑定，也不能重连任何会话。
        added = self.app.manager.add_source({
            "label": "probe-B", "kind": "sim", "profile": self.B, "rate": 20,
            "connection": {},
        })
        sid_b = str(added["source"]["id"])
        self.app.manager.connect_source(sid_b, {"mode": "sim"})
        inst_b = self.app.manager.get(sid_b)
        session_a = self.inst.session
        session_b = inst_b.session
        # 当前主源是 A；C 没有绑定
        self.app.manager.set_primary(self.sid)

        res = self.app.switch_profile(self.C)

        self.assertTrue(res["bound"])
        self.assertTrue(res["auto_bound"])
        self.assertTrue(res["still_connected"])
        self.assertEqual(self.inst.profile_id, self.C, "当前调试器被绑到 C")
        self.assertEqual(inst_b.profile_id, self.B, "别的机型的绑定不能被动")
        self.assertEqual(self.inst.session, session_a)
        self.assertEqual(inst_b.session, session_b)
        self.assertEqual((self.app.profile or {}).get("id"), self.C)
        self.assertEqual(self.app.catalog["variables"][0]["name"], "c0")

    def test_switch_to_unbound_machine_survives_restart(self) -> None:
        added = self.app.manager.add_source({
            "label": "probe-B", "kind": "sim", "profile": self.B, "rate": 20,
            "connection": {},
        })
        sid_b = str(added["source"]["id"])
        self.app.manager.connect_source(sid_b, {"mode": "sim"})
        self.app.manager.set_primary(self.sid)
        self.app.switch_profile(self.C)
        app2 = _app()
        self.assertEqual((app2.profile or {}).get("id"), self.C)
        target = app2.manager.source_for_machine(self.C)
        self.assertIsNotNone(target, "重启后应恢复 C 的绑定")
        self.assertEqual(target.profile_id, self.C)
        self.assertEqual(app2.catalog["variables"][0]["name"], "c0")

    def _set_machine_target(self, pid: str, target: str) -> None:
        import profiles
        meta = profiles.read_profile(pid, scope_server.PROFILES_DIR)
        meta["target"] = target
        profiles.write_profile(meta, scope_server.PROFILES_DIR)

    @staticmethod
    def _base(path: str) -> str:
        return str(path or "").replace("\\", "/").rsplit("/", 1)[-1]

    def test_machine_target_params_are_independent(self) -> None:
        self._set_machine_target(self.A, "tools/openocd-cfg/target/a.cfg")
        self._set_machine_target(self.B, "tools/openocd-cfg/target/b.cfg")
        added = self.app.manager.add_source({
            "label": "probe-params", "kind": "openocd", "profile": self.A,
            "rate": 20, "connection": {},
        })
        sid = str(added["source"]["id"])
        inst = self.app.manager.get(sid)
        self.assertEqual(self._base(inst.connection.get("target")), "a.cfg")
        self.app.manager.switch_profile(sid, self.B)
        self.assertEqual(self._base(inst.connection.get("target")), "b.cfg",
                         "换模机型应换成该机型自己的 target")
        # 用户在 B 下自定义 target，切走再切回应保留
        self.app.manager.apply_debug_params(
            sid, {"connection": {"target": "custom-b.cfg"}, "reconnect": False})
        self.app.manager.switch_profile(sid, self.A)
        self.assertEqual(self._base(inst.connection.get("target")), "a.cfg")
        self.app.manager.switch_profile(sid, self.B)
        self.assertEqual(self._base(inst.connection.get("target")), "custom-b.cfg")

    def test_add_source_uses_saved_machine_selection(self) -> None:
        import profiles
        profiles.save_config(self.A, {
            "machine": self.A,
            "rows": [{"id": "a1", "name": "a1", "table": True, "plot": True,
                      "source": "old-source"}],
        }, scope_server.PROFILES_DIR)
        added = self.app.manager.add_source({
            "label": "probe-saved", "kind": "openocd", "profile": self.A,
            "rate": 20, "connection": {},
        })
        inst = self.app.manager.get(str(added["source"]["id"]))
        self.assertEqual([s.name for s in inst.signals], ["a1"],
                         "新源应恢复机型 config 里的通道，而不是默认通道")
        self.assertEqual(inst.signals[0].source, inst.id)

    def test_add_source_does_not_invent_first_four_signals(self) -> None:
        pid = make_profile(scope_server.PROFILES_DIR, "MACH-EMPTY",
                           variables=("d0", "d1", "d2", "d3", "d4"),
                           defaults=[], mcu="D")
        added = self.app.manager.add_source({
            "label": "probe-empty", "kind": "openocd", "profile": pid,
            "rate": 20, "connection": {},
        })
        inst = self.app.manager.get(str(added["source"]["id"]))
        self.assertEqual(inst.signals, [],
                         "机型没有 config/default 时不能自动抓前 4 个变量")

    def test_add_same_machine_twice_reuses_idle_binding(self) -> None:
        # “只是新增机型”不连接：同一机型连点两次不应该堆出 -2/-3 空绑定
        first = self.app.manager.add_source({
            "label": "board", "kind": "openocd", "profile": self.C, "rate": 20,
            "connection": {},
        })
        sid1 = str(first["source"]["id"])
        before = len(self.app.manager.sources)
        second = self.app.manager.add_source({
            "label": "board", "kind": "openocd", "profile": self.C, "rate": 30,
            "connection": {},
        })
        self.assertTrue(second.get("reused"))
        self.assertEqual(str(second["source"]["id"]), sid1)
        self.assertEqual(len(self.app.manager.sources), before)
        self.assertEqual(self.app.manager.get(sid1).rate, 30.0)

    def test_add_with_serial_repoints_same_machine(self) -> None:
        # 新规则：1 机型 1 绑定。给同机型另一颗探针 = 改指，不是第二条绑定
        first = self.app.manager.add_source({
            "label": "probe-1", "kind": "openocd", "profile": self.C, "rate": 20,
            "connection": {"serial": "SN-AAA"},
        })
        second = self.app.manager.add_source({
            "label": "probe-2", "kind": "openocd", "profile": self.C, "rate": 20,
            "connection": {"serial": "SN-BBB"},
        })
        self.assertTrue(second.get("reused"), "同机型必须复用唯一绑定")
        self.assertEqual(first["source"]["id"], second["source"]["id"])
        inst = self.app.manager.get(str(first["source"]["id"]))
        self.assertEqual(inst.connection.get("serial"), "SN-BBB")

    def test_add_reuse_keeps_user_channels(self) -> None:
        # 机型唯一绑定上有用户通道：同机型再建 = 复用，通道保留
        self.app.manager.add_source({
            "label": "busy", "kind": "sim", "profile": self.C, "rate": 20,
            "connection": {},
        })
        busy = next(x for x in self.app.manager.sources.values()
                    if x.profile_id == self.C)
        busy.signals = [scope_server.Signal({"id": "user.pick", "addr": 0x20000200,
                                             "source": busy.id})]
        res = self.app.manager.add_source({
            "label": "another", "kind": "sim", "profile": self.C, "rate": 20,
            "connection": {},
        })
        self.assertTrue(res.get("reused"))
        self.assertEqual(str(res["source"]["id"]), busy.id)
        self.assertEqual([x.name for x in busy.signals], ["user.pick"])

    def test_update_machine_params_retargets_without_reconnect(self) -> None:
        # target 是机型属性：改它不重连已连接的调试器，但下次连接用新 cfg
        import os
        inst = self.inst
        session = inst.session
        res = self.app.update_machine_params({
            "profile": self.A, "target": "tools/openocd-cfg/target/other.cfg",
            "interface": "cmsis-dap-v2.cfg",
        })
        self.assertTrue(res["ok"])
        self.assertIn("target", res["changed"])
        self.assertEqual(res["rebound_sources"], [self.sid])
        self.assertEqual(os.path.basename(inst.connection.get("target", "")), "other.cfg")
        self.assertEqual(inst.connection.get("iface"), "cmsis-dap-v2.cfg")
        self.assertTrue(inst.connected, "改机型参数不能断开调试器")
        self.assertEqual(inst.session, session)
        self.assertIsNone(inst.connect_sig, "下次 connect 必须用新参数，不能被幂等命中")
        # 落盘
        import profiles
        meta = profiles.read_profile(self.A, scope_server.PROFILES_DIR)
        self.assertTrue(meta["target"].endswith("other.cfg"))
        # 空变更
        same = self.app.update_machine_params({"profile": self.A, "target": meta["target"]})
        self.assertTrue(same.get("unchanged"))

    def test_one_machine_one_debugger_binding(self) -> None:
        # 规则：1 个机型只能绑定 1 个调试器 → 同机型再建 = 复用同一条绑定
        first = self.app.manager.add_source({
            "label": "C-桥", "kind": "attach", "profile": self.C, "rate": 20,
            "connection": {"host": "127.0.0.1", "port": 6767},
        })
        sid1 = str(first["source"]["id"])
        before = len(self.app.manager.sources)
        second = self.app.manager.add_source({
            "label": "又建一个", "kind": "attach", "profile": self.C, "rate": 30,
            "connection": {"host": "127.0.0.1", "port": 6767},
        })
        self.assertTrue(second.get("reused"), "同机型必须复用，不能堆第二条绑定")
        self.assertEqual(str(second["source"]["id"]), sid1)
        self.assertEqual(len(self.app.manager.sources), before)
        self.assertEqual(self.app.manager.get(sid1).rate, 30.0)

    def test_debugger_can_be_referenced_by_multiple_machines(self) -> None:
        # 规则：1 个调试器可被多个机型指定（同端点/同 serial，不同机型）
        first = self.app.manager.add_source({
            "label": "C-桥", "kind": "attach", "profile": self.C, "rate": 20,
            "connection": {"host": "127.0.0.1", "port": 6767},
        })
        other = self.app.manager.add_source({
            "label": "B-桥", "kind": "attach", "profile": self.B, "rate": 20,
            "connection": {"host": "127.0.0.1", "port": 6767},
        })
        self.assertFalse(other.get("reused"), "不同机型 = 各自的绑定（共用同一调试器）")
        a = self.app.manager.get(str(other["source"]["id"]))
        c = self.app.manager.get(str(first["source"]["id"]))
        self.assertEqual(a.connection.get("port"), 6767)
        self.assertEqual(c.connection.get("port"), 6767)

    def test_add_source_repoints_machine_to_new_debugger(self) -> None:
        # 机型已有绑定，又给了新调试器身份 → 该机型改指新调试器
        first = self.app.manager.add_source({
            "label": "C-旧", "kind": "openocd", "profile": self.C, "rate": 20,
            "connection": {"serial": "SN-OLD"},
        })
        sid = str(first["source"]["id"])
        second = self.app.manager.add_source({
            "label": "C-新", "kind": "openocd", "profile": self.C, "rate": 20,
            "connection": {"serial": "SN-NEW"},
        })
        self.assertTrue(second.get("reused"))
        inst = self.app.manager.get(sid)
        self.assertEqual(inst.connection.get("serial"), "SN-NEW", "机型改指新调试器")

    def test_switch_profile_swaps_machines_between_debuggers(self) -> None:
        # 机型唯一性：把调试器1切到调试器2的机型 → 两颗调试器交换机型
        s1 = self.app.manager.add_source({
            "label": "dbg1", "kind": "sim", "profile": self.A, "rate": 20,
            "connection": {},
        })
        s2 = self.app.manager.add_source({
            "label": "dbg2", "kind": "sim", "profile": self.B, "rate": 20,
            "connection": {},
        })
        i1 = self.app.manager.get(str(s1["source"]["id"]))
        i2 = self.app.manager.get(str(s2["source"]["id"]))
        self.app.manager.connect_source(i1.id, {"mode": "sim"})
        res = self.app.manager.switch_profile(i1.id, self.B)
        self.assertEqual(res.get("swapped_with"), i2.id)
        self.assertEqual(i1.profile_id, self.B)
        self.assertEqual(i2.profile_id, self.A, "对方拿走旧机型，不留空")
        self.assertTrue(i1.connected, "切机型不断开调试器1")

    def test_same_endpoint_only_one_sampling(self) -> None:
        # 调试器可被多机型指定，但同一端点同时只能 1 个采样
        a = self.app.manager.add_source({
            "label": "C-桥", "kind": "attach", "profile": self.C, "rate": 20,
            "connection": {"host": "127.0.0.1", "port": 6767},
        })
        b = self.app.manager.add_source({
            "label": "B-桥", "kind": "attach", "profile": self.B, "rate": 20,
            "connection": {"host": "127.0.0.1", "port": 6767},
        })
        ia = self.app.manager.get(str(a["source"]["id"]))
        ib = self.app.manager.get(str(b["source"]["id"]))
        kind = sources_mod.kind_cls("attach")
        # 一端在采（connected）时，另一端连接必须被拒
        ia.connected = True
        ia.backend = object()
        try:
            with self.assertRaises(RuntimeError) as cm:
                self.app.manager._check_probe_exclusive(ib, kind, {})
            self.assertIn("同一调试器同时只能运行一个采样", str(cm.exception))
            self.assertIn(self.C, str(cm.exception))
        finally:
            ia.backend = None
            ia.connected = False

    def test_duplicate_machine_bindings_merged_on_load(self) -> None:
        # 规则：1 机型 1 绑定。同机型两条 → 合并（保留机型与通道一致者）；
        # 同一调试器端点出现在不同机型 = 合法共存，不合并。
        import json
        src_ws = scope_server.WORKSPACE_PATH
        dirty = {
            "schema": 2, "primary": "ch906a", "fusion_rate": 50.0,
            "sources": [
                # 同机型 C 的两条绑定（历史脏数据）→ 合并
                {"id": "ch906a", "label": "CH906A", "kind": "attach",
                 "profile": self.C, "rate": 20.0,
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": [{"id": "c0", "addr": 0x20000000, "size": 4}]},
                {"id": "tcl", "label": "C-桥", "kind": "attach",
                 "profile": self.C, "rate": 20.0,
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": [{"id": "c0", "addr": 0x20000000, "size": 4},
                             {"id": "c1", "addr": 0x20000004, "size": 4}]},
                # 同端点但不同机型 → 保留（调试器被多机型指定是合法的）
                {"id": "bridge-b", "label": "B-桥", "kind": "attach",
                 "profile": self.B, "rate": 20.0,
                 "connection": {"host": "127.0.0.1", "port": 6767},
                 "signals": [{"id": "b0", "addr": 0x20000000, "size": 4}]},
            ],
        }
        with open(src_ws, "w", encoding="utf-8") as f:
            json.dump(dirty, f, ensure_ascii=False)
        import profiles as _profiles
        _profiles.set_active(self.C, scope_server.PROFILES_DIR)
        app2 = _app()
        by_machine = {}
        for inst in app2.manager.sources.values():
            by_machine.setdefault(inst.profile_id, []).append(inst.id)
        self.assertEqual(len(by_machine.get(self.C, [])), 1, "机型 C 只留一条绑定")
        self.assertEqual(len(by_machine.get(self.B, [])), 1, "机型 B 的绑定不受影响")
        keep = app2.manager.get(by_machine[self.C][0])
        self.assertEqual(keep.id, "tcl", "机型与通道一致者优先保留")
        self.assertEqual([s.name for s in keep.signals], ["c0", "c1"],
                         "合并保留 C 目录里的通道")
        self.assertTrue(all(s.key.startswith(keep.id + "::") for s in keep.signals),
                        "并入的通道要按保留者重新编号")

    def test_legacy_migration_picks_kind_from_machine(self) -> None:
        # 无 workspace 时 _migrate_legacy 建源：CH906A 必须走 attach(6767)，
        # 不能硬编码 openocd（拿 DAP 探针读串口模拟器的 0x4000_0000 永远读不到）
        import profiles as _profiles
        from types import SimpleNamespace
        _profiles.set_active("CH906A", scope_server.PROFILES_DIR)
        # 强制走“无 workspace”的迁移路径（同类其它用例可能已经写过 workspace）
        try:
            os.remove(scope_server.WORKSPACE_PATH)
        except OSError:
            pass
        args = SimpleNamespace(
            project=ROOT, axf="", header="", signals="", openocd="", iface="",
            target="", verbose=False, rate=20.0, record_cache_dir=None,
            no_record_cache=True, record_cache_limit_mb=1,
            record_cache_block_points=100)
        app2 = scope_server.App(args)
        app2.save_sampler_config = lambda *a, **k: None
        app2.manager._save_legacy_primary = lambda: None
        inst = app2.manager.primary()
        self.assertEqual(inst.kind, "attach", "CH906A 只能走 TCL 桥")
        self.assertEqual(inst.connection.get("port"), 6767, "桥默认端口 6767")
        self.assertTrue(inst.signals, "迁移时不能丢通道（saved sampler.json）")

    def test_status_payload_is_cheap(self) -> None:
        # status 每秒给每个 SSE 客户端发一次，必须便宜：旧实现 19.6ms/次
        # （机型目录 8ms + openocd 扫描 8ms + 端口探测 0.4s×源数）
        self.app.status_payload()          # 预热缓存
        t0 = time.monotonic()
        for _ in range(10):
            self.app.status_payload()
        per = (time.monotonic() - t0) / 10 * 1000
        self.assertLess(per, 6.0, "status_payload 应 <6ms，实际 %.1fms" % per)

    def test_tcp_probe_never_blocks_on_unreachable(self) -> None:
        # status 路径（fresh=False）绝不能被不可达端点拖住：
        # 旧实现阻塞满 timeout（0.4s），多源叠加会卡死 SSE 线程 → 页面 1 秒才刷新。
        # 注意默认 fresh=True 是给“需要当前真实状态”的低频调用（launch 就绪轮询）。
        host, port = "10.255.255.1", 6767
        t0 = time.monotonic()
        scope_server.tcp_port_open(host, port, timeout=0.4, fresh=False)
        dt = (time.monotonic() - t0) * 1000
        self.assertLess(dt, 200, "status 路径探测不应阻塞: %.0fms" % dt)
        t0 = time.monotonic()
        scope_server.tcp_port_open(host, port, timeout=0.4, fresh=False)
        self.assertLess((time.monotonic() - t0) * 1000, 20, "缓存命中应 <20ms")

    def test_worker_wait_overshoot_is_small(self) -> None:
        # Windows 单次 Event.wait 过冲 1~15.6ms，会让速率表一顿一顿并丢点；
        # _wait 必须切片等待 + 自旋补齐（对齐 Sampler._pace 的策略）。
        import statistics
        w = scope_server.SourceWorker(self.app.manager,
                                      SimpleNamespace(id="w", label="w"))
        periods = []
        t_prev = time.monotonic()
        for _ in range(60):
            w._wait(0.005)   # 200Hz 周期
            now = time.monotonic()
            periods.append((now - t_prev) * 1000.0)
            t_prev = now
        p95 = sorted(periods)[int(len(periods) * 0.95)]
        self.assertLess(statistics.median(periods), 5.6,
                        "等待中位数过冲应 <0.6ms：%.2fms"
                        % statistics.median(periods))
        self.assertLess(p95, 6.5, "p95 过冲应 <1.5ms：%.2fms" % p95)

    def test_connect_is_idempotent(self) -> None:
        session = self.inst.session
        res = self.app.manager.connect_source(self.sid, {"mode": "sim"})
        self.assertTrue(res.get("unchanged"))
        self.assertEqual(self.inst.session, session)
        self.assertTrue(self.inst.connected)
        # force 才允许真正重建
        res2 = self.app.manager.connect_source(
            self.sid, {"mode": "sim", "force": True})
        self.assertFalse(res2.get("unchanged"))
        self.assertNotEqual(self.inst.session, session)

    def test_empty_config_does_not_wipe_background_sampling(self) -> None:
        before = [s.key for s in self.inst.signals]
        out = self.app.apply_config({"signals": []})
        self.assertTrue(out.get("unchanged"))
        self.assertEqual([s.key for s in self.inst.signals], before)
        sampler_keys = [s.key for s in self.app.sampler.signals]
        self.assertTrue(set(before).issubset(set(sampler_keys)), sampler_keys)

    def test_attach_empty_config_is_unchanged(self) -> None:
        before = [s.key for s in self.inst.signals]
        out = self.app.apply_config({"signals": [], "attach": True})
        self.assertTrue(out.get("unchanged"))
        self.assertTrue(out.get("empty_ignored"))
        self.assertEqual([s.key for s in self.inst.signals], before)

    def test_bind_and_unbind_keep_connection(self) -> None:
        session = self.inst.session
        res = self.app.manager.bind_machine(self.C, {"source": self.sid})
        self.assertTrue(res["ok"])
        self.assertEqual(self.inst.profile_id, self.C)
        self.assertTrue(self.inst.connected)
        self.assertEqual(self.inst.session, session)
        self.assertEqual(self.app.manager.primary_id, self.sid)
        # 机型目录里能看到这条绑定
        payload = self.app.machines_payload()
        item = next(x for x in payload["items"] if x["id"] == self.C)
        self.assertEqual([b["id"] for b in item["bindings"]], [self.sid])
        self.assertEqual(item["bindings"][0]["machine"], self.C)
        self.assertTrue(item["bindings"][0]["debugger"].startswith("sim:"))

        out = self.app.manager.unbind_machine(self.C)
        self.assertEqual(out["unbound"], [self.sid])
        self.assertTrue(self.inst.connected, "解绑只摘机型，不能断调试器")
        self.assertEqual(self.inst.profile_id, "")
        self.assertEqual(self.inst.signals, [])
        self.assertEqual(self.inst.session, session)

    def test_debug_param_rate_change_does_not_reconnect(self) -> None:
        session = self.inst.session
        res = self.app.manager.apply_debug_params(self.sid, {"rate": 20})
        self.assertFalse(res["changed"])
        self.assertFalse(res["reconnected"])
        self.assertEqual(self.inst.session, session)
        self.assertEqual(self.inst.rate, 20.0)

    def test_debug_param_launch_change_reconnects_once(self) -> None:
        session = self.inst.session
        res = self.app.manager.apply_debug_params(
            self.sid, {"launch": {"note": "test"}, "reconnect": True})
        self.assertTrue(res["changed"])
        self.assertTrue(res["reconnected"])
        self.assertTrue(self.inst.connected)
        self.assertNotEqual(self.inst.session, session)
        # 采样集不因子系统参数变化而丢
        self.assertTrue(self.inst.signals)

    def test_debug_param_without_reconnect_reports_required(self) -> None:
        session = self.inst.session
        res = self.app.manager.apply_debug_params(
            self.sid, {"launch": {"note": "later"}, "reconnect": False})
        self.assertTrue(res["changed"])
        self.assertFalse(res["reconnected"])
        self.assertTrue(res["reconnect_required"])
        self.assertEqual(self.inst.session, session)


if __name__ == "__main__":
    unittest.main()
