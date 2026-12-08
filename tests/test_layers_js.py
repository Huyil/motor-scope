#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""前端分层纯逻辑（web/layers.js）的 node 单测入口。

没有 node 时跳过，不阻塞只装了 Python 的部署环境。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
JS_TEST = os.path.join(HERE, "js", "layers.test.js")
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "node 未安装，跳过前端纯逻辑测试")
class LayersJsTest(unittest.TestCase):
    def test_frontend_layer_logic(self) -> None:
        proc = subprocess.run(
            [NODE, JS_TEST], cwd=ROOT, capture_output=True, text=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode, 0,
            "web/layers.js 单测失败:\n%s\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn("js tests passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
