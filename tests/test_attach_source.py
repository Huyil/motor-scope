#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""attach 源（外部 TCL 端点）的连接与控制回归。

现场故障：``_attach_session`` 曾经按旧顺序 ``AttachedSource(host, port, client)``
构造，于是 ``self.client`` 变成一个字符串——采样侥幸走 ``_inner`` 还能出值，
但 ``read_word``/``write``/``info`` 全部报 ``'str' object has no attribute ...``，
源一旦成为“当前源”，``/api/status`` 直接 500，页面上就是“连不上”。

这里用两种端点验证：一个最小假 TCL 桥（不依赖任何外部包），以及仓库自带的
CH906A 桥（可用时跑真实寄存器读/写）。
"""
from __future__ import annotations

import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ocd  # noqa: E402
import scope_server  # noqa: E402

from support import isolate_runtime  # noqa: E402

DELIM = b"\x1a"


class _FakeTclHandler(socketserver.BaseRequestHandler):
    """最小 OpenOCD TCL 端点：ms_read / read_memory / mww。"""

    def handle(self) -> None:
        mem = self.server.mem
        only_read_memory = bool(getattr(self.server, "only_read_memory", False))
        buf = b""
        while True:
            try:
                chunk = self.request.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while DELIM in buf:
                raw, _, buf = buf.partition(DELIM)
                text = raw.decode("utf-8", "replace").strip()
                out = ""
                if text.startswith("proc "):
                    out = ""
                elif text.startswith("ms_read") and only_read_memory:
                    # 模拟只实现 read_memory 原语、不认 ms_read/proc 的第三方桥
                    out = ""
                elif text.startswith("ms_read"):
                    body = text[text.find("{") + 1:text.rfind("}")]
                    words = []
                    for part in body.strip("{} ").split("} {"):
                        addr_text, count_text = part.split()
                        addr, count = int(addr_text, 0), int(count_text)
                        for i in range(count):
                            words.append(mem.get(addr + i * 4, 0))
                    out = " ".join(str(w) for w in words)
                elif text.startswith("read_memory"):
                    _, addr_text, _bits, count_text = text.split()[:4]
                    addr, count = int(addr_text, 0), int(count_text)
                    out = " ".join(str(mem.get(addr + i * 4, 0)) for i in range(count))
                elif text.split()[:1] and text.split()[0] in ("mww", "mwh", "mwb"):
                    _, addr_text, value_text = text.split()[:3]
                    mem[int(addr_text, 0)] = int(value_text, 0) & 0xFFFFFFFF
                try:
                    self.request.sendall(out.encode() + DELIM)
                except OSError:
                    return


class _FakeTclServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class AttachSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ms-attach-")
        # 沙箱：workspace/profiles 都写临时目录；本用例自造通道，不用真实机型
        self._restore_runtime = isolate_runtime(prefix="ms-attach-rt-", profiles=False)
        args = SimpleNamespace(
            project=PROJECT_ROOT, axf="", header="",
            signals=os.path.join(PROJECT_ROOT, "signals.json"),
            openocd="", iface="", target="", verbose=False, rate=100.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        self.app = scope_server.App(args)
        self.app.source = None
        self.app.save_sampler_config = lambda *a, **k: None
        self.app.manager._save_legacy_primary = lambda: None
        self.server = None
        self.extra_stops = []

    def tearDown(self) -> None:
        try:
            self.app.manager.disconnect_all()
        except Exception:
            pass
        for stop in self.extra_stops:
            try:
                stop()
            except Exception:
                pass
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        self._restore_runtime()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 最小假桥 --------------------------------------------------------
    def _fake_bridge(self, mem=None, only_read_memory=False):
        self.server = _FakeTclServer(("127.0.0.1", 0), _FakeTclHandler)
        self.server.mem = dict(mem or {})
        self.server.only_read_memory = only_read_memory
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.1}, daemon=True).start()
        return self.server.server_address[1]

    def _attach(self, port: int, signals=None) -> str:
        payload = {"label": "TCL", "kind": "attach", "rate": 20,
                   "connection": {"host": "127.0.0.1", "port": port}}
        if signals:
            payload["signals"] = signals
        res = self.app.manager.add_source(payload)
        sid = res["source"]["id"]
        self.app.manager.connect_source(
            sid, {"mode": "attach", "host": "127.0.0.1", "port": port})
        return sid

    # -- 用例 ------------------------------------------------------------
    def test_attach_backend_is_the_tcl_client(self) -> None:
        port = self._fake_bridge({0x20000000: 0x1234})
        sid = self._attach(port, signals=[
            {"id": "x", "name": "x", "addr": 0x20000000, "size": 4}])
        inst = self.app.manager.get(sid)
        self.assertTrue(inst.connected)
        self.assertIsInstance(inst.backend.client, ocd.TclClient)
        self.assertEqual(inst.backend.client.port, port)
        # 现场症状：这两个调用原来拿到字符串就炸
        self.assertTrue(inst.backend.info()["connected"])
        self.assertEqual(inst.backend.read_word(0x20000000), 0x1234)
        self.assertEqual(inst.status()["tcl"], "127.0.0.1:%d" % port)

    def test_attach_samples_and_writes(self) -> None:
        port = self._fake_bridge({0x40000008: 0x0B40})
        sid = self._attach(port, signals=[
            {"id": "vset", "name": "vset", "addr": 0x40000008, "size": 4,
             "signed": True, "scale": 1e-3, "unit": "V"}])
        inst = self.app.manager.get(sid)
        for _ in range(40):
            if inst.last_values:
                break
            time.sleep(0.02)
        key = inst.signals[0].key
        self.assertEqual(inst.last_values.get(key), 0x0B40)
        res = self.app.write_value({"source": sid, "addr": 0x40000008,
                                    "size": 4, "value": 3300})
        self.assertTrue(res["verified"])
        self.assertEqual(self.server.mem[0x40000008], 3300)

    def test_primary_attach_does_not_break_status(self) -> None:
        port = self._fake_bridge({0x20000000: 7})
        sid = self._attach(port, signals=[
            {"id": "x", "name": "x", "addr": 0x20000000, "size": 4}])
        self.app.manager.set_primary(sid)
        st = self.app.status_payload()   # /api/status 与 SSE 都走这里
        self.assertEqual(st["source"]["kind"], "attach")
        self.assertTrue(st["source"]["connected"])

    def test_disconnect_releases_bridge(self) -> None:
        port = self._fake_bridge({})
        sid = self._attach(port)
        inst = self.app.manager.get(sid)
        client = inst.backend.client
        self.app.manager.disconnect_source(sid)
        self.assertFalse(inst.connected)
        self.assertFalse(client.connected)
        self.assertEqual(self.server.mem, {})

    def test_read_memory_only_bridge_falls_back(self) -> None:
        port = self._fake_bridge({0x20000000: 0x55}, only_read_memory=True)
        sid = self._attach(port, signals=[
            {"id": "x", "name": "x", "addr": 0x20000000, "size": 4}])
        inst = self.app.manager.get(sid)
        self.assertTrue(inst.connected)
        self.assertFalse(inst.backend.client.use_ms_read)
        self.assertEqual(inst.backend.read_word(0x20000000), 0x55)
        for _ in range(40):
            if inst.last_values:
                break
            time.sleep(0.02)
        self.assertEqual(inst.last_values.get(inst.signals[0].key), 0x55)

    def test_silent_endpoint_fails_connect_with_reason(self) -> None:
        """端点接受连接但什么都不回：必须报错，而不是“已连接但全是空白”。"""
        self.server = _FakeTclServer(("127.0.0.1", 0), _FakeTclHandler)
        self.server.mem = {}
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.1}, daemon=True).start()
        port = self.server.server_address[1]
        res = self.app.manager.add_source({
            "label": "MUTE", "kind": "attach", "rate": 20,
            "connection": {"host": "127.0.0.1", "port": port},
            "signals": [{"id": "x", "name": "x", "addr": 0x20000000, "size": 4}]})
        sid = res["source"]["id"]

        def mute(handler):
            buf = b""
            while True:
                try:
                    chunk = handler.request.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while DELIM in buf:
                    _, _, buf = buf.partition(DELIM)
                    try:
                        handler.request.sendall(DELIM)
                    except OSError:
                        return

        original = _FakeTclHandler.handle
        _FakeTclHandler.handle = mute
        try:
            with self.assertRaises(RuntimeError) as cm:
                self.app.manager.connect_source(
                    sid, {"mode": "attach", "host": "127.0.0.1", "port": port})
            self.assertIn("不回数据", str(cm.exception))
            self.assertFalse(self.app.manager.get(sid).connected)
        finally:
            _FakeTclHandler.handle = original

    # -- 真桥（可选） ----------------------------------------------------
    def _ch906a_bridge(self):
        tool = os.path.join(PROJECT_ROOT, "custom", "ch906a-tool")
        if not os.path.isdir(tool):
            self.skipTest("仓库没有 custom/ch906a-tool")
        if tool not in sys.path:
            sys.path.insert(0, tool)
        try:
            from ch906a.client import CH906
            from ch906a.motorscope import (RegisterWriter, SamplerThread,
                                           TclBridge)
            from ch906a.simulator import SimulatedCH906
        except Exception as exc:  # 缺 pyserial 等依赖时跳过，不算失败
            self.skipTest("无法导入 ch906a: %s" % exc)
        lock = threading.Lock()
        client = CH906(SimulatedCH906(load=10.0))
        bridge = TclBridge("127.0.0.1", 0)
        bridge.writer = RegisterWriter(client, bridge, lock)
        port = bridge.start()
        sampler = SamplerThread(client, bridge, 20, lock=lock)
        sampler.start()
        self.extra_stops.append(sampler.stop)
        self.extra_stops.append(bridge.stop)
        time.sleep(0.2)
        return bridge, port

    def test_ch906a_bridge_connect_read_write(self) -> None:
        bridge, port = self._ch906a_bridge()
        sid = self._attach(port, signals=[
            {"id": "CH906A.vset", "name": "vset", "addr": 0x40000008,
             "size": 4, "signed": True, "scale": 1e-3, "unit": "V"},
            {"id": "CH906A.device_id", "name": "id", "addr": 0x40000024,
             "size": 4, "signed": False},
            {"id": "CH906A.sample_count", "name": "n", "addr": 0x4000001C,
             "size": 4, "signed": False},
        ])
        inst = self.app.manager.get(sid)
        self.assertTrue(inst.connected, inst.error)
        self.assertEqual(inst.backend.read_word(0x40000024), 0x906A)
        res = self.app.write_value({"source": sid, "addr": 0x40000008,
                                    "size": 4, "value": 5000})
        self.assertTrue(res["verified"])
        self.assertEqual(inst.backend.read_word(0x40000008), 5000)
        self.assertAlmostEqual(bridge.snapshot.vset, 5.0, places=3)
        # 采样能看到设备计数在涨（与寄存器读出同源）
        for _ in range(60):
            if (inst.last_values.get(inst.signals[2].key) or 0) > 0:
                break
            time.sleep(0.02)
        self.assertGreater(inst.last_values.get(inst.signals[2].key) or 0, 0)


if __name__ == "__main__":
    unittest.main()
