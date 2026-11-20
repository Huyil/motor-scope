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
        self.mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        self.logs = []
        self.mgr.app = SimpleNamespace(add_log=lambda m: self.logs.append(m))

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

    def test_status_flags(self):
        inst = self.make_inst(free_port())
        st = inst.status()
        self.assertTrue(st["launch"])
        self.assertFalse(st["launch_owned"])


if __name__ == "__main__":
    unittest.main()
