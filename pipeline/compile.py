"""Pipeline v5 编译器：把配置状态编译成类型化 Runtime.

纯计算模块：只依赖 ``pipeline.model`` 与标准库，不 import ``scope_server``、
不访问硬件、不做任何 IO。

编译结果允许是"部分可用"的：配置有 error 时 ``Runtime.valid`` 为 False，
但 ports / edges / readers / filters 里合法的部分仍然会构建出来，方便 UI
标红和渐进修复。环、悬空引用、非法 decode 都会被安全跳过而不是抛异常。
"""
from __future__ import annotations

import copy
import heapq
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Sequence, Tuple

from . import model

#: 允许的设备驱动。
_DRIVERS = frozenset({"openocd", "attach", "sim", "stream"})

#: Signal 允许的字节宽度。
_SIGNAL_SIZES = frozenset({1, 2, 4})

#: Write 允许的地址窗口（左闭右开）。
_RAM_RANGE = (0x20000000, 0x20002000)
_SFR_RANGE = (0x40000000, 0x50000000)

#: encode.type -> 对齐字节数。
_ENCODE_WIDTH = {
    "u8": 1, "s8": 1,
    "u16": 2, "s16": 2,
    "u32": 4, "s32": 4,
}

#: filter op 白名单；不在这里的 op 只告警，不阻断编译。
_KNOWN_OPS = frozenset({
    "scale", "offset", "gain", "add", "sub", "mul", "div",
    "abs", "neg", "ema", "clamp", "min", "max", "map", "avg",
})

#: 读区间合并允许的最大空隙（字节）。
_MAX_REGION_GAP = 32

_PORT_MEM = "mem"
_PORT_VALUE = "value"
_PORT_COMMAND = "command"


@dataclass
class Runtime:
    """一次编译得到的只读运行时快照."""

    seq: int = 0
    readers: List[Dict[str, Any]] = field(default_factory=list)
    filters: List[Dict[str, Any]] = field(default_factory=list)
    waves: List[Dict[str, Any]] = field(default_factory=list)
    writes: List[Dict[str, Any]] = field(default_factory=list)
    ports: List[Dict[str, Any]] = field(default_factory=list)
    edges: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    valid: bool = True

    def to_dict(self) -> Dict[str, Any]:
        """纯 dict 形状；深拷贝，调用方改返回值不会污染 Runtime."""
        return {
            "seq": int(self.seq),
            "readers": copy.deepcopy(self.readers),
            "filters": copy.deepcopy(self.filters),
            "waves": copy.deepcopy(self.waves),
            "writes": copy.deepcopy(self.writes),
            "ports": copy.deepcopy(self.ports),
            "edges": copy.deepcopy(self.edges),
            "errors": copy.deepcopy(self.errors),
            "warnings": copy.deepcopy(self.warnings),
            "valid": bool(self.valid),
        }


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _issue(code: str, path: str, message: str) -> Dict[str, Any]:
    return {"code": code, "path": path, "message": message}


def _sorted_items(table: Dict[str, Any]) -> List[Tuple[str, Any]]:
    return sorted(table.items(), key=lambda item: str(item[0]))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number_finite(value: Any) -> bool:
    if not _is_number(value):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _decode_of(node: Any) -> Dict[str, Any]:
    decode = getattr(node, "decode", None)
    return decode if isinstance(decode, dict) else {}


def _canon(value: Any) -> str:
    """把 decode 变成可比较的稳定字符串."""
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(value)


def _in_write_range(addr: int) -> bool:
    return (_RAM_RANGE[0] <= addr < _RAM_RANGE[1]
            or _SFR_RANGE[0] <= addr < _SFR_RANGE[1])


def _filter_deps(filters: Dict[str, Any]) -> Dict[str, set]:
    """filter id -> 它直接依赖的 filter id 集合（signal 不算依赖）."""
    deps: Dict[str, set] = {}
    for flt_id, flt in filters.items():
        refs = set()
        for raw in getattr(flt, "inputs", None) or []:
            ref = str(raw or "")
            if ref in filters:
                refs.add(ref)
        deps[flt_id] = refs
    return deps


