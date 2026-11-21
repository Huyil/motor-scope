#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号源模块的公共底座。

任何源形式都只是回答四个问题，服务端不再按 kind 写 if/elif：

  1. ``fields``     连接参数叫什么、什么类型、默认值（决定 UI 字段与
                    落盘校验，见 ``ConnectionSpec``）
  2. ``open()``     怎么连上（可能失败，抛异常）
  3. ``teardown()`` 断开时怎么收尾（停子进程 / 放锁）
  4. ``info()``     给 UI 看的说明（名称、是否有硬件配置面板）

调试器硬件自己的配置（电压档、启动脚本、品牌工具）不进这里，
由模块在 ``hardware`` 中声明一个 ``LaunchSpec`` 或自有面板，见 ``custom/README.md``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


# 单个连接字段的描述：`type` 决定前端控件与落盘强转。
# number 字段带 min/max 时做区间夹取，避免手填出 NaN 落进串口。
FIELD_SPECS: Dict[str, Dict[str, Any]] = {
    "host": {"type": "string", "default": "127.0.0.1", "label": "主机"},
    "port": {"type": "number", "default": 6666, "label": "TCL 端口", "min": 1,
             "max": 65535},
    "serial": {"type": "string", "default": "", "label": "调试器 USB 序列号"},
    "openocd": {"type": "string", "default": "", "label": "OpenOCD 根目录"},
    "iface": {"type": "string", "default": "", "label": "接口配置 interface"},
    "target": {"type": "string", "default": "", "label": "目标配置 target"},
    "tcl_port": {"type": "number", "default": 0, "label": "TCL 端口",
                 "min": 0, "max": 65535},
    "device": {"type": "string", "default": "", "label": "设备"},
}


def coerce_field(name: str, value: Any) -> Any:
    spec = FIELD_SPECS.get(name)
    if not spec:
        return value
    if spec["type"] == "number":
        try:
            num = float(value)
        except (TypeError, ValueError):
            return spec["default"]
        if num != num:  # NaN
            return spec["default"]
        num = int(num)
        if "min" in spec:
            num = max(int(spec["min"]), num)
        if "max" in spec:
            num = min(int(spec["max"]), num)
        return num
    return str(value if value is not None else "")


@dataclass
class ConnectionSpec:
    """一套连接参数的声明。

    ``fields`` 的键必须是 ``FIELD_SPECS`` 里的名字；``required`` 中的字段
    在落盘/连接前必须非空，否则直接拒绝而不是带着半套参数去连。
    """

    name: str = "connection"
    fields: Tuple[str, ...] = ()
    required: Tuple[str, ...] = ()
    defaults: Dict[str, Any] = field(default_factory=dict)

    def blank(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for name in self.fields:
            spec = FIELD_SPECS.get(name) or {}
            out[name] = self.defaults.get(name, spec.get("default", ""))
        return out

    def normalize(self, raw: Optional[Dict[str, Any]],
                  base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """只保留本 spec 认识的字段，其余键原样忽略。"""
        # 底子也重新拷一份，避免调用方拿到共享的默认值对象
        out = {k: v for k, v in dict(base or self.blank()).items()}
        for key, value in (raw or {}).items():
            if key in self.fields:
                out[key] = coerce_field(key, value)
        missing = [k for k in self.required if str(out.get(k) or "").strip() == ""]
        if missing:
            raise RuntimeError("缺少连接参数: %s" % ", ".join(missing))
        return out

    def describe(self) -> Dict[str, Any]:
        return {
            "fields": [
                dict(FIELD_SPECS[k], name=k) for k in self.fields if k in FIELD_SPECS
            ],
            "required": list(self.required),
        }


@dataclass
class LaunchSpec:
    """调试器硬件配置工具的自启动描述。

    ``cmd`` 里的占位符由服务端替换：``{python}`` 当前解释器、``{port}`` 本源的
    TCL 端口、``{connection.<字段>}`` 连接参数、``{profile}`` 机型 ID、
    ``{profile_dir}`` 机型目录绝对路径。``own`` 为 ``boot`` 时服务启动即拉起、
    断开源不停（释放采样要用的端口）。``web_port`` 是配置面板端口，给了就在
    源卡片上出现“打开配置面板”。
    """

    cmd: List[str] = field(default_factory=list)
    cwd: str = ""
    timeout: float = 20.0
    own: str = "connect"
    web_port: int = 0
    args: List[str] = field(default_factory=list)
    note: str = ""

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["LaunchSpec"]:
        if not isinstance(data, dict):
            return None
        cmd = data.get("cmd")
        if isinstance(cmd, str):
            cmd = [cmd]
        if not isinstance(cmd, list) or not cmd:
            return None
        try:
            timeout = float(data.get("timeout") or 20.0)
        except (TypeError, ValueError):
            timeout = 20.0
        try:
            web_port = int(data.get("web_port") or 0)
        except (TypeError, ValueError):
            web_port = 0
        return cls(
            cmd=[str(x) for x in cmd],
            cwd=str(data.get("cwd") or ""),
            timeout=max(1.0, min(120.0, timeout)),
            own="boot" if str(data.get("own") or "") == "boot" else "connect",
            web_port=web_port,
            args=[str(x) for x in (data.get("args") or [])]
            if isinstance(data.get("args"), list) else [],
            note=str(data.get("note") or ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"cmd": list(self.cmd)}
        if self.cwd:
            data["cwd"] = self.cwd
        if self.timeout:
            data["timeout"] = self.timeout
        if self.own != "connect":
            data["own"] = self.own
        if self.web_port:
            data["web_port"] = self.web_port
        if self.args:
            data["args"] = list(self.args)
        if self.note:
            data["note"] = self.note
        return data


class SourceKind:
    """一种源形式的实现基类。

    子类只覆盖类属性与 ``open``/``teardown``；实例每次连接时新建，
    因此可以放心把本次连接的状态放在 ``self`` 上。
    """

    kind: str = ""
    title: str = ""
    note: str = ""
    needs_probe: bool = False      # 源会占用一颗真实调试器（做互斥检查）
    needs_profile: bool = False    # 必须挂机型才有意义
    connection: ConnectionSpec = ConnectionSpec()
    hardware: Optional[LaunchSpec] = None   # 硬件配置工具（有则 UI 受控）

    def __init__(self, inst: Any, payload: Dict[str, Any]) -> None:
        self.inst = inst
        self.payload = payload
        self.service = inst.service  # type: ignore[attr-defined]

    # -- 连接参数 -------------------------------------------------------
    def connection_base(self) -> Dict[str, Any]:
        return self.connection.blank()

    def normalize_connection(self, raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return self.connection.normalize(raw, self.inst.connection)

    # -- 生命周期 -------------------------------------------------------
    def open(self) -> Any:  # pragma: no cover - 子类实现
        raise NotImplementedError

    def teardown(self) -> None:
        return None

    # -- 描述 -----------------------------------------------------------
    @classmethod
    def describe(cls) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "kind": cls.kind,
            "title": cls.title,
            "note": cls.note,
            "needs_probe": cls.needs_probe,
            "needs_profile": cls.needs_profile,
            "connection": cls.connection.describe(),
            "hardware": bool(cls.hardware),
        }
        if cls.hardware:
            data["launch"] = cls.hardware.to_dict()
        return data


KINDS: Dict[str, Any] = {}


def register(cls: Any) -> Any:
    if not cls.kind:
        raise ValueError("SourceKind 子类必须有 kind")
    if cls.kind in KINDS:
        raise ValueError("重复注册的源类型: %s" % cls.kind)
    KINDS[cls.kind] = cls
    return cls
