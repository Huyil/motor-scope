#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""硬件测试安全闸：只允许 H7-TOOL，默认跳过。

用法：
    from hw_guard import require_h7tool
    class X(unittest.TestCase):
        def test_hw(self):
            require_h7tool()
            ...

环境变量：
    MOTORSCOPE_HW=1        显式开启硬件测试（默认跳过）
    MOTORSCOPE_PROBE=h7tool 必须是 H7-TOOL（大小写不敏感，允许 h7 / h7-tool / h7tool）
    MOTORSCOPE_PORT=...     可选，scope_server 端口

其他探针（WCH-LinkE / J-Link / ST-Link / CMSIS-DAP 通用）一律跳过：
它们在这块电机板上没有经过安全验证。
"""
from __future__ import annotations

import os
import unittest

_ALLOWED = ("h7-tool", "h7tool", "h7_tool", "h7")


def h7tool_enabled() -> bool:
    if str(os.environ.get("MOTORSCOPE_HW") or "").strip() != "1":
        return False
    probe = str(os.environ.get("MOTORSCOPE_PROBE") or "").strip().lower()
    return any(token in probe for token in _ALLOWED)


def require_h7tool() -> None:
    if str(os.environ.get("MOTORSCOPE_HW") or "").strip() != "1":
        raise unittest.SkipTest("硬件测试默认跳过；设置 MOTORSCOPE_HW=1 且 MOTORSCOPE_PROBE=h7tool")
    probe = str(os.environ.get("MOTORSCOPE_PROBE") or "").strip().lower()
    if not any(token in probe for token in _ALLOWED):
        raise unittest.SkipTest(
            "只允许 H7-TOOL 做硬件测试（当前 MOTORSCOPE_PROBE=%r）" % probe)