def _in_cycle(flt_id: str, deps: Dict[str, set]) -> bool:
    """从 flt_id 出发沿 filter 依赖走，是否能回到自己."""
    seen = set()
    stack = list(deps.get(flt_id, ()))
    while stack:
        node = stack.pop()
        if node == flt_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(deps.get(node, ()))
    return False


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def validate(state: model.PipelineState) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """校验配置，返回 ``(errors, warnings)``.

    每条形如 ``{"code", "path", "message"}``。error 会让 Runtime 无效，
    warning 只提示。引用/类型检查覆盖所有配置节点（不看 enabled），
    是否生效由编译阶段决定。
    """
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    devices = state.devices or {}
    signals = state.signals or {}
    filters = state.filters or {}
    waves = state.waves or {}
    writes = state.writes or {}
    profiles = state.profiles or {}

    # ---- device: driver + 探针占用 -------------------------------------
    claims: Dict[str, str] = {}
    for dev_id, dev in _sorted_items(devices):
        driver = str(getattr(dev, "driver", "") or "")
        if driver not in _DRIVERS:
            errors.append(_issue(
                "bad_driver", "devices.%s.driver" % dev_id,
                "驱动 %r 无效，必须是 openocd/attach/sim/stream 之一" % driver))

        connection = getattr(dev, "connection", None)
        if not isinstance(connection, dict):
            connection = {}
        serial = str(connection.get("serial") or "").strip()
        # 只有 openocd 会独占探针；attach 连的是别人已开好的进程，sim 没有探针。
        # 当前快照不知道“此刻谁连着”，所以重复占用先记为 warning；
        # P2 由连接态接管后再升级为 error（见 docs/pipeline-architecture.md）。
        if bool(getattr(dev, "enabled", True)) and serial and driver == "openocd":
            owner = claims.get(serial)
            if owner is not None:
                warnings.append(_issue(
                    "probe_shared", "devices.%s.connection.serial" % dev_id,
                    "S/N %s 也被 %s 使用；同一颗探针只能连接一台" % (serial, owner)))
            else:
                claims[serial] = dev_id

    # ---- signal ---------------------------------------------------------
    seen_addrs: Dict[Tuple[str, int, str], str] = {}
    for sig_id, sig in _sorted_items(signals):
        dev_id = str(getattr(sig, "device", "") or "")
        if dev_id not in devices:
            errors.append(_issue(
                "missing_device", "signals.%s.device" % sig_id,
                "Signal 引用的设备 %r 不存在" % dev_id))

        rate = getattr(sig, "rate", None)
        if not _is_number(rate) or not (1.0 <= float(rate) <= 300.0):
            errors.append(_issue(
                "bad_rate", "signals.%s.rate" % sig_id,
                "采样率必须在 1..300 Hz"))

        decode = _decode_of(sig)
        raw_size = decode.get("size")
        size = int(raw_size) if _is_int(raw_size) and raw_size in _SIGNAL_SIZES else None
        if size is None:
            errors.append(_issue(
                "bad_size", "signals.%s.decode.size" % sig_id,
                "decode.size 必须是 1/2/4"))

        raw_bit = decode.get("bit")
        if raw_bit not in (None, [], ()):
            bit_ok = isinstance(raw_bit, (list, tuple)) and len(raw_bit) == 2 \
                and all(_is_int(x) for x in raw_bit)
            if bit_ok:
                shift, width = int(raw_bit[0]), int(raw_bit[1])
                bit_ok = shift >= 0 and width >= 1 \
                    and (size is None or shift + width <= size * 8)
            if not bit_ok:
                errors.append(_issue(
                    "bad_bit", "signals.%s.decode.bit" % sig_id,
                    "bit 必须是 [shift, width]，且 0<=shift、width>=1、shift+width<=size*8"))

        if bool(decode.get("float")) and size != 4:
            errors.append(_issue(
                "float_size", "signals.%s.decode.size" % sig_id,
                "float 信号只能使用 size=4"))

        addr = getattr(sig, "addr", None)
        resolved = bool(getattr(sig, "resolved", True))
        if not _is_int(addr) or not resolved:
            warnings.append(_issue(
                "unresolved", "signals.%s" % sig_id,
                "Signal 未解析（addr 为空或 resolved=False），不参与采样"))
        else:
            key = (dev_id, int(addr), _canon(decode))
            owner = seen_addrs.get(key)
            if owner is not None:
                warnings.append(_issue(
                    "duplicate_signal", "signals.%s.addr" % sig_id,
                    "与 %s 的地址与 decode 完全相同" % owner))
            else:
                seen_addrs[key] = sig_id

    # ---- filter: 输入引用 + op + 环 ------------------------------------
    for flt_id, flt in _sorted_items(filters):
        for idx, raw in enumerate(getattr(flt, "inputs", None) or []):
            ref = str(raw or "")
            if ref in signals or ref in filters:
                continue
            if ref in devices or ref in waves or ref in writes:
                code = "filter_input_kind"
                message = "Filter 输入 %r 不是 signal/filter" % ref
            else:
                code = "filter_input_missing"
                message = "Filter 输入 %r 不存在" % ref
            errors.append(_issue(code, "filters.%s.inputs[%d]" % (flt_id, idx), message))

        for idx, op in enumerate(getattr(flt, "ops", None) or []):
            name = str(op.get("op") or "") if isinstance(op, dict) else ""
            if name not in _KNOWN_OPS:
                warnings.append(_issue(
                    "unknown_op", "filters.%s.ops[%d]" % (flt_id, idx),
                    "未知 filter op %r，已忽略" % name))

    deps = _filter_deps(filters)
    for flt_id, _flt in _sorted_items(filters):
        if _in_cycle(flt_id, deps):
            errors.append(_issue(
                "filter_cycle", "filters.%s.inputs" % flt_id,
                "Filter 依赖存在环"))

    # ---- wave -----------------------------------------------------------
    for wav_id, wave in _sorted_items(waves):
        for idx, raw in enumerate(getattr(wave, "inputs", None) or []):
            ref = str(raw or "")
            if ref in signals or ref in filters:
                continue
            if ref in devices or ref in waves or ref in writes:
                code = "wave_input_kind"
                message = "Wave 输入 %r 不是 signal/filter" % ref
            else:
                code = "wave_input_missing"
                message = "Wave 输入 %r 不存在" % ref
            errors.append(_issue(code, "waves.%s.inputs[%d]" % (wav_id, idx), message))

    # ---- write: 设备 / 地址 / 对齐 / 限幅 ------------------------------
    for wr_id, wr in _sorted_items(writes):
        dev_id = str(getattr(wr, "device", "") or "")
        if dev_id not in devices:
            errors.append(_issue(
                "write_device_missing", "writes.%s.device" % wr_id,
                "Write 引用的设备 %r 不存在" % dev_id))

        addr = getattr(wr, "addr", None)
        if not _is_int(addr) or not _in_write_range(int(addr)):
            errors.append(_issue(
                "write_addr_range", "writes.%s.addr" % wr_id,
                "Write 地址必须在 RAM 0x20000000..0x20002000"
                " 或 SFR 0x40000000..0x50000000 内"))

        encode = getattr(wr, "encode", None)
        if not isinstance(encode, dict):
            encode = {}
        encode_type = str(encode.get("type") or "")
        width = _ENCODE_WIDTH.get(encode_type)
        if width is None:
            errors.append(_issue(
                "bad_encode", "writes.%s.encode.type" % wr_id,
                "未知 encode.type %r（允许 u8/s8/u16/s16/u32/s32）" % encode_type))
        elif _is_int(addr) and int(addr) % width:
            errors.append(_issue(
                "write_align", "writes.%s.addr" % wr_id,
                "%s 写入地址必须按 %d 字节对齐" % (encode_type, width)))

        limits = getattr(wr, "limits", None)
        if not isinstance(limits, dict):
            errors.append(_issue(
                "bad_limits", "writes.%s.limits" % wr_id,
                "limits 必须是对象"))
        else:
            for key in ("min", "max"):
                if key not in limits or limits.get(key) is None:
                    continue
                if not _number_finite(limits.get(key)):
                    errors.append(_issue(
                        "bad_limits", "writes.%s.limits.%s" % (wr_id, key),
                        "limits.%s 必须是有限数字" % key))

    # ---- profile 引用 ---------------------------------------------------
    if profiles:
        for dev_id, dev in _sorted_items(devices):
            profile_id = str(getattr(dev, "profile", "") or "")
            if profile_id and profile_id not in profiles:
                warnings.append(_issue(
                    "profile_missing", "devices.%s.profile" % dev_id,
                    "Profile %r 不存在，符号可能无法解析" % profile_id))

    return errors, warnings


