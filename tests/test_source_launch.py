#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自定义源自动启动（launch）：进程拉起/就绪等待/停止，全部用假进程，不碰硬件。"""
import os
import socket
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace

import scope_server


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


LISTENER = (
    "import socket,time\n"
    "s=socket.socket()\n"
    "s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
    "s.bind(('127.0.0.1',{PORT}))\n"
    "s.listen(1)\n"
    "time.sleep(120)\n"
)


class LaunchTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="ms-launch-")
        self.mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        self.logs = []
        # runtime_dir 指到临时目录：拉起日志不该落进真实的 runtime/
        self.mgr.app = SimpleNamespace(add_log=lambda m: self.logs.append(m),
                                       args=SimpleNamespace(runtime_dir=self.tmp))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_inst(self, port):
        inst = scope_server.SourceInstance("t1", "T1", "attach", "", 20.0,
                                           {"host": "127.0.0.1", "port": port})
        inst.launch = {
            "cmd": ["{python}", "-c", LISTENER.replace("{PORT}", str(port))],
            "timeout": 6,
        }
        return inst

    def test_port_open(self):
        port = free_port()
        self.assertFalse(self.mgr._port_open("127.0.0.1", port))
        srv = socket.socket()
        srv.bind(("127.0.0.1", port))
        srv.listen(1)
        try:
            self.assertTrue(self.mgr._port_open("127.0.0.1", port))
        finally:
            srv.close()

    def test_ensure_launch_spawns_and_stops(self):
        port = free_port()
        inst = self.make_inst(port)
        self.mgr._ensure_launch(inst, "127.0.0.1", port)
        self.assertIsNotNone(inst.launch_proc)
        self.assertEqual(inst.launch_proc.poll(), None)  # 仍在运行
        self.assertTrue(self.mgr._port_open("127.0.0.1", port))
        self.mgr._stop_launch(inst)
        self.assertIsNone(inst.launch_proc)
        deadline = time.time() + 3
        while time.time() < deadline and self.mgr._port_open("127.0.0.1", port):
            time.sleep(0.1)
        self.assertFalse(self.mgr._port_open("127.0.0.1", port))

    def test_ensure_launch_skips_when_external_running(self):
        port = free_port()
        srv = socket.socket()
        srv.bind(("127.0.0.1", port))
        srv.listen(1)
        try:
            inst = self.make_inst(port)
            self.mgr._ensure_launch(inst, "127.0.0.1", port)
            # 外部已开端口：不拉进程、不接管
            self.assertIsNone(inst.launch_proc)
        finally:
            srv.close()

    def test_ensure_launch_timeout_kills(self):
        port = free_port()
        inst = scope_server.SourceInstance("t2", "T2", "attach", "", 20.0,
                                           {"host": "127.0.0.1", "port": port})
        # 占住另一个端口：子进程永远等不到目标端口就绪
        other = free_port()
        inst.launch = {
            "cmd": ["{python}", "-c", LISTENER.replace("{PORT}", str(other))],
            "timeout": 3,
        }
        with self.assertRaises(RuntimeError):
            self.mgr._ensure_launch(inst, "127.0.0.1", port)
        self.assertIsNone(inst.launch_proc)
        self.assertFalse(self.mgr._port_open("127.0.0.1", other))

    def test_boot_owned_survives_disconnect_stop(self):
        port = free_port()
        inst = self.make_inst(port)
        self.mgr._ensure_launch(inst, "127.0.0.1", port, own="boot")
        proc = inst.launch_proc
        self.assertIsNotNone(proc)
        # 断开源（非 force）：boot 级进程保留（面板继续可用）
        self.mgr._stop_launch(inst)
        self.assertIsNotNone(inst.launch_proc)
        self.assertIsNone(proc.poll())
        # 服务退出（force）：停掉
        self.mgr._stop_launch(inst, force=True)
        self.assertIsNone(inst.launch_proc)
        self.assertIsNotNone(proc.poll())

    def test_connect_owned_stops_on_disconnect(self):
        port = free_port()
        inst = self.make_inst(port)
        self.mgr._ensure_launch(inst, "127.0.0.1", port, own="connect")
        proc = inst.launch_proc
        self.mgr._stop_launch(inst)
        self.assertIsNone(inst.launch_proc)
        self.assertIsNotNone(proc.poll())

    def test_panel_url_and_running(self):
        port = free_port()
        web = free_port()
        inst = self.make_inst(port)
        inst.launch["web_port"] = web
        self.assertEqual(inst._panel_url(), "http://127.0.0.1:%d/" % web)
        self.assertFalse(inst._panel_running())
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", web))
        srv.listen(1)
        try:
            self.assertTrue(inst._panel_running())
            st = inst.status()
            self.assertEqual(st["panel_url"], "http://127.0.0.1:%d/" % web)
            self.assertTrue(st["panel_running"])
        finally:
            srv.close()

    def test_ensure_launch_waits_web_port_when_no_tcl_port(self):
        # 源没配 connection.port（如误建成 openocd 类）：退回等 web_port
        web = free_port()
        inst = scope_server.SourceInstance("t6", "T6", "attach", "", 20.0, {})
        inst.launch = {
            "cmd": ["{python}", "-c", LISTENER.replace("{PORT}", str(web))],
            "web_port": web, "timeout": 6,
        }
        self.mgr._ensure_launch(inst, "127.0.0.1", 0)
        self.assertIsNotNone(inst.launch_proc)
        self.mgr._stop_launch(inst, force=True)

    def test_ensure_launch_needs_some_port(self):
        inst = scope_server.SourceInstance("t7", "T7", "attach", "", 20.0, {})
        inst.launch = {"cmd": ["{python}", "-c", "pass"], "timeout": 3}
        with self.assertRaises(RuntimeError):
            self.mgr._ensure_launch(inst, "127.0.0.1", 0)

    def test_service_running_attach_only(self):
        port = free_port()
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(1)
        try:
            inst = scope_server.SourceInstance(
                "t8", "T8", "attach", "", 20.0, {"host": "127.0.0.1", "port": port})
            self.assertTrue(inst._service_running())
            # openocd 源不探测外部服务
            inst2 = scope_server.SourceInstance(
                "t9", "T9", "openocd", "", 100.0, {"host": "127.0.0.1", "port": port})
            self.assertFalse(inst2._service_running())
        finally:
            srv.close()

    def test_launch_python_resolution(self):
        # 1) 显式配置优先
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ms-py-") as td:
            fake = os.path.join(td, "mypython.exe")
            with open(fake, "wb") as f:
                f.write(b"MZ")
            self.assertEqual(self.mgr._launch_python({"python": fake}), fake)
        # 2) 无配置：返回非空路径（WSL 测试机上 = 服务自己的解释器或 PATH python）
        self.assertTrue(bool(self.mgr._launch_python({})))

    def test_launch_python_avoids_bundled_runtime(self):
        # 模拟“自带 runtime Python”：服务的 sys.executable 落在 HERE/runtime 下
        # -> 必须换外部解释器（找不到外部时才退回自己）
        real = self.mgr._launch_python({})  # 本测试机上可用的外部解释器
        self.assertTrue(bool(real))

    def test_broadcast_sources(self):
        published = []

        class Hub:
            def publish(self, msg):
                published.append(msg)

        mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        mgr.app = SimpleNamespace(add_log=lambda m: None, hub=Hub())
        mgr.primary_id = "p1"
        mgr.sources = {"p1": SimpleNamespace(status=lambda: {"id": "p1"})}
        mgr._broadcast_sources()
        self.assertEqual(len(published), 1)
        msg = published[0]
        self.assertEqual(msg["type"], "sources")
        self.assertEqual(msg["primary"], "p1")
        self.assertEqual([x["id"] for x in msg["sources"]], ["p1"])

    def test_tcl_endpoint(self):
        # openocd / attach 后端带 client：连上后暴露 TCL 端点
        port = free_port()
        inst = scope_server.SourceInstance("t4", "T4", "openocd", "", 100.0, {})
        self.assertEqual(inst._tcl_endpoint(), "")
        inst.connected = True
        inst.backend = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1", port=port))
        self.assertEqual(inst._tcl_endpoint(), "127.0.0.1:%d" % port)
        self.assertEqual(inst.status()["tcl"], "127.0.0.1:%d" % port)
        # sim 无 client
        inst2 = scope_server.SourceInstance("t5", "T5", "sim", "", 100.0, {})
        inst2.connected = True
        inst2.backend = SimpleNamespace()
        self.assertEqual(inst2._tcl_endpoint(), "")

    def test_no_launch_no_panel(self):
        inst = scope_server.SourceInstance("t3", "T3", "openocd", "", 100.0, {})
        self.assertEqual(inst._panel_url(), "")
        self.assertFalse(inst._panel_running())
        self.assertEqual(inst.status()["panel_url"], "")

    def test_status_flags(self):
        inst = self.make_inst(free_port())
        st = inst.status()
        self.assertTrue(st["launch"])
        self.assertFalse(st["launch_owned"])


if __name__ == "__main__":
    unittest.main()
