#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分层 API 的 HTTP 端到端回归（不碰真实机型/通道）。

覆盖新路由：
  GET  /api/machines
  POST /api/profiles/switch        （不断开、优先绑定源）
  POST /api/sources/<id>/connect   （幂等）
  POST /api/sources/<id>/params    （只改调试参数）
  POST /api/config {signals:[]}    （空集保护）
  POST /api/machines/<id>/unbind   （调试器保留）
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import scope_server  # noqa: E402
from support import isolate_runtime, make_profile  # noqa: E402


class LayersApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._restore = isolate_runtime(prefix="ms-layers-api-")
        root = scope_server.PROFILES_DIR
        cls.A = make_profile(root, "API-A", variables=("a0", "a1"), mcu="A")
        cls.B = make_profile(root, "API-B", variables=("a1", "b0"), mcu="B")
        import profiles
        profiles.save_config(cls.B, {
            "machine": cls.B,
            "rows": [{"id": "a1", "name": "a1", "table": True, "plot": True}],
        }, root)
        args = SimpleNamespace(
            project=ROOT, axf="", header="", signals="",
            openocd="", iface="", target="", verbose=False, rate=50.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        cls.app = scope_server.App(args)
        cls.app.save_sampler_config = lambda *a, **k: None
        cls.app.manager._save_legacy_primary = lambda: None
        added = cls.app.manager.add_source({
            "label": "api-probe", "kind": "sim", "profile": cls.A, "rate": 50,
            "connection": {},
        })
        cls.sid = str(added["source"]["id"])
        cls.app.manager.connect_source(cls.sid, {"mode": "sim"})
        # 真实页面在新建/选中源后会调 set_primary；这里同样把当前绑定设到该源，
        # 否则 App 还会停在迁移出来的 legacy 源上。
        cls.app.manager.set_primary(cls.sid)
        # 测试只保留这一个绑定，避免 legacy 迁移源影响“单源自动绑定”的分支。
        for other in list(cls.app.manager.sources.values()):
            if other.id != cls.sid:
                cls.app.manager.remove_source(other.id)
        cls.server = scope_server.Server(("127.0.0.1", 0), scope_server.Handler)
        cls.server.app = cls.app
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.app.manager.disconnect_source(cls.sid, quiet=True)
        except Exception:
            pass
        cls.server.shutdown()
        cls.server.server_close()
        cls._restore()

    def setUp(self) -> None:
        # 每个用例都从 A 机型的已连接绑定开始，避免共享状态改变执行顺序语义。
        inst = self.app.manager.get(self.sid)
        if inst.profile_id != self.A:
            self.app.manager.switch_profile(self.sid, self.A)

    def _req(self, path: str, payload=None, method: str = "GET"):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=data, method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return json.loads(exc.read().decode("utf-8"))

    def test_machines_payload_exposes_bindings(self) -> None:
        out = self._req("/api/machines")
        item = next(x for x in out["items"] if x["id"] == self.A)
        self.assertEqual([b["id"] for b in item["bindings"]], [self.sid])
        self.assertEqual(item["bindings"][0]["machine"], self.A)
        self.assertTrue(item["bindings"][0]["debugger"].startswith("sim:"))

    def test_switch_profile_keeps_connection(self) -> None:
        inst = self.app.manager.get(self.sid)
        session = inst.session
        out = self._req("/api/profiles/switch", {"id": self.B}, "POST")
        self.assertTrue(out["ok"])
        self.assertTrue(out["still_connected"])
        self.assertEqual(out["source"], self.sid)
        self.assertEqual(inst.session, session)
        self.assertTrue(inst.connected)
        self.assertEqual(inst.profile_id, self.B)
        # a1 在 B 里仍然存在，地址换新；a0 被丢弃
        self.assertEqual([s.name for s in inst.signals], ["a1"])

    def test_connect_is_idempotent_over_http(self) -> None:
        inst = self.app.manager.get(self.sid)
        session = inst.session
        out = self._req("/api/sources/%s/connect" % self.sid,
                        {"mode": "sim"}, "POST")
        self.assertTrue(out.get("unchanged"))
        self.assertEqual(inst.session, session)
        self.assertTrue(inst.connected)

    def test_empty_config_is_ignored_over_http(self) -> None:
        before = [s.key for s in self.app.manager.get(self.sid).signals]
        out = self._req("/api/config", {"signals": []}, "POST")
        self.assertTrue(out.get("unchanged"))
        self.assertTrue(out.get("empty_ignored"))
        self.assertEqual([s.key for s in self.app.manager.get(self.sid).signals],
                         before)

    def test_debug_params_rate_only_does_not_reconnect(self) -> None:
        inst = self.app.manager.get(self.sid)
        session = inst.session
        out = self._req("/api/sources/%s/params" % self.sid,
                        {"rate": 20}, "POST")
        self.assertTrue(out["ok"])
        self.assertFalse(out["changed"])
        self.assertFalse(out["reconnected"])
        self.assertEqual(inst.session, session)

    def test_add_source_without_target_picks_machine_target(self) -> None:
        # 页面不再发 target：服务端必须按机型自己选 cfg（分层模型 L2/L3 分离）
        import os
        import profiles
        meta = profiles.read_profile(self.A, self.app.profiles_root)
        meta["target"] = "tools/openocd-cfg/target/a-machine.cfg"
        profiles.write_profile(meta, self.app.profiles_root)
        out = self._req("/api/sources", {
            "label": "no-target", "kind": "openocd", "profile": self.A,
            "rate": 50, "connection": {"serial": "SN-NO-TARGET"},
        }, "POST")
        self.assertTrue(out["ok"])
        inst = self.app.manager.get(str(out["source"]["id"]))
        try:
            self.assertEqual(os.path.basename(inst.connection.get("target", "")),
                             "a-machine.cfg", "target 应由机型决定，而不是页面")
            self.assertEqual(inst.connection.get("serial"), "SN-NO-TARGET")
        finally:
            # 不污染其它用例的绑定列表
            self.app.manager.remove_source(inst.id)

    def test_debugger_registry_crud_and_bind(self) -> None:
        # 调试器独立注册表：可新增 IP/TCL 端点，机型只绑定调试器
        inst = self.app.manager.get(self.sid)
        orig_dbg = str(inst.debugger_id or "")
        out = self._req("/api/debuggers", {
            "label": "测试桥", "kind": "attach",
            "connection": {"host": "127.0.0.1", "port": 6788},
        }, "POST")
        self.assertTrue(out["ok"])
        did = out["debugger"]["id"]
        self.assertTrue(did.startswith("tcl:"))
        try:
            listed = self._req("/api/debuggers")["debuggers"]
            self.assertTrue(any(d["id"] == did for d in listed))
            # 绑定到机型：会就地改造该机型的绑定（不留空壳源）
            bound = self._req("/api/machines/%s/bind" % self.A,
                              {"debugger": did}, "POST")
            self.assertTrue(bound["ok"])
            self.assertEqual(inst.kind, "attach")
            self.assertEqual(inst.connection.get("port"), 6788)
            self.assertEqual(inst.debugger_id, did)
            # 被绑定的调试器不能删
            bad = self._req("/api/debuggers/%s" % did, None, "DELETE")
            self.assertFalse(bad.get("ok", False))
        finally:
            # 恢复 A 的原绑定（并重新连上），删掉测试调试器，避免污染其它用例
            if orig_dbg:
                self._req("/api/machines/%s/bind" % self.A,
                          {"debugger": orig_dbg}, "POST")
                self._req("/api/sources/%s/connect" % self.sid,
                          {"mode": "sim", "force": True}, "POST")
            self._req("/api/debuggers/%s" % did, None, "DELETE")

    def test_mcu_registry_crud_and_apply(self) -> None:
        import profiles as _profiles
        root = scope_server.PROFILES_DIR
        pid = make_profile(root, "MCU-T", variables=("x0",))
        # make_profile 只写 profile.json，不会登记到索引；型号库的 used_by 走索引
        idx = _profiles.load_index(root)
        if pid not in idx["items"]:
            idx["items"].append(pid)
            _profiles.save_index(idx, root)
        out = self._req("/api/mcus", {
            "mcu": "TESTMCU", "arch": "riscv", "note": "unit",
        }, "POST")
        self.assertTrue(out["ok"])
        mid = out["mcu"]["id"]
        self.assertTrue(any(m["id"] == mid for m in self._req("/api/mcus")["mcus"]))
        applied = self._req("/api/mcus/%s/apply" % mid, {"profile": pid}, "POST")
        self.assertTrue(applied["ok"])
        meta = _profiles.read_profile(pid, root)
        self.assertEqual(meta["mcu"], "TESTMCU")
        self.assertEqual(meta["arch"], "riscv")
        # 仍被机型引用时不能删
        bad = self._req("/api/mcus/%s" % mid, None, "DELETE")
        self.assertFalse(bad.get("ok", False))
        _profiles.delete_profile(pid, root)
        ok = self._req("/api/mcus/%s" % mid, None, "DELETE")
        self.assertTrue(ok.get("ok"))

    def test_mcu_rename_keeps_machine_links(self) -> None:
        import profiles as _profiles
        root = scope_server.PROFILES_DIR
        p1 = make_profile(root, "REN-A", variables=("a0",))
        p2 = make_profile(root, "REN-B", variables=("b0",))
        idx = _profiles.load_index(root)
        for pid in (p1, p2):
            if pid not in idx["items"]:
                idx["items"].append(pid)
        _profiles.save_index(idx, root)
        out = self._req("/api/mcus", {"mcu": "RENMCU", "arch": "cw32"}, "POST")
        mid = out["mcu"]["id"]
        self.assertTrue(mid.startswith("mcu:"), "新模型应有稳定唯一 ID")
        for pid in (p1, p2):
            self.assertTrue(self._req("/api/mcus/%s/apply" % mid,
                                      {"profile": pid}, "POST")["ok"])
        # 改名：ID 不变，两个机型的 mcu/mcu_id 同步，别的字段不动
        before = {pid: _profiles.read_profile(pid, root) for pid in (p1, p2)}
        renamed = self._req("/api/mcus", {
            "id": mid, "mcu": "RENMCU-NEW", "arch": "cw32",
        }, "POST")
        self.assertTrue(renamed["ok"])
        self.assertEqual(renamed["mcu"]["id"], mid, "改名不能换 ID")
        for pid in (p1, p2):
            meta = _profiles.read_profile(pid, root)
            self.assertEqual(meta["mcu"], "RENMCU-NEW")
            self.assertEqual(meta["mcu_id"], mid)
            self.assertEqual(meta.get("note"), before[pid].get("note"))
            self.assertEqual(meta.get("source"), before[pid].get("source"))
        row = next(m for m in renamed["mcus"] if m["id"] == mid)
        self.assertEqual(len(row["used_by"]), 2)

    def test_service_toggle_route(self) -> None:
        # 带 launch 配置的绑定：手动 stop 是 no-op（没进程）；未知 action 报错
        added = self.app.manager.add_source({
            "label": "svc-bridge", "kind": "attach",
            "rate": 20,
            "connection": {"host": "127.0.0.1", "port": 6799},
            "launch": {"cmd": ["python", "-c", "pass"], "timeout": 3,
                       "web_port": 6798},
        })
        sid = str(added["source"]["id"])
        inst = self.app.manager.get(sid)
        try:
            self.assertTrue(bool(inst._launch_cfg()), "launch 配置应生效")
            self.assertIn("launch", {x["id"]: x for x in
                                     self._req("/api/sources")["sources"]}[sid])
            # stop（没有进程）→ ok
            out = self._req("/api/sources/%s/service" % sid,
                            {"action": "stop"}, "POST")
            self.assertTrue(out["ok"])
            self.assertIsNone(inst.launch_proc)
            # 未知 action → 错误
            bad = self._req("/api/sources/%s/service" % sid,
                            {"action": "explode"}, "POST")
            self.assertFalse(bad.get("ok", False))
            self.assertIn("start", str(bad.get("error") or ""))
        finally:
            self.app.manager.remove_source(sid)

    def test_service_route_rejects_no_launch_binding(self) -> None:
        out = self._req("/api/sources/%s/service" % self.sid,
                        {"action": "start"}, "POST")
        self.assertFalse(out.get("ok", False))
        self.assertIn("launch", str(out.get("error") or ""))

    def test_unbind_keeps_debugger_alive(self) -> None:
        inst = self.app.manager.get(self.sid)
        session = inst.session
        out = self._req("/api/machines/%s/unbind" % inst.profile_id,
                        {"source": self.sid}, "POST")
        self.assertTrue(out["ok"])
        self.assertEqual(out["unbound"], [self.sid])
        self.assertTrue(inst.connected)
        self.assertEqual(inst.session, session)
        self.assertEqual(inst.profile_id, "")
        self.assertEqual(inst.signals, [])


if __name__ == "__main__":
    unittest.main()
