"""Pipeline v5 配置模型.

约定：

* 一个节点一个 id（``dev_`` / ``sig_`` / ``flt_`` / ``wav_`` / ``wr_``）；
* 引用只按 id，不做名称回退；
* ``to_dict()`` 是 API/落盘的唯一形状，``from_dict()`` 容忍缺字段；
* fold 是纯函数：``state = fold_event(state, event)``，不做 IO。
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

NODE_KINDS = ("device", "signal", "filter", "wave", "write")

_PREFIX = {
    "device": "dev",
    "signal": "sig",
    "filter": "flt",
    "wave": "wav",
    "write": "wr",
}
_FIELD = {
    "device": "devices",
    "signal": "signals",
    "filter": "filters",
    "wave": "waves",
    "write": "writes",
}
_CLASS: Dict[str, type] = {}


def slug(text: str, fallback: str = "x") -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(text or "").strip().lower()).strip("_")
    return (s or fallback)[:48]


def node_id(kind: str, seed: str) -> str:
    """生成稳定 id；同一 seed 永远得到同一 id。"""
    prefix = _PREFIX.get(kind, "node")
    s = slug(seed, "x")
    if s.startswith(prefix + "_"):
        return s[:56]
    return (prefix + "_" + s)[:56]


def _dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _list(value: Any) -> List[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


@dataclass
class ProfileRef:
    id: str
    name: str = ""
    hash: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "name": self.name, "hash": self.hash}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProfileRef":
        data = _dict(data)
        return cls(str(data.get("id") or ""), str(data.get("name") or ""),
                   str(data.get("hash") or ""))


@dataclass
class Device:
    id: str
    label: str = ""
    driver: str = "openocd"
    connection: Dict[str, Any] = field(default_factory=dict)
    profile: str = ""
    enabled: bool = True
    color: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "driver": self.driver,
            "connection": copy.deepcopy(self.connection), "profile": self.profile,
            "enabled": bool(self.enabled), "color": self.color,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Device":
        data = _dict(data)
        return cls(
            id=str(data.get("id") or ""),
            label=str(data.get("label") or ""),
            driver=str(data.get("driver") or "openocd"),
            connection=_dict(data.get("connection")),
            profile=str(data.get("profile") or ""),
            enabled=bool(data.get("enabled", True)),
            color=str(data.get("color") or ""),
        )


@dataclass
class Signal:
    id: str
    device: str = ""
    label: str = ""
    symbol: str = ""
    addr: Optional[int] = None
    decode: Dict[str, Any] = field(
        default_factory=lambda: {"size": 4, "signed": False, "float": False})
    rate: float = 100.0
    enabled: bool = True
    resolved: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "device": self.device, "label": self.label,
            "symbol": self.symbol, "addr": self.addr,
            "decode": copy.deepcopy(self.decode), "rate": float(self.rate),
            "enabled": bool(self.enabled), "resolved": bool(self.resolved),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Signal":
        data = _dict(data)
        raw_addr = data.get("addr")
        try:
            addr = int(raw_addr) if raw_addr is not None and raw_addr != "" else None
        except (TypeError, ValueError):
            addr = None
        return cls(
            id=str(data.get("id") or ""),
            device=str(data.get("device") or ""),
            label=str(data.get("label") or ""),
            symbol=str(data.get("symbol") or ""),
            addr=addr,
            decode=_dict(data.get("decode")) or {"size": 4, "signed": False, "float": False},
            rate=max(0.1, float(data.get("rate") or 100.0)),
            enabled=bool(data.get("enabled", True)),
            resolved=bool(data.get("resolved", addr is not None)),
        )


@dataclass
class Filter:
    id: str
    inputs: List[str] = field(default_factory=list)
    ops: List[Dict[str, Any]] = field(default_factory=list)
    unit: str = ""
    enabled: bool = True
    version: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "inputs": list(self.inputs),
            "ops": copy.deepcopy(self.ops), "unit": self.unit,
            "enabled": bool(self.enabled), "version": int(self.version),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Filter":
        data = _dict(data)
        return cls(
            id=str(data.get("id") or ""),
            inputs=[str(x) for x in _list(data.get("inputs")) if x],
            ops=[dict(x) for x in _list(data.get("ops")) if isinstance(x, dict)],
            unit=str(data.get("unit") or ""),
            enabled=bool(data.get("enabled", True)),
            version=max(1, int(data.get("version") or 1)),
        )


@dataclass
class Wave:
    id: str
    inputs: List[str] = field(default_factory=list)
    render: str = "wave"
    pane: str = "p1"
    axis: str = "left"
    enabled: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "inputs": list(self.inputs), "render": self.render,
            "pane": self.pane, "axis": self.axis, "enabled": bool(self.enabled),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Wave":
        data = _dict(data)
        render = str(data.get("render") or "wave")
        if render not in ("wave", "table"):
            render = "wave"
        axis = str(data.get("axis") or "left")
        if axis not in ("left", "right"):
            axis = "left"
        return cls(
            id=str(data.get("id") or ""),
            inputs=[str(x) for x in _list(data.get("inputs")) if x],
            render=render, pane=str(data.get("pane") or "p1"),
            axis=axis, enabled=bool(data.get("enabled", True)),
        )


@dataclass
class Write:
    id: str
    device: str = ""
    label: str = ""
    addr: Optional[int] = None
    encode: Dict[str, Any] = field(default_factory=lambda: {"type": "u16"})
    limits: Dict[str, Any] = field(default_factory=dict)
    interlock: Dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "device": self.device, "label": self.label,
            "addr": self.addr, "encode": copy.deepcopy(self.encode),
            "limits": copy.deepcopy(self.limits), "interlock": copy.deepcopy(self.interlock),
            "enabled": bool(self.enabled),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Write":
        data = _dict(data)
        raw_addr = data.get("addr")
        try:
            addr = int(raw_addr) if raw_addr is not None and raw_addr != "" else None
        except (TypeError, ValueError):
            addr = None
        return cls(
            id=str(data.get("id") or ""),
            device=str(data.get("device") or ""),
            label=str(data.get("label") or ""),
            addr=addr,
            encode=_dict(data.get("encode")) or {"type": "u16"},
            limits=_dict(data.get("limits")),
            interlock=_dict(data.get("interlock")),
            enabled=bool(data.get("enabled", True)),
        )


_CLASS.update({k: v for k, v in (
    ("device", Device), ("signal", Signal), ("filter", Filter),
    ("wave", Wave), ("write", Write))})


@dataclass
class PipelineState:
    seq: int = 0
    profiles: Dict[str, ProfileRef] = field(default_factory=dict)
    devices: Dict[str, Device] = field(default_factory=dict)
    signals: Dict[str, Signal] = field(default_factory=dict)
    filters: Dict[str, Filter] = field(default_factory=dict)
    waves: Dict[str, Wave] = field(default_factory=dict)
    writes: Dict[str, Write] = field(default_factory=dict)
    settings: Dict[str, Any] = field(
        default_factory=lambda: {"display_rate": 60, "active_view": ""})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": int(self.seq),
            "profiles": {k: v.to_dict() for k, v in self.profiles.items()},
            "devices": {k: v.to_dict() for k, v in self.devices.items()},
            "signals": {k: v.to_dict() for k, v in self.signals.items()},
            "filters": {k: v.to_dict() for k, v in self.filters.items()},
            "waves": {k: v.to_dict() for k, v in self.waves.items()},
            "writes": {k: v.to_dict() for k, v in self.writes.items()},
            "settings": copy.deepcopy(self.settings),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PipelineState":
        data = _dict(data)
        state = cls(seq=int(data.get("seq") or 0))
        state.profiles = {
            str(k): ProfileRef.from_dict(v) for k, v in _dict(data.get("profiles")).items()}
        state.devices = {
            str(k): Device.from_dict(v) for k, v in _dict(data.get("devices")).items()}
        state.signals = {
            str(k): Signal.from_dict(v) for k, v in _dict(data.get("signals")).items()}
        state.filters = {
            str(k): Filter.from_dict(v) for k, v in _dict(data.get("filters")).items()}
        state.waves = {
            str(k): Wave.from_dict(v) for k, v in _dict(data.get("waves")).items()}
        state.writes = {
            str(k): Write.from_dict(v) for k, v in _dict(data.get("writes")).items()}
        state.settings = _dict(data.get("settings")) or {
            "display_rate": 60, "active_view": ""}
        return state

    def node(self, node_id_: str) -> Optional[Any]:
        for table in (self.devices, self.signals, self.filters, self.waves, self.writes):
            if node_id_ in table:
                return table[node_id_]
        return None

    def kind_of(self, node_id_: str) -> str:
        for kind, field_name in _FIELD.items():
            if node_id_ in getattr(self, field_name):
                return kind
        return ""

    def table(self, kind: str) -> Dict[str, Any]:
        field_name = _FIELD.get(kind)
        return getattr(self, field_name) if field_name else {}


def fold_event(state: PipelineState, event: Dict[str, Any]) -> PipelineState:
    """把一个事件应用到状态上；纯函数，原地修改并返回同一个 state。"""
    op = str(event.get("op") or "").strip()
    if not op:
        raise ValueError("事件缺少 op")
    body = _dict(event.get("body"))
    if op == "setting.update":
        _deep_merge(state.settings, body)
        return state

    kind, _, action = op.partition(".")
    if kind not in _FIELD:
        raise ValueError("未知事件类型: %s" % op)
    field_name = _FIELD[kind]
    table = getattr(state, field_name)
    node = str(event.get("id") or body.get("id") or "").strip()

    if not node:
        raise ValueError("事件 %s 缺少 id" % op)

    if kind == "device" and action == "profile":
        if node not in state.devices:
            raise KeyError("未知设备: %s" % node)
        state.devices[node].profile = str(body.get("profile") or "")
        return state

    if action == "add":
        if node in table:
            raise KeyError("节点已存在: %s" % node)
        body = _dict(body)
        body["id"] = node
        table[node] = _CLASS[kind].from_dict(body)
        return state

    if action in ("update", "bind"):
        if node not in table:
            raise KeyError("未知节点: %s" % node)
        merged = table[node].to_dict()
        _deep_merge(merged, body)
        merged["id"] = node
        table[node] = _CLASS[kind].from_dict(merged)
        return state

    if action == "remove":
        if node not in table:
            raise KeyError("未知节点: %s" % node)
        table.pop(node, None)
        return state

    raise ValueError("未知事件动作: %s" % op)


def fold_events(state: PipelineState, events: List[Dict[str, Any]]) -> PipelineState:
    for event in events:
        fold_event(state, event)
        try:
            state.seq = max(state.seq, int(event.get("seq") or 0))
        except (TypeError, ValueError):
            pass
    return state


def summary(state: PipelineState) -> Dict[str, Any]:
    """给链页/API 用的结构化摘要；只读，不猜。"""
    devices = list(state.devices.values())
    signals = list(state.signals.values())
    filters = list(state.filters.values())
    waves = list(state.waves.values())
    writes = list(state.writes.values())
    bound = sum(1 for s in signals if s.enabled and s.resolved and s.addr is not None)
    unresolved = sum(1 for s in signals if s.enabled and (not s.resolved or s.addr is None))
    disabled = sum(1 for s in signals if not s.enabled)
    # 分层模型：devices 里每个节点是一条「机型 ↔ 调试器」绑定，不是一台物理设备。
    # 同一机型绑定多颗调试器时会重复出现，所以单独报 machines 数，UI 不再把
    # 绑定数叫“N 台”。
    machines = {d.profile for d in devices if d.profile}
    sampling = sum(1 for d in devices
                   if d.enabled and any(s.device == d.id and s.enabled for s in signals))
    return {
        "device": {
            "total": len(devices), "enabled": sum(1 for d in devices if d.enabled),
            "drivers": sorted({d.driver for d in devices}),
            "machines": len(machines),
            "machine_ids": sorted(machines),
            # 真正有采样列的绑定：没有通道的空绑定不算“在采”
            "sampling": sampling,
            "empty": sum(1 for d in devices
                         if not any(s.device == d.id for s in signals)),
        },
        "signal": {
            "total": len(signals), "bound": bound, "unresolved": unresolved,
            "disabled": disabled,
        },
        "filter": {"total": len(filters), "enabled": sum(1 for f in filters if f.enabled)},
        "wave": {"total": len(waves), "enabled": sum(1 for w in waves if w.enabled)},
        "write": {"total": len(writes), "enabled": sum(1 for w in writes if w.enabled)},
        "settings": copy.deepcopy(state.settings),
    }
