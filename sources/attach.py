#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自定义调试器：接入外部已经跑起来的 TCL 端点（CH906A 电流源样机、feed.py 等）。

约定见 ``custom/README.md``：对端提供 ``read_memory <addr> <bits> <count>`` 与
``mww/mwh/mwb`` 两个原语。如果机型的 ``profile.json`` 带了 ``launch``（或源自身
带 ``launch``），连不上时由本服务把它拉起来并等端口就绪；已经有人在监听就直接用，
不抢占。
"""
from __future__ import annotations

from typing import Any

from .base import ConnectionSpec, LaunchSpec, SourceKind, register


@register
class AttachKind(SourceKind):
    kind = "attach"
    title = "自定义调试器（TCL 桥）"
    note = ("外部工具经 TCL 端口提供 read_memory/mww；配置了 launch 时"
            "由本服务负责拉起并在断开时停掉。")
    connection = ConnectionSpec(fields=("host", "port"),
                                defaults={"host": "127.0.0.1"})
    # 具体品牌的硬件配置由机型 profile.json 的 launch 给出，这里只兜住结构
    hardware = LaunchSpec(note="在机型 profile.json 的 launch 里配置启动命令")

    def open(self) -> Any:
        inst = self.inst
        conn = inst.connection
        conn["host"] = str(conn.get("host") or "127.0.0.1")
        conn["port"] = int(conn.get("port") or 6666)
        return self.service._attach_session(inst, self.payload)