# ---------------------------------------------------------------------------
# readers：按 (device, rate) 分组、排序、合并读区间
# ---------------------------------------------------------------------------

def _merge_regions(spans: Sequence[Tuple[int, int]]) -> List[Dict[str, int]]:
    """把 (addr, size) 合并成 4 字节对齐的读区间，空隙 <=32 字节即合并."""
    regions: List[List[int]] = []
    for addr, size in sorted(spans):
        start = int(addr) & ~0x3
        end = (int(addr) + int(size) + 3) & ~0x3
        if regions and start - regions[-1][1] <= _MAX_REGION_GAP:
            if end > regions[-1][1]:
                regions[-1][1] = end
        else:
            regions.append([start, end])
    return [{"addr": start, "words": max(1, (end - start) // 4)}
            for start, end in regions]


def _build_readers(state: model.PipelineState) -> List[Dict[str, Any]]:
    devices = state.devices or {}
    groups: Dict[Tuple[str, float], List[Tuple[int, int, str]]] = {}

    for sig_id, sig in _sorted_items(state.signals or {}):
        if not bool(getattr(sig, "enabled", True)):
            continue
        if not bool(getattr(sig, "resolved", False)):
            continue
        addr = getattr(sig, "addr", None)
        if not _is_int(addr):
            continue
        dev_id = str(getattr(sig, "device", "") or "")
        if dev_id not in devices:
            continue
        if not bool(getattr(devices[dev_id], "enabled", True)):
            continue
        rate = getattr(sig, "rate", None)
        if not _is_number(rate) or not (1.0 <= float(rate) <= 300.0):
            continue
        decode = _decode_of(sig)
        size = decode.get("size")
        if not _is_int(size) or size not in _SIGNAL_SIZES:
            continue
        if bool(decode.get("float")) and size != 4:
            continue
        groups.setdefault((dev_id, float(rate)), []).append(
            (int(addr), int(size), sig_id))

    readers: List[Dict[str, Any]] = []
    for (dev_id, rate), items in sorted(
            groups.items(), key=lambda item: (item[0][0], item[0][1])):
        items.sort(key=lambda item: (item[0], item[2]))
        readers.append({
            "device": dev_id,
            "rate": float(rate),
            "signals": [sig_id for _addr, _size, sig_id in items],
            "regions": _merge_regions([(addr, size) for addr, size, _sid in items]),
        })
    return readers


# ---------------------------------------------------------------------------
# ports / edges
# ---------------------------------------------------------------------------

def _port(owner: str, port_type: str, role: str) -> Dict[str, str]:
    return {
        "id": "%s:%s:%s" % (owner, port_type, role),
        "type": port_type,
        "owner": owner,
    }


def _build_ports(state: model.PipelineState) -> Tuple[List[Dict[str, Any]],
                                                      List[Dict[str, Any]]]:
    """构建类型化端口与边；引用不存在的节点时只跳过那条边."""
    ports: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    seen_ports = set()
    seen_edges = set()

    def add_port(owner: str, port_type: str, role: str) -> Dict[str, Any]:
        port = _port(owner, port_type, role)
        if port["id"] not in seen_ports:
            seen_ports.add(port["id"])
            ports.append(port)
        return port

    def add_edge(source: Dict[str, Any], target: Dict[str, Any],
                 port_type: str) -> None:
        key = (source["id"], target["id"], port_type)
        if key in seen_edges:
            return
        seen_edges.add(key)
        edges.append({"from": source["id"], "to": target["id"], "type": port_type})

    devices = state.devices or {}
    signals = state.signals or {}
    filters = state.filters or {}
    waves = state.waves or {}
    writes = state.writes or {}

    device_ports: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for dev_id, _dev in _sorted_items(devices):
        device_ports[dev_id] = (
            add_port(dev_id, _PORT_MEM, "out"),
            add_port(dev_id, _PORT_COMMAND, "in"),
        )

    signal_ports: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for sig_id, sig in _sorted_items(signals):
        mem_in = add_port(sig_id, _PORT_MEM, "in")
        value_out = add_port(sig_id, _PORT_VALUE, "out")
        signal_ports[sig_id] = (mem_in, value_out)
        dev_id = str(getattr(sig, "device", "") or "")
        if dev_id in device_ports:
            add_edge(device_ports[dev_id][0], mem_in, _PORT_MEM)

    filter_ports: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for flt_id, _flt in _sorted_items(filters):
        filter_ports[flt_id] = (
            add_port(flt_id, _PORT_VALUE, "in"),
            add_port(flt_id, _PORT_VALUE, "out"),
        )

    def value_output(node_id: str):
        if node_id in signal_ports:
            return signal_ports[node_id][1]
        if node_id in filter_ports:
            return filter_ports[node_id][1]
        return None

    for flt_id, flt in _sorted_items(filters):
        target = filter_ports[flt_id][0]
        for raw in getattr(flt, "inputs", None) or []:
            source = value_output(str(raw or ""))
            if source is not None:
                add_edge(source, target, _PORT_VALUE)

    for wav_id, wave in _sorted_items(waves):
        target = add_port(wav_id, _PORT_VALUE, "in")
        for raw in getattr(wave, "inputs", None) or []:
            source = value_output(str(raw or ""))
            if source is not None:
                add_edge(source, target, _PORT_VALUE)

    for wr_id, wr in _sorted_items(writes):
        mem_in = add_port(wr_id, _PORT_MEM, "in")
        command_out = add_port(wr_id, _PORT_COMMAND, "out")
        dev_id = str(getattr(wr, "device", "") or "")
        if dev_id in device_ports:
            add_edge(device_ports[dev_id][0], mem_in, _PORT_MEM)
            add_edge(command_out, device_ports[dev_id][1], _PORT_COMMAND)

        interlock = getattr(wr, "interlock", None)
        if not isinstance(interlock, dict):
            interlock = {}
        interlock_id = str(interlock.get("signal") or "")
        if interlock_id:
            value_in = add_port(wr_id, _PORT_VALUE, "in")
            source = value_output(interlock_id)
            if source is not None:
                add_edge(source, value_in, _PORT_VALUE)

    return ports, edges


# ---------------------------------------------------------------------------
# filters：拓扑排序
# ---------------------------------------------------------------------------

def _ordered_filters(state: model.PipelineState) -> List[Dict[str, Any]]:
    """按依赖拓扑排序（输入先于输出）；环/依赖环的 filter 安全跳过."""
    filters = state.filters or {}
    deps = _filter_deps(filters)

    indegree = {flt_id: len(refs) for flt_id, refs in deps.items()}
    dependents: Dict[str, List[str]] = {flt_id: [] for flt_id in filters}
    for flt_id, refs in deps.items():
        for ref in refs:
            dependents.setdefault(ref, []).append(flt_id)

    ready = [flt_id for flt_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    ordered: List[str] = []
    while ready:
        flt_id = heapq.heappop(ready)
        ordered.append(flt_id)
        for child in sorted(dependents.get(flt_id, ())):
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)

    # 剩下的是环以及依赖环的节点：validate 已报 error，这里直接不编译。
    return [filters[flt_id].to_dict() for flt_id in ordered]


# ---------------------------------------------------------------------------
# 编译入口
# ---------------------------------------------------------------------------

def compile_pipeline(state: model.PipelineState) -> Runtime:
    """把 PipelineState 编译成 Runtime（纯计算，任何配置都不会抛异常）."""
    errors, warnings = validate(state)

    try:
        seq = int(getattr(state, "seq", 0) or 0)
    except (TypeError, ValueError):
        seq = 0

    runtime = Runtime(seq=seq)
    runtime.errors = errors
    runtime.warnings = warnings
    runtime.valid = not errors

    runtime.ports, runtime.edges = _build_ports(state)
    runtime.readers = _build_readers(state)
    runtime.filters = _ordered_filters(state)
    runtime.waves = [wave.to_dict() for _wid, wave in _sorted_items(state.waves or {})]
    runtime.writes = [wr.to_dict() for _wid, wr in _sorted_items(state.writes or {})]
    return runtime


__all__ = ["Runtime", "validate", "compile_pipeline"]
