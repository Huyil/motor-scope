#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仿真源：不碰任何硬件，按 ``sim_test_wave`` 生成波形。

没有机型时也允许存在（连接后会借主源的符号表）。
"""
from __future__ import annotations

from typing import Any

from .base import SourceKind, register


@register
class SimKind(SourceKind):
    kind = "sim"
    title = "仿真"
    note = "不连接任何硬件，按测试波形生成采样，用来验证通道与排版。"

    def open(self) -> Any:
        from scope_server import SimSource  # 延迟导入，避免循环依赖

        inst = self.inst
        inst.chip = None
        return SimSource()
