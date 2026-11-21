#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号源模块：每个源形式（调试器品牌 / 接入方式）一个独立模块。

模块之间不互相 import，``scope_server`` 只通过本包的注册表拿到类：

    from sources import KINDS, kind_cls

约定（见 ``sources/base.py``）：

  * 每种源 = 一个 ``SourceKind`` 子类 + 一次 ``register()``；
  * 源的**连接参数字段**、**是否需要本服务电视调试器**、**如何连上**都写在类里，
    服务端与前端都按这份描述渲染，不在别处 switch(kind)；
  * 调试器必须靠硬件配置工具时（CH906A 等），由该模块自己声明
    ``LaunchSpec``/配置入口，其它源的代码不受影响。

现有实现：

  ``openocd``  HID 调试器（CMSIS-DAP / DAPLink）：服务自己起 openocd.exe
  ``attach``   自定义调试器：接入外部 TCL 端点（CH906A 电流源样机等）
  ``sim``      仿真：不需要任何硬件
"""
from __future__ import annotations

from typing import Dict, List

from . import attach, hid_debugger, sim  # noqa: F401  (导入即注册)
from .base import (
    FIELD_SPECS,
    KINDS,
    ConnectionSpec,
    LaunchSpec,
    SourceKind,
    register,
)


def kind_cls(kind: str) -> Type[SourceKind]:
    """按 kind 取实现类；未知 kind 回落到 OpenOCD（历史行为）。"""
    cls = KINDS.get(str(kind or "").lower())
    if cls is None:
        from . import hid_debugger  # 延迟导入，避免顶层循环
        cls = hid_debugger.HidDebuggerKind
    return cls


def kind_list() -> List[str]:
    return list(KINDS.keys())


def describe_all() -> List[Dict[str, object]]:
    """前端渲染“连接方式”下拉/字段用的描述表。"""
    return [cls.describe() for cls in KINDS.values()]


# 导入即注册（各模块内的 @register）
__all__ = [
    "FIELD_SPECS", "ConnectionSpec", "LaunchSpec", "SourceKind",
    "KINDS", "kind_cls", "kind_list", "describe_all",
]
