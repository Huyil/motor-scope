#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HID 调试器（CMSIS-DAP / DAPLink / H7-TOOL / WCH-LinkE 等 SWD 探针）。

本服务自己拉起 ``openocd.exe``（tcl_port 选空闲端口）再连它的 TCL 端点；
互斥、启动参数拼接、失败回滚都在 ``scope_server.SourceManager._openocd_session``。
"""
from __future__ import annotations

from typing import Any

from .base import ConnectionSpec, SourceKind, register


@register
class HidDebuggerKind(SourceKind):
    kind = "openocd"
    title = "HID 调试器"
    note = ("CMSIS-DAP / DAPLink 等 SWD 探针：由本服务起 openocd.exe，"
            "连接后读芯片 ID 自动识别型号。")
    needs_probe = True
    needs_profile = True
    connection = ConnectionSpec(fields=("serial", "openocd", "iface", "target",
                                        "tcl_port"))

    def open(self) -> Any:
        inst = self.inst
        # 架构覆盖（payload.arch）只在连接时生效，且决定用哪套 openocd 发行版
        arch = str(self.payload.get("arch") or (inst.profile or {}).get("arch")
                   or inst.arch or "").lower()
        inst.arch = "riscv" if arch in ("riscv", "ch32", "ch32v203", "rv32") else "cw32"
        return self.service._openocd_session(inst, self.payload)

