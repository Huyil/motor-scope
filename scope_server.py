#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MotorScope —— 基于 OpenOCD 的电机电流 / 堵转阈值波形观察台.

架构:
    浏览器 UI  <--HTTP/SSE-->  scope_server.py  <--Tcl RPC (tcl_port)-->  openocd.exe
                                      |
                                      +-- 读 AXF/DWARF 得到变量/寄存器地址 (gen_signals.py)

设计要点:
  * 采样用 OpenOCD 的 Tcl read_memory, 不 halt 内核, 电机可以边跑边看;
  * 一次 TCP 命令读多个连续区域 (plan_regions), 目标 50~200 Hz;
  * 前端只收原始整数, 缩放/单位在前端改, 不用重采样;
  * 没有硬件时可切 "仿真" 源, UI 全功能可演示.

用法:
    python scope_server.py --auto --open
    python scope_server.py --sim-connect --open
    python scope_server.py --attach 127.0.0.1:6666 --open
"""
from __future__ import annotations

import argparse
import atexit
import base64
import copy
import io
import json
import math
import os
import queue
import random
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import api_docs
import profiles
import screenshot
import sources
import usb_devices
import wave_groups
from pipeline import api as pipeline_api
from pipeline.history import ConflictError as PipelineConflict
from pipeline.store import SampleBlock
from record_cache import RecordCache

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DEFAULT = os.path.abspath(os.path.join(HERE, "..", ".."))
WORKSPACE_PATH = os.path.join(HERE, "runtime", "workspace.json")
# /api/history 默认抽稀预算：只决定一次最多回多少点，不影响窗口覆盖范围。
HISTORY_POINTS = 50000

# 编译/烧录串行化：避免双击或两个标签页同时开 UV4 抢 H7-TOOL。
FLASH_LOCK = threading.Lock()
WEB_DIR = os.path.join(HERE, "web")
SIGNALS_JSON = os.path.join(HERE, "signals.json")
PROFILES_DIR = os.path.join(HERE, "profiles")
VERSION = "1.0.0"

_AXIS_RIGHT = re.compile(
    r"(vol|speed|level|state|power|conts|tick|duty|ccr|arr|batlevel|direction|overlevel)",
    re.I,
)


def default_axis(name: str) -> str:
    """电流/阈值/ADC 走左轴; 电压/转速/档位/状态等上下文走右轴."""
    return "right" if _AXIS_RIGHT.search(name or "") else "left"


def default_unit(name: str) -> str:
    n = name or ""
    if re.search(r"(threshold|current|adc\.RES|offset)", n, re.I):
        return "counts"
    if re.search(r"(vol|ccr|duty)", n, re.I):
        return "duty"
    if re.search(r"speed", n, re.I):
        return "cnt"
    if re.search(r"(tick|msTick)", n, re.I):
        return "ms"
    return ""


MCU_DIR = os.path.join(WEB_DIR, "mcu")
MCU_INDEX = os.path.join(MCU_DIR, "index.json")
CW32_SIGNATURE_ADDR = 0x001007E0   # 16 字节 ASCII 型号
CW32_SIGNATURE_LEN = 16
CH32_ESIG_FLASH_ADDR = 0x1FFFF7E0  # 低 16 位 = Flash KB
CH32_ESIG_UID_ADDR = 0x1FFFF7E8    # 96-bit UID
CORTEX_M0_CPUID = 0x410CC200       # Cortex-M0
CORTEX_M0PLUS_CPUID = 0x410CC601   # Cortex-M0+
ARM_CPUID = (CORTEX_M0_CPUID, CORTEX_M0PLUS_CPUID)
LKS_AFE_INFO_ADDR = 0x40000004     # SYS_AFE_INFO: Series[7:4] / Version[3:0]
LKS_SERIES = 7                     # 0x7 = LKS32MC07x


def load_mcu_index() -> Dict[str, Any]:
    """读 web/mcu/index.json（网页端同一份数据）；缺失/损坏时返回空表。"""
    try:
        with open(MCU_INDEX, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return data
    except Exception:
        pass
    return {"schema": 0, "models": []}


def find_mcu_template(mcu: str) -> str:
    """按型号/系列匹配内置寄存器模板；CH32V203 可命中 C8T6/K8T6。"""
    up = str(mcu or "").strip().upper()
    if not up:
        return ""
    for m in load_mcu_index().get("models") or []:
        mid = str(m.get("id") or "")
        fam = str((m.get("identify") or {}).get("family") or "")
        mu = mid.upper()
        if mu == up or (fam and fam.upper() == up) or mu.startswith(up) or up.startswith(mu):
            return mid
    return ""


def _svd_peripherals(path: str) -> List[Dict[str, Any]]:
    """复用 tools/build_mcu_tables.py 的 SVD 解析（derivedFrom/dim/cluster）。"""
    import importlib.util
    tool = os.path.join(HERE, "tools", "build_mcu_tables.py")
    spec = importlib.util.spec_from_file_location("build_mcu_tables", tool)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod.build_ch32(path)


def _svd_device_name(path: str) -> str:
    """只读 SVD 顶层的 <name>（不依赖 pyelftools），用于导入时比对型号。"""
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(path).getroot()
        return str(root.findtext("name") or "").strip()
    except Exception:
        return ""


def auto_target_cfg(mcu: str) -> str:
    """按型号在 tools/*/target 下找同名 cfg（如 n32g003.cfg），返回工程内相对路径.

    新机型没有手写 target 时，至少能自动用上用户放进 cfg 仓库的型号配置；
    找不到就返回空，仍走 ocd.py 的默认 target。
    """
    name = re.sub(r"[^A-Za-z0-9_.-]+", "", str(mcu or "")).strip().lower()
    if len(name) < 4:
        return ""
    tools_dir = os.path.join(HERE, "tools")
    try:
        entries = sorted(os.listdir(tools_dir))
    except OSError:
        return ""
    exact: List[str] = []
    prefix: List[str] = []
    for entry in entries:
        sub = os.path.join(tools_dir, entry)
        if not os.path.isdir(sub):
            continue
        for folder in (os.path.join(sub, "target"), sub):
            try:
                files = sorted(os.listdir(folder))
            except OSError:
                continue
            for fn in files:
                if not fn.lower().endswith(".cfg"):
                    continue
                stem = fn[:-4].lower()
                path = os.path.join(folder, fn)
                if stem == name:
                    exact.append(path)
                elif len(stem) >= 4 and name.startswith(stem):
                    prefix.append(path)
    picked = (exact or prefix)
    if not picked:
        return ""
    return os.path.relpath(picked[0], HERE).replace("\\", "/")


# ---------------------------------------------------------------------------
# CMSIS-DAP 探针兜底：后端（v2 WinUSB / v1 HID）与 adapter serial 大小写
# ---------------------------------------------------------------------------
def _cmsis_dap_iface_alternates(iface_path: str) -> List[str]:
    """同一颗探针的另一种后端 cfg：cmsis-dap.cfg(v2/auto) <-> cmsis-dap-v1.cfg(HID)。

    不同 DAPLink 固件的 HID v1 实现差别很大：H7-TOOL 只有 v1 稳，Air32 这类
    则只有 v2(WinUSB) 能应答 CMSIS-DAP 命令。不能全局写死某一种，失败时换另一种。
    """
    base = os.path.basename(str(iface_path or ""))
    if base not in ("cmsis-dap.cfg", "cmsis-dap-v1.cfg"):
        return []
    alt_name = "cmsis-dap-v1.cfg" if base == "cmsis-dap.cfg" else "cmsis-dap.cfg"
    alt = os.path.join(os.path.dirname(str(iface_path)), alt_name)
    return [alt] if os.path.isfile(alt) else []


def _serial_case_variants(serial: str) -> List[str]:
    """adapter serial 匹配是大小写敏感的；Windows PNP 实例后缀会被大写，
    而部分 DAPLink 固件上报的 USB 序列号是小写（Air32 CMSIS-DAP 就是）。
    依次试原样 / 全小写 / 全大写；H7-TOOL 的序列号本身含大写 B，原样即可命中。
    """
    serial = str(serial or "").strip()
    if not serial:
        return [""]
    out = [serial]
    for cand in (serial.lower(), serial.upper()):
        if cand not in out:
            out.append(cand)
    return out


def _is_adapter_retryable(exc: BaseException) -> bool:
    """只有「探针没打开 / 协议不通」才换后端或序列号重试。

    目标没供电、SWD 接错（cannot read IDR / DP）属于接线问题，换后端没用，
    直接报错，避免把 15s 超时重复三遍。
    """
    text = str(exc).lower()
    keys = (
        "unable to find a matching cmsis-dap",
        "cmd_info failed",
        "could not claim interface",
        "libusb_error",
        "no cmsis-dap device",
        "invalid command name",
        "unknown command",
        "adapter serial",
        # WinUSB(v2) 后端在 WCH-Link 上有时不报致命行、只是挂着；
        # start() 超时也必须允许换 cmsis-dap-v1.cfg / 换序列号重试，
        # 否则永远走不到能用的 HID(v1) 后端。
        "等待 openocd 启动超时",
    )
    return any(k in text for k in keys)


# 端口探测缓存：{ (host, port, timeout): (结果, 到期时刻) }
# status_payload 每秒被每个 SSE 客户端调用一次，里面每个源要做 2 次 TCP 探测。
# 端点不可达（丢包/防火墙）时 create_connection 会**阻塞满 timeout**（0.4s），
# 多源叠加直接卡住 SSE 线程 → 页面“1 秒才刷新一次”。所以：
#   1) 结果缓存（成功 1s / 失败 1.5s），同一端口不重复探测；
#   2) 探测放到独立线程，调用方最多等很短时间，超时先返回“上次结果”。
_PROBE_CACHE: Dict[Any, Any] = {}
_PROBE_LOCK = threading.Lock()
_PROBE_BUDGET = 0.05            # 调用方可接受的等待上限（秒）


def _probe_sync(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def tcp_port_open(host: str, port: int, timeout: float = 0.6,
                  fresh: bool = True) -> bool:
    """探测 host:port 是否可连（用于自定义源服务/面板是否已运行）。

    **非阻塞**：结果缓存 1~1.5s；缓存过期时后台线程去探，调用方最多等
    ``_PROBE_BUDGET``（50ms），超时先返回上次结果。这样 status_payload
    永远不会被不可达端点拖住（那会让 SSE 每秒卡 0.4s×源数）。
    """
    try:
        host = str(host or "127.0.0.1")
        port = int(port)
    except (TypeError, ValueError):
        return False
    if port <= 0:
        return False
    key = (host, port)
    if fresh:
        # 低频、需要“当前真实状态”的调用（launch 就绪轮询、手动刷新）走直读，
        # 不受缓存影响；高频的 status 路径仍走缓存避免阻塞。
        return _probe_sync(host, port, timeout)
    now = time.monotonic()
    with _PROBE_LOCK:
        hit = _PROBE_CACHE.get(key)
        if hit is not None:
            ok, expires, inflight = hit
            if now < expires:
                return ok
            if inflight:
                # 上一轮探测还没回来：先给上次结果，别阻塞
                return ok
        else:
            ok = False
        _PROBE_CACHE[key] = (ok, now + 1.5, True)

    done = threading.Event()
    box: List[bool] = [ok]

    def run() -> None:
        res = _probe_sync(host, port, timeout)
        with _PROBE_LOCK:
            box[0] = res
            _PROBE_CACHE[key] = (res, time.monotonic() + (1.0 if res else 1.5), False)
        done.set()

    try:
        threading.Thread(target=run, name="tcp-probe-%s:%s" % (host, port),
                         daemon=True).start()
    except Exception:
        return ok
    done.wait(_PROBE_BUDGET)
    with _PROBE_LOCK:
        cur = _PROBE_CACHE.get(key)
    return box[0] if cur is None else cur[0]


def resolve_source_path(raw: str) -> str:
    """把 API 传入的 AXF/SVD 路径规范成宿主可读绝对路径（支持 Windows/WSL 映射）。"""
    p = profiles.host_path(str(raw or "").strip())
    if not p:
        return ""
    if not os.path.isabs(p):
        p = os.path.abspath(os.path.join(HERE, p))
    return p


def _read_bytes(source: Any, addr: int, length: int) -> bytes:
    buf = bytearray()
    for off in range(0, length, 4):
        word = int(source.read_word(addr + off)) & 0xFFFFFFFF
        buf += word.to_bytes(4, "little")
    return bytes(buf[:length])


def _decode_lks_flash(code: int, ident: Dict[str, Any]) -> int:
    table = ident.get("flash_kb_table") or [32, 64, 128, 128]
    try:
        return int(table[code & 0x3])
    except Exception:
        return 0


def probe_chip(source: Any, index: Dict[str, Any],
               expected: str = "") -> Optional[Dict[str, Any]]:
    """按芯片 ID 区识别型号，并与符号表/固件里的型号比对。

    同一颗 ARM Cortex-M 上要区分两家:
      * CW32L0x: CPUID 0x410CC601/0x410CC200，型号在 0x001007E0 起 16 字节 ASCII；
      * LKS32MC07x: SYS_AFE_INFO @0x4000_0004，Series[7:4]=7，Version[3:0]；
        Flash 容量在 FLASH_SIZE @0x0002_001C 的 [7:6]（0/1/2/3 -> 32/64/128/128KB）。
    非 ARM（CH32V203 RISC-V）: 无 Cortex-M CPUID; Flash 容量在 0x1FFFF7E0（KB），
              UID 在 0x1FFFF7E8。C8/K8 同 die，只能识别到系列。
    """
    if source is None or getattr(source, "kind", "none") == "sim":
        return None
    expected = str(expected or "").strip()
    models = index.get("models") or []
    out: Dict[str, Any] = {
        "detected": "", "vendor": "", "family": "", "exact": False,
        "candidates": [], "expected": expected, "match": None,
        "warning": "", "evidence": {},
    }

    cpuid = None
    try:
        cpuid = int(source.read_word(0xE000ED00)) & 0xFFFFFFFF
        out["evidence"]["cpuid"] = cpuid
    except Exception as exc:
        out["evidence"]["cpuid_error"] = str(exc)

    if cpuid in ARM_CPUID:
        # --- 先试 CW32 签名区: 读失败/不是 "CW32" 就落到 LKS ---
        cw32_type = ""
        try:
            raw = _read_bytes(source, CW32_SIGNATURE_ADDR, CW32_SIGNATURE_LEN)
            text = raw.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
            # LKS 的同地址可能是随机数据: 只保留可打印字符, 避免把乱码写进 evidence
            text = "".join(ch for ch in text if 32 <= ord(ch) < 127)
            out["evidence"]["cw32_type"] = text
            if text.upper().startswith("CW32"):
                cw32_type = text
        except Exception as exc:
            out["evidence"]["cw32_error"] = str(exc)

        if cw32_type:
            out["detected"] = cw32_type
            out["vendor"] = "CW"
            out["family"] = "CW32L0"
            out["exact"] = True
            up = cw32_type.upper()
            cands = []
            for m in models:
                ident = m.get("identify") or {}
                if ident.get("kind") != "cw32-signature":
                    continue
                names = [str(m.get("id") or "").upper()]
                names += [str(a).upper() for a in (m.get("aliases") or [])]
                names += [str(ident.get("expected_type") or "").upper()]
                # 签名区可能带封装/温度后缀 (CW32L011K8U6), 按型号前缀归属
                if any(n and (up == n or up.startswith(n) or n.startswith(up)) for n in names):
                    cands.append(str(m.get("id")))
            out["candidates"] = cands or [cw32_type]
        else:
            # --- Linko LKS32MC07x ---
            for m in models:
                ident = m.get("identify") or {}
                if ident.get("kind") != "lks-afe":
                    continue
                addr = int(str(ident.get("info_addr") or "0x40000004"), 0)
                try:
                    info = int(source.read_word(addr)) & 0xFFFFFFFF
                except Exception as exc:
                    out["evidence"]["lks_error"] = str(exc)
                    break
                series = (info >> int(ident.get("series_shift", 4))) & int(
                    ident.get("series_mask", 0xF))
                version = (info >> int(ident.get("version_shift", 0))) & int(
                    ident.get("version_mask", 0xF))
                out["evidence"]["lks_afe_info"] = info
                out["evidence"]["lks_series"] = series
                out["evidence"]["lks_version"] = version
                if series != int(ident.get("expected_series", LKS_SERIES)):
                    break
                fam = str(ident.get("family") or m.get("id") or "LKS32MC07x")
                out["detected"] = fam
                out["vendor"] = str(m.get("vendor") or "Linko")
                out["family"] = fam
                out["exact"] = False
                out["candidates"] = [
                    str(x.get("id")) for x in models
                    if (x.get("identify") or {}).get("kind") == "lks-afe"
                    and str((x.get("identify") or {}).get("family") or x.get("id")) == fam
                ]
                flash_addr = str(ident.get("flash_size_addr") or "")
                if flash_addr:
                    try:
                        reg = int(source.read_word(int(flash_addr, 0))) & 0xFFFFFFFF
                        code = (reg >> int(ident.get("flash_code_shift", 6))) & int(
                            ident.get("flash_code_mask", 0x3))
                        out["evidence"]["flash_size_code"] = code
                        kb = _decode_lks_flash(code, ident)
                        if kb:
                            out["evidence"]["flash_kb"] = kb
                    except Exception as exc:
                        out["evidence"]["flash_size_error"] = str(exc)
                break
    else:
        # --- CH32V203 (RISC-V ESIG) ---
        try:
            flash_kb = int(source.read_word(CH32_ESIG_FLASH_ADDR)) & 0xFFFF
            out["evidence"]["flash_kb"] = flash_kb
            cands = [m for m in models
                     if (m.get("identify") or {}).get("kind") == "ch32-esig"
                     and int(m.get("flash_kb") or 0) == flash_kb]
            if cands:
                ident = cands[0].get("identify") or {}
                out["vendor"] = str(cands[0].get("vendor") or "WCH")
                out["family"] = str(ident.get("family") or "CH32V203")
                out["detected"] = out["family"]
                out["candidates"] = [str(m.get("id")) for m in cands]
                out["exact"] = len(cands) == 1
            try:
                out["evidence"]["uid"] = _read_bytes(source, CH32_ESIG_UID_ADDR, 12).hex()
            except Exception:
                pass
        except Exception as exc:
            out["evidence"]["ch32_error"] = str(exc)

    if out["detected"] and expected:
        names = set()
        for m in models:
            mid = str(m.get("id") or "")
            if out["candidates"] and mid not in out["candidates"]:
                continue
            names.add(mid.upper())
            names.update(str(a).upper() for a in (m.get("aliases") or []))
        match = expected.upper() in names or expected.upper() == out["detected"].upper()
        if not match and out["family"]:
            match = expected.upper().startswith(out["family"].upper()) or \
                out["family"].upper().startswith(expected.upper())
        out["match"] = bool(match)
        if not match:
            out["warning"] = "芯片型号不一致：检测到 %s，符号表/固件为 %s" % (
                out["detected"], expected)
    return out


PALETTE = [
    "#22d3ee", "#f59e0b", "#a78bfa", "#34d399", "#f472b6",
    "#60a5fa", "#fb7185", "#facc15", "#2dd4bf", "#c084fc",
    "#fb923c", "#4ade80",
]

import ocd  # noqa: E402  (同目录)


# --------------------------------------------------------------------------
# 数据模型
# --------------------------------------------------------------------------
class Signal:
    __slots__ = ("id", "name", "addr", "size", "signed", "shift", "width",
                 "scale", "offset", "unit", "color", "step", "visible", "axis",
                 "is_float", "source", "key", "valid_min", "valid_max")

    def __init__(self, data: Dict[str, Any]):
        raw_id = str(data.get("id") or data.get("name") or "")
        source = str(data.get("source") or "")
        if "::" in raw_id:
            head, tail = raw_id.split("::", 1)
            if head and tail:
                source = source or head
                raw_id = tail
        self.id = raw_id
        self.source = source or "default"
        self.key = str(data.get("key") or (self.source + "::" + self.id))
        if "::" not in self.key:
            self.key = self.source + "::" + self.key
        if not self.source:
            self.source = self.key.split("::", 1)[0] or "default"
        self.name = str(data.get("name") or self.id)
        self.addr = int(data.get("addr") or 0)
        self.size = int(data.get("size") or 4)
        self.signed = bool(data.get("signed"))
        bit = data.get("bit") or data.get("bits")
        if isinstance(bit, (list, tuple)) and len(bit) >= 2:
            self.shift = int(bit[0])
            self.width = int(bit[1])
        else:
            self.shift = int(data.get("shift") or 0)
            self.width = int(data.get("width") or 0)
        # 旧 signals.json 没有 float 标记时按 type 兜底（目前只支持 float32）
        ftype = str(data.get("type") or "").strip().lower()
        self.is_float = bool(not self.width and (
            data.get("float") or data.get("is_float") or
            (self.size == 4 and ftype in ("float", "float32", "_float"))
        ))
        self.scale = float(data.get("scale") or 1.0)
        self.offset = float(data.get("offset") or 0.0)

        def _bound(*names):
            for name in names:
                raw = data.get(name)
                if raw is None or raw == "":
                    continue
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    continue
            return None

        # 可选：该通道合法物理量范围。超出就按坏读处理（不画不记数值），
        # 用来挡“适配器静默返回错位字”这类日志里看不出来的腐坏。
        self.valid_min = _bound("valid_min", "min", "range_min")
        self.valid_max = _bound("valid_max", "max", "range_max")
        if data.get("unit") is not None:
            self.unit = str(data.get("unit") or "")
        else:
            self.unit = default_unit(self.name)
        self.color = str(data.get("color") or "")
        self.step = bool(data.get("step"))
        self.visible = data.get("visible", True) is not False
        self.axis = str(data.get("axis") or default_axis(self.name))

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "id": self.id, "name": self.name, "addr": self.addr,
            "size": self.size, "signed": self.signed,
            "scale": self.scale, "offset": self.offset,
            "unit": self.unit, "color": self.color,
            "step": self.step, "visible": self.visible,
            "source": self.source, "key": self.key,
        }
        if self.valid_min is not None:
            d["valid_min"] = self.valid_min
        if self.valid_max is not None:
            d["valid_max"] = self.valid_max
        if self.width:
            d["bit"] = [self.shift, self.width]
        if self.is_float:
            d["float"] = True
        d["axis"] = self.axis
        return d

    def mask(self) -> int:
        bits = self.width or (self.size * 8)
        return (1 << bits) - 1

    def decode(self, raw: int) -> Any:
        if self.width:
            v = (raw >> self.shift) & self.mask()
        else:
            v = raw & self.mask()
            if self.is_float and self.size == 4:
                fv = struct.unpack("<f", struct.pack("<I", v & 0xFFFFFFFF))[0]
                # NaN/Inf 不能进 JSON（浏览器 JSON.parse 不接受 NaN），用 null 表示
                return fv if math.isfinite(fv) else None
            if self.signed:
                sign = 1 << (self.size * 8 - 1)
                if v & sign:
                    v -= sign << 1
        return v

    def span(self) -> Tuple[int, int]:
        if self.width:
            # 位域所在存储单元按字段大小读
            return (self.addr, self.size)
        return (self.addr, self.size)


class Source:
    kind = "none"
    closed = False          # close() 置 True；采样线程据此忽略断开时的收尾异常

    def read(self, signals: Sequence[Signal]) -> List[int]:
        raise NotImplementedError

    def read_word(self, addr: int) -> int:
        """读 addr 所在对齐 32bit 字 (写入回读/位域 RMW 用)."""
        return 0

    def write(self, addr: int, size: int, value: int) -> None:
        raise RuntimeError("当前信号源不支持写入")

    def close(self) -> None:
        pass

    def info(self) -> Dict[str, Any]:
        return {"kind": self.kind, "connected": False}


class OpenOcdSource(Source):
    kind = "openocd"

    def __init__(self, proc: ocd.OcdProcess, client: ocd.TclClient):
        self.proc = proc
        self.client = client
        self.regions: List[ocd.Region] = []
        self._region_key: Any = None
        self._starts: List[int] = []
        self.cpuid: Optional[int] = None
        self.riscv = False
        self.try_nohalt = False
        # 区域合并参数: 机型 profile.scan 可覆盖 (地址跨度大时减少往返次数)
        self.max_gap = 64
        self.max_words = 64
        # 调试器代价模型 (ms): 每多一块读区 / 每多读一个字的边际开销.
        # None = 首次采样前自动标定一次 (不同探针差一个量级, 不能写死).
        self.region_cost: Optional[float] = None
        self.word_cost: Optional[float] = None
        self.calibrated = False

    def _calibrate(self, signals: Sequence[Signal]) -> None:
        """测一次当前探针的固定往返开销和每字开销 (只读, 不 halt Cortex-M)."""
        self.calibrated = True
        addr = int(signals[0].span()[0]) & ~0x3
        if self.riscv:
            # halt 读: 停核/恢复的代价在 _read 之外, 这里只给块内边际值一个保守估计
            self.region_cost, self.word_cost = 0.4, 0.25
            return

        def timeit(words: int) -> float:
            best = float("inf")
            for _ in range(3):
                t0 = time.perf_counter()
                self.client.read_regions([(addr, words)])
                best = min(best, (time.perf_counter() - t0) * 1000.0)
            return best

        try:
            one = timeit(1)
            many = timeit(64)
            if many > one:
                self.word_cost = max(0.002, (many - one) / 63.0)
            else:
                self.word_cost = 0.03
            self.region_cost = max(0.1, one - self.word_cost)
        except Exception as exc:
            self.region_cost, self.word_cost = 2.0, 0.03
            try:
                self.proc._append_log("代价标定失败, 用保守默认值: %s" % exc)
            except Exception:
                pass

    def _prepare(self, signals: Sequence[Signal]) -> None:
        key = tuple((s.addr, s.span()[1]) for s in signals)
        if key == self._region_key:
            return
        if not self.calibrated:
            self._calibrate(signals)
        self.regions = ocd.plan_regions([s.span() for s in signals],
                                        max_words=self.max_words,
                                        max_gap=self.max_gap,
                                        region_cost=self.region_cost,
                                        word_cost=self.word_cost)
        words = sum(r.words for r in self.regions)
        cost = ocd.plan_cost(self.regions, self.region_cost, self.word_cost)
        try:
            self.proc._append_log("采样区域: %d 块 / %d 字 (gap<=%d, 标定 %.2f ms/块 + %.3f ms/字%s)" % (
                len(self.regions), words, self.max_gap,
                self.region_cost or 0.0, self.word_cost or 0.0,
                ", 预计 %.1f ms/轮 ≈ %.0f Hz" % (cost, 1000.0 / cost) if cost else ""))
        except Exception:
            pass
        self._starts = []
        total = 0
        for r in self.regions:
            self._starts.append(total)
            total += r.words
        self._region_key = key

    def plan_stats(self) -> Dict[str, Any]:
        words = sum(r.words for r in self.regions)
        cost = ocd.plan_cost(self.regions, self.region_cost, self.word_cost)
        return {
            "regions": len(self.regions),
            "words": words,
            "region_cost_ms": self.region_cost,
            "word_cost_ms": self.word_cost,
            "estimate_ms": cost,
            "estimate_hz": (1000.0 / cost) if cost else None,
        }

    def read(self, signals: Sequence[Signal]) -> List[int]:
        if not signals:
            return []
        self._prepare(signals)
        regions = [(r.addr, r.words) for r in self.regions]
        if self.riscv:
            words = None
            if self.try_nohalt:
                # 先尝试运行中读（SBA / 硬件采样）；WCH-Link 当前不支持则回退 halt
                try:
                    words = self.client.read_regions(regions)
                except (ocd.OcdTransportError, ocd.OcdReadIntegrityError):
                    raise
                except Exception:
                    self.try_nohalt = False
            if words is None:
                words = self.client.read_regions_halt(regions)
        else:
            words = self.client.read_regions(regions)
        out: List[int] = []
        for s in signals:
            region = None
            idx = 0
            addr, size = s.span()
            # 线性找区域, 信号数一般 < 32
            for i, r in enumerate(self.regions):
                if r.addr <= addr < r.end:
                    region = r
                    idx = self._starts[i] + (addr - r.addr) // 4
                    break
            if region is None:
                out.append(0)
                continue
            word = words[idx] if idx < len(words) else 0
            raw = ocd.decode_word(word, addr, region, size)
            out.append(s.decode(raw))
        return out

    def read_word(self, addr: int) -> int:
        addr = int(addr) & ~0x3
        if self.riscv:
            if self.try_nohalt:
                try:
                    return self.client.read_regions([(addr, 1)])[0]
                except (ocd.OcdTransportError, ocd.OcdReadIntegrityError):
                    raise
                except Exception:
                    self.try_nohalt = False
            return self.client.read_regions_halt([(addr, 1)])[0]
        return self.client.read_words(addr, 1)[0]

    def write(self, addr: int, size: int, value: int) -> None:
        if self.riscv:
            try:
                self.client.command("halt")
                self.client.write_mem(int(addr), int(size), int(value))
            finally:
                try:
                    self.client.command("resume")
                except Exception:
                    pass
            return
        self.client.write_mem(int(addr), int(size), int(value))

    def close(self) -> None:
        # 先标记关闭，采样线程在途的 read() 收到 socket 关闭错误时不再上报告警
        self.closed = True
        # RISC-V 调试读会 halt，关闭前务必让目标继续跑
        if self.riscv:
            try:
                self.client.command("resume")
            except Exception:
                pass
        self.proc.stop()

    def info(self) -> Dict[str, Any]:
        p = self.proc
        return {
            "kind": "openocd",
            "connected": bool(self.client.connected),
            "port": p.port,
            "pid": p.pid,
            "running": p.running,
            "exe": p.paths.exe,
            "iface": p.paths.iface,
            "target": p.paths.target,
            "serial": p.serial,
            "cpuid": self.cpuid,
            "plan": self.plan_stats(),
            # 批读完整性校验是否真开着（capture 握手失败会降级）
            "integrity": {
                "checked": bool(getattr(self.client, "checked_reads", False)),
                "error": str(getattr(self.client, "check_error", "") or ""),
            },
        }


class AttachedSource(Source):
    kind = "attach"

    def __init__(self, client: ocd.TclClient, host: str, port: int):
        self.client = client
        self.host = host
        self.port = port
        self.cpuid: Optional[int] = None
        self._inner = OpenOcdSource.__new__(OpenOcdSource)
        self._inner.client = client
        self._inner.regions = []
        self._inner._region_key = None
        self._inner._starts = []
        self._inner.riscv = False
        self._inner.try_nohalt = False
        self._inner.max_gap = 64
        self._inner.max_words = 64
        self._inner.region_cost = None
        self._inner.word_cost = None
        self._inner.calibrated = False

    def read(self, signals: Sequence[Signal]) -> List[int]:
        return OpenOcdSource.read(self._inner, signals)

    def plan_stats(self) -> Dict[str, Any]:
        return OpenOcdSource.plan_stats(self._inner)

    def read_word(self, addr: int) -> int:
        return self.client.read_words(int(addr) & ~0x3, 1)[0]

    def write(self, addr: int, size: int, value: int) -> None:
        self.client.write_mem(int(addr), int(size), int(value))

    def close(self) -> None:
        self.closed = True
        self.client.close()

    def info(self) -> Dict[str, Any]:
        client = self.client
        return {"kind": "attach",
                "connected": bool(getattr(client, "connected", False)),
                "host": self.host, "port": self.port, "cpuid": self.cpuid,
                "plan": self.plan_stats()}


def sim_test_wave(name: str, t: float, rand: random.Random) -> float:
    """仿真源的显式测试波形（不依赖信号目录，可按 name 注入）.

    ``sim.sawtooth`` / ``sim.triangle`` / ``sim.square`` / ``sim.noise`` /
    ``sim.spikes`` / ``sim.ripple``；也接受 ``sim.xxx.1`` 之类后缀。
    """
    n = str(name or "").lower()
    ph = lambda p: (t / p) % 1.0
    if n.startswith("sim.sawtooth"):
        return 1000.0 + 500.0 * (2.0 * ph(1.6) - 1.0)
    if n.startswith("sim.triangle"):
        p = ph(1.6)
        return 1000.0 + 500.0 * (1.0 - 4.0 * abs(p - 0.5))
    if n.startswith("sim.square"):
        return 1500.0 if ph(1.2) < 0.5 else 500.0
    if n.startswith("sim.noise"):
        return 1000.0 + 120.0 * rand.gauss(0.0, 1.0) + 80.0 * math.sin(t * 0.35)
    if n.startswith("sim.spikes"):
        spike = 900.0 if (t % 1.7) < 0.05 else 0.0
        return 1000.0 + spike + 25.0 * rand.gauss(0.0, 1.0)
    if n.startswith("sim.ripple"):
        return (1000.0 + 220.0 * math.sin(t * 2.0 * math.pi * 3.1)
                + 45.0 * math.sin(t * 2.0 * math.pi * 31.0)
                + 25.0 * rand.gauss(0.0, 1.0))
    return 1000.0 + 300.0 * math.sin(t * 2.0 * math.pi / 2.5)


class SimSource(Source):
    kind = "sim"

    def __init__(self):
        self.start = time.monotonic()
        self.rand = random.Random(2159)
        self.over_ticks = 0
        self.mem: Dict[int, int] = {}

    def read_word(self, addr: int) -> int:
        base = int(addr) & ~0x3
        return sum(self.mem.get(base + i, 0) << (8 * i) for i in range(4))

    def write(self, addr: int, size: int, value: int) -> None:
        mask = (1 << (int(size) * 8)) - 1
        value = int(value) & mask
        for i in range(int(size)):
            self.mem[int(addr) + i] = (value >> (8 * i)) & 0xFF

    def read(self, signals: Sequence[Signal]) -> List[int]:
        t = time.monotonic() - self.start
        # 30 秒一个循环: 升速 -> 加负载(跨阈值) -> 卸载 -> 巡航 -> 降速.
        # 首尾都在 level=1, 所以 20s 窗口里不会看到循环接缝的跳变.
        cycle = 30.0
        phase = t % cycle
        if phase < 5.0:
            lvl = 1.0 + 34.0 * (phase / 5.0)
        elif phase < 22.0:
            lvl = 35.0
        elif phase < 26.0:
            lvl = 35.0 - 34.0 * ((phase - 22.0) / 4.0)
        else:
            lvl = 1.0
        base = 55.0 + lvl * 24.0
        if 5.0 <= phase < 8.0:
            load = 520.0 * (phase - 5.0) / 3.0
        elif 8.0 <= phase < 10.0:
            load = 520.0
        elif 10.0 <= phase < 14.0:
            load = 520.0 * (1.0 - (phase - 10.0) / 4.0)
        else:
            load = 0.0
        ripple = 18.0 * math.sin(t * 9.0) + self.rand.uniform(-6, 6)
        current = max(0.0, base + load + ripple)
        threshold = 547.0 + (lvl / 35.0) * 846.0
        over = current >= threshold
        if over:
            self.over_ticks += 1
        else:
            self.over_ticks = max(0, self.over_ticks - 2)
        vol = 300.0 + lvl * 30.0
        state = 4 if over else 3
        values: List[int] = []
        for s in signals:
            name = s.name
            v: float
            if name.endswith("motor.over.current") or name == "motor.over.current":
                v = current
            elif name == "adc.RES[0]":
                v = current + 20.0 * math.sin(t * 37.0)
            elif name in ("motor.over.thresholdLast", "motor.over.threshold"):
                v = threshold
            elif name in ("motor.over.offsetThreshold",):
                v = max(0.0, (current - threshold + 200.0) * 0.3)
            elif name in ("motor.over.offset",):
                v = 270.0
            elif name in ("motor.over.totalOverTick",):
                v = self.over_ticks
            elif name == "motor.Scfg.vol":
                v = vol
            elif name == "motor.Scfg.speed":
                v = 1050.0
            elif name in ("motor.speedlevel",):
                v = lvl
            elif name == "motor.state":
                v = state
            elif name == "motor.power":
                v = 1
            elif name == "adc.conts":
                v = int(t * 40) % 10
            elif name == "sys.state":
                v = 1
            elif name.startswith("sim."):
                # 测试波形：锯齿/三角/方波/噪声/尖峰/纹波（API 注入 signal 即可用）
                v = sim_test_wave(name, t, self.rand)
            else:
                # 未建模的信号给一个缓慢的正弦, 便于区分
                h = sum(ord(c) for c in name) or 1
                v = 128 + 60 * math.sin(t * 0.7 + (h % 97) * 0.13)
            # 被 /api/write 写过的地址, 用写入值覆盖仿真值
            if any((s.addr + i) in self.mem for i in range(int(s.size or 1))):
                raw = sum(self.mem.get(s.addr + i, 0) << (8 * i) for i in range(int(s.size or 1)))
                if s.width:
                    v = (raw >> s.shift) & ((1 << s.width) - 1)
                else:
                    v = raw
                    if s.signed:
                        sign = 1 << (s.size * 8 - 1)
                        if v & sign:
                            v -= sign << 1
            values.append(self._fit(s, int(round(v))))
        return values

    @staticmethod
    def _fit(s: Signal, v: int) -> int:
        bits = s.width or (s.size * 8)
        if bits < 32:
            v &= (1 << bits) - 1
        else:
            v &= 0xFFFFFFFF
        return v

    def info(self) -> Dict[str, Any]:
        return {"kind": "sim", "connected": True}


# --------------------------------------------------------------------------
# Hub / 录制 / 采样线程
# --------------------------------------------------------------------------
class Hub:
    def __init__(self):
        self._subs: List[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            try:
                self._subs.remove(q)
            except ValueError:
                pass

    def count(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, msg: Dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass


class Recorder:
    """环形录制：连接后自动开始；队列满后最旧样本被丢弃，起始时间随之前移。"""

    def __init__(self, limit: int = 300000):
        self.limit = limit
        self.active = False
        self.started = 0.0
        self.data: Deque[Tuple[float, List[int]]] = deque(maxlen=limit)
        self.signals: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def start(self, signals: Sequence[Signal]) -> None:
        with self._lock:
            self.active = True
            self.started = time.time()
            self.data.clear()
            self.signals = [s.to_dict() for s in signals]

    def set_signals(self, signals: Sequence[Signal]) -> None:
        """配置变化时同步录制列；列集合变了就重新开始（旧数据列数对不上）。"""
        new = [s.to_dict() for s in signals]
        with self._lock:
            old_ids = [(str(x.get("id")), bool(x.get("float"))) for x in self.signals]
            new_ids = [(str(x.get("id")), bool(x.get("float"))) for x in new]
            if old_ids != new_ids:
                self.data.clear()
                self.started = time.time()
            self.signals = new

    def stop(self) -> None:
        with self._lock:
            self.active = False

    def reset(self) -> None:
        with self._lock:
            self.data.clear()
            self.started = time.time()

    def append(self, t_ms: float, values: List[int]) -> None:
        if not self.active:
            return
        with self._lock:
            self.data.append((t_ms, list(values)))

    def info(self) -> Dict[str, Any]:
        with self._lock:
            n = len(self.data)
            first = self.data[0][0] if n else None
            last = self.data[-1][0] if n else None
            span = ((last - first) / 1000.0) if n > 1 else 0.0
            now = time.time()
            if n:
                start_wall = now - span
            else:
                start_wall = self.started if self.active and self.started else 0.0
            return {
                "active": self.active,
                "count": n,
                "seconds": round(span, 2),
                "start_wall": round(start_wall, 3) if start_wall else 0,
                "oldest_t": first,
                "latest_t": last,
                "limit": self.limit,
                "signals": [{"id": x.get("id"), "name": x.get("name"), "unit": x.get("unit")}
                            for x in self.signals],
            }

    def csv(self, only_ids: Optional[Sequence[str]] = None) -> str:
        with self._lock:
            signals = [Signal(s) for s in self.signals] or []
            rows = list(self.data)
        keep: Optional[List[int]] = None
        if only_ids:
            want = set(str(x) for x in only_ids)
            matched = [i for i, s in enumerate(signals) if s.id in want]
            if matched:
                keep = matched
                signals = [signals[i] for i in matched]
            # 没有任何 id 命中（例如前端保存的 recordSel 已过期）时保留全部列，
            # 避免出现“表头有变量、数据行却只有 t_ms”的坏 CSV。
        out = io.StringIO()
        header = ["t_ms"] + ["%s%s" % (s.name, (" [%s]" % s.unit) if s.unit else "") for s in signals]
        out.write(",".join(_csv_cell(h) for h in header) + "\n")
        for t, vals in rows:
            cells = ["%.1f" % t]
            idx = keep if keep is not None else list(range(len(signals)))
            for j, i in enumerate(idx):
                sig = signals[j]
                raw = vals[i] if i < len(vals) else 0
                if raw is None:
                    cells.append("")
                    continue
                try:
                    val = float(raw) * sig.scale + sig.offset
                except (TypeError, ValueError):
                    cells.append("")
                    continue
                if not math.isfinite(val):
                    cells.append("")
                else:
                    cells.append(("%.4f" % val).rstrip("0").rstrip(".")
                                 if sig.scale != 1 or sig.offset else str(raw))
            out.write(",".join(cells) + "\n")
        return out.getvalue()


def _csv_cell(v: Any) -> str:
    s = str(v)
    if any(c in s for c in ",\"\n\r"):
        return '"' + s.replace('"', '""') + '"'
    return s


def parse_multipart(body: bytes, content_type: str) -> Dict[str, Tuple[str, bytes]]:
    """极简 multipart/form-data 解析 (只用于 AXF/头文件导入)."""
    m = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not m:
        return {}
    boundary = ("--" + m.group(1)).encode()
    out: Dict[str, Tuple[str, bytes]] = {}
    for raw in body.split(boundary):
        raw = raw.lstrip(b"\r\n")
        if not raw or raw.startswith(b"--"):
            continue
        if b"\r\n\r\n" not in raw:
            continue
        head, data = raw.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        text = head.decode("utf-8", "replace")
        name_m = re.search(r'name="([^"]+)"', text)
        if not name_m:
            continue
        file_m = re.search(r'filename="([^"]*)"', text)
        out[name_m.group(1)] = (file_m.group(1) if file_m else "", data)
    return out


def _signal_slot_key(signal: "Signal") -> Tuple[Any, ...]:
    return (signal.key, signal.addr, signal.size, signal.shift,
            signal.width, signal.is_float)


def _remap_history_rows(rows, old_signals: Sequence["Signal"],
                        new_signals: Sequence["Signal"]) -> List[List[Any]]:
    """通道集合变化时保留历史：按信号身份重排/补 None，而不是整段清空。"""
    if not rows:
        return []
    index = {}
    for i, sig in enumerate(old_signals):
        index[_signal_slot_key(sig)] = i
    slots = [index.get(_signal_slot_key(sig)) for sig in new_signals]
    out: List[List[Any]] = []
    for row in rows:
        vals = row[1] if isinstance(row, (list, tuple)) and len(row) > 1 else []
        out.append([row[0], [
            vals[j] if j is not None and j < len(vals) else None for j in slots
        ]])
    return out


class Sampler(threading.Thread):
    def __init__(self, hub: Hub, cache=None, history_points: int = 40000):
        super().__init__(name="motor-scope-sampler", daemon=True)
        self.hub = hub
        self.recorder = Recorder()
        self.cache = cache          # 旁路录制缓存；None = 不启用
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.source: Optional[Source] = None
        self.signals: List[Signal] = []
        self.rate = 100.0
        self.epoch = time.monotonic()
        self.samples = 0
        self.rate_actual = 0.0
        self.busy_ms = 0.0      # 一轮采样(读内存+入队+推送)的平滑耗时
        self.duty = 0.0         # 占用率 = busy_ms / 目标周期; >1 表示读不过来
        self.last_t = 0.0
        self.error = ""
        self.generation = 0
        self._rate_t0 = time.monotonic()
        self._rate_n = 0
        # 内存历史是定长环形缓冲：容量 ÷ 采样率 = 可回看的秒数
        # （默认 40000 点，200 Hz 即 200 s）。更早的数据只在录制缓存里。
        try:
            self.history_limit = max(1000, min(1000000, int(history_points or 40000)))
        except (TypeError, ValueError):
            self.history_limit = 40000
        self.history: Deque[List[Any]] = deque(maxlen=self.history_limit)
        self._sig_key: Any = None

    # ---- 配置 ----
    def set_source(self, source: Optional[Source]) -> None:
        with self._cond:
            changed = self.source is not source
            self.source = source
            if changed:
                self.generation += 1
                self.error = ""
                self._cond.notify_all()
        if changed:
            self._wake.set()

    def set_rate(self, rate: float) -> None:
        with self._cond:
            new_rate = float(rate)
            if abs(new_rate - float(self.rate)) <= 1e-9:
                return
            self.rate = new_rate
            self.generation += 1
            self._cond.notify_all()
        self._wake.set()

    def set_signals(self, signals: Sequence[Signal], rate: float) -> None:
        key = tuple((s.key, s.addr, s.size, s.shift, s.width, s.is_float) for s in signals)
        meta_key = tuple((s.key, s.scale, s.offset, s.unit, s.signed, s.color, s.axis)
                         for s in signals)
        new_rate = max(1.0, min(500.0, float(rate or 100)))
        with self._cond:
            changed = key != self._sig_key
            meta_changed = meta_key != getattr(self, "_sig_meta_key", None)
            rate_changed = abs(new_rate - float(self.rate)) > 1e-9
            if not changed and not meta_changed and not rate_changed:
                # 通道构成、标定与速率均未变化：不惊动采样线程、不触发缓存重配
                return
            if changed:
                # 通道集合变了：按 signal.key/地址/宽度重排历史，保留仍然存在的
                # 通道；新通道补 None。直接 clear 会让页面打开时历史波形闪一下
                # 就消失（配置切换触发清空）。
                if signals and self.history:
                    remapped = _remap_history_rows(
                        list(self.history), list(self.signals), list(signals))
                    self.history.clear()
                    self.history.extend(remapped)
                elif not signals:
                    self.history.clear()
                self._sig_key = key
            self._sig_meta_key = meta_key
            self.signals = list(signals)
            self.rate = new_rate
            # 只有列构成变了才让 Agent 的 cursor 作废; 页面重连重复下发同一套
            # 配置时不能把 generation 推高, 否则 long-poll 会被误判为 reset.
            if changed:
                self.generation += 1
            self.error = ""
            self._cond.notify_all()
        # 缓存列约定或标定变化时通知缓存；不阻塞采样线程
        if (changed or meta_changed) and self.cache is not None:
            try:
                self.cache.configure([s.to_dict() for s in self.signals])
            except Exception:
                pass
        self._wake.set()

    def snapshot(self) -> Tuple[Optional[Source], List[Signal], float, int]:
        with self._lock:
            return self.source, list(self.signals), self.rate, self.generation

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._cond:
            self._cond.notify_all()

    # ---- 主循环 ----
    def run(self) -> None:
        next_t = time.monotonic()
        while not self._stop.is_set():
            source, signals, rate, gen = self.snapshot()
            if source is None or not signals:
                with self._lock:
                    self.error = ""
                self._wake.wait(0.25)
                self._wake.clear()
                next_t = time.monotonic()
                continue
            t0 = time.monotonic()
            try:
                values = source.read(signals)
                if gen != self.generation:
                    continue
                # 所有列都是空（源都关闭/未就绪）时不写空行，避免录制里出现
                # 整行 null 的垃圾块；历史保留原样。
                if values and all(v is None for v in values):
                    with self._lock:
                        self.error = ""
                        self.rate_actual = 0.0
                        self._rate_n = 0
                        self._rate_t0 = t0
                    self._pace(t0 + 1.0 / max(0.1, rate))
                    next_t = time.monotonic()
                    continue
                t_ms = (t0 - self.epoch) * 1000.0
                self.samples += 1
                self._rate_n += 1
                self.last_t = t_ms
                self.recorder.append(t_ms, values)
                if self.cache is not None:
                    self.cache.append(t_ms, values)
                row = [round(t_ms, 1), values]
                with self._cond:
                    self.history.append(row)
                    self.error = ""
                    self._cond.notify_all()
                self.hub.publish({"type": "s", "b": [row]})
                if t0 - self._rate_t0 >= 1.0:
                    self.rate_actual = self._rate_n / (t0 - self._rate_t0)
                    self._rate_t0 = t0
                    self._rate_n = 0
            except Exception as exc:
                if getattr(source, "closed", False):
                    # 断开/切换源时在途 read 的 socket 关闭错误：正常收尾，不报警
                    with self._lock:
                        if self.source is source:
                            self.error = ""
                    time.sleep(0.05)
                    continue
                with self._lock:
                    self.error = str(exc)
                time.sleep(0.4)
                continue
            elapsed = time.monotonic() - t0
            period = 1.0 / rate if rate > 0 else 0.0
            # 占用率 = 一轮“读内存 + 入队/推送”耗时占目标周期的比例.
            # >100% 说明读一轮已经超过设定周期: 实际速率由探针决定, 不是设定值.
            with self._lock:
                self.busy_ms = (elapsed * 1000.0 if not self.busy_ms
                                else self.busy_ms * 0.8 + elapsed * 1000.0 * 0.2)
                self.duty = (self.busy_ms / (period * 1000.0)) if period > 0 else 0.0
            next_t = max(next_t + period, t0 + 0.002) if next_t else t0 + period
            if next_t <= time.monotonic():
                # 读一轮已经超过周期: 从当下重新排, 不追赶 (读不动就降速, 不堆积)
                next_t = time.monotonic()
            elif self._pace(next_t):
                next_t = time.monotonic()

    def _pace(self, deadline: float) -> bool:
        """睡到 deadline；返回是否在 deadline 之前被配置变更唤醒。

        **不末段自旋**：CPython 的忙等会反复抢占 GIL，多个源线程 + 采样线程
        一起自旋时会把 HTTP/SSE 线程饿死（页面表现为“1 秒才刷新一次”）。
        精度靠“绝对 deadline 排程”保证：单轮 Event.wait 的过冲不累积。

        Windows 上需 `timeBeginPeriod(1)`（main 里已调），否则等待粒度
        15.6ms 会吃掉 250/300Hz 周期。
        """
        while True:
            if self._wake.is_set():
                self._wake.clear()
                return True
            remain = deadline - time.monotonic()
            if remain <= 0:
                return False
            self._wake.wait(remain)
            if self._wake.is_set():
                self._wake.clear()
                return True

    def history_snapshot(self, seconds: float = 60.0) -> List[List[Any]]:
        with self._lock:
            if not self.history:
                return []
            cutoff = self.last_t - max(1.0, min(180.0, seconds)) * 1000.0
            return [row for row in self.history if row[0] >= cutoff]

    # ---- 录制缓存兜底 -------------------------------------------------
    def _cache_rows(self, start: float, end: float,
                    max_points: int) -> List[List[Any]]:
        """从录制缓存取 [start, end]，按当前通道集重排列（缺列补 None）。"""
        cache = getattr(self, "cache", None)
        if cache is None or not getattr(cache, "enabled", False):
            return []
        if end <= start:
            return []
        try:
            res = cache.window(float(start), float(end), int(max_points))
        except Exception as exc:
            self.cache_error = "读录制缓存失败: %s" % exc
            return []
        rows = res.get("samples") or []
        if not rows:
            return []
        slot: Dict[str, int] = {}
        for i, sig in enumerate(res.get("signals") or []):
            key = str(sig.get("key") or "")
            if key:
                slot[key] = i
        with self._lock:
            signals = list(self.signals)
        out: List[List[Any]] = []
        for item in rows:
            try:
                t, vals = item[0], item[1]
            except (TypeError, IndexError):
                continue
            out.append([t, [
                # 缓存里没有的通道给 None：和“该源当时没采样”语义一致
                vals[slot[key]] if key in slot and slot[key] < len(vals) else None
                for key in (getattr(sig, "key", "") for sig in signals)
            ]])
        return out

    @staticmethod
    def _decimate_rows(rows: List[List[Any]], max_points: int):
        """按索引均匀抽稀（保留首尾）。抽稀只减点，不缩窗口。"""
        n = len(rows)
        if max_points <= 0 or n <= max_points:
            return rows, False
        step = n / float(max_points)
        out = [rows[min(n - 1, int(i * step))] for i in range(max_points)]
        out[-1] = rows[-1]
        return out, True

    def history_between(self, start: Optional[float], end: Optional[float],
                        max_points: int = HISTORY_POINTS) -> Dict[str, Any]:
        """统一读取：[start, end] 内的样本，内存不够就用录制缓存补齐。

        窗口是**语义**，不受 180 秒/40000 点限制；`max_points` 只控制抽稀，
        超过就均匀抽稀（保留首尾），绝不把窗口截短。
        """
        with self._lock:
            rows = list(self.history)
            latest = rows[-1][0] if rows else None
            oldest = rows[0][0] if rows else None
        try:
            t1 = float(end) if end is not None else (latest if latest is not None else 0.0)
        except (TypeError, ValueError):
            t1 = latest or 0.0
        try:
            t0 = float(start) if start is not None else (
                oldest if oldest is not None else 0.0)
        except (TypeError, ValueError):
            t0 = oldest or 0.0
        if t1 < t0:
            t0, t1 = t1, t0
        mem_part = [r for r in rows if t0 <= r[0] <= t1]
        gaps: List[Tuple[float, float]] = []
        if oldest is None or latest is None:
            gaps = [(t0, t1)]
        else:
            if t0 < oldest:
                gaps.append((t0, min(t1, oldest)))
            if t1 > latest:
                gaps.append((max(t0, latest), t1))
        parts: List[List[List[Any]]] = []
        has_cache = False
        try:
            budget = max(1, int(max_points))
        except (TypeError, ValueError):
            budget = HISTORY_POINTS
        for g0, g1 in gaps:
            if g1 <= g0:
                continue
            cached = self._cache_rows(g0, g1, budget)
            if cached:
                parts.append(cached)
                has_cache = True
        if mem_part:
            parts.append(mem_part)
        merged: List[List[Any]] = []
        for part in parts:
            merged.extend(part)
        merged.sort(key=lambda r: r[0])
        uniq: List[List[Any]] = []
        for row in merged:
            if uniq and abs(row[0] - uniq[-1][0]) < 0.05:
                continue
            uniq.append(row)
        sampled, decimated = self._decimate_rows(uniq, budget)
        # 只有真正用上缓存里的点才算 cache/mixed：边界重复点被去重掉时
        # 不该把纯内存结果标成 mixed。
        mem_times = {row[0] for row in mem_part}
        used_cache = any(row[0] not in mem_times for row in uniq)
        if used_cache and mem_part:
            origin = "mixed"
        elif used_cache:
            origin = "cache"
        else:
            origin = "memory"
        return {
            "samples": sampled,
            "signals": self._signals_meta(),
            "source": origin,
            "requested_start": t0,
            "requested_end": t1,
            "start": sampled[0][0] if sampled else None,
            "end": sampled[-1][0] if sampled else None,
            "count": len(uniq),
            "returned": len(sampled),
            "decimated": decimated,
            "max_points": budget,
            "memory_oldest": oldest,
            "memory_latest": latest,
            "generation": self.generation,
            "run_id": self.epoch,
            "retention": self.retention_info(),
        }

    def history_snapshot_ext(self, seconds: float = 60.0) -> Tuple[List[List[Any]], str]:
        """回看 seconds 秒：内存不够就自动从录制缓存补前面那段。"""
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = 60.0
        rows = self.history_snapshot(seconds)
        with self._lock:
            latest = self.history[-1][0] if self.history else None
            oldest = self.history[0][0] if self.history else None
        if latest is None or oldest is None:
            return rows, "memory"
        want = max(1.0, seconds) * 1000.0
        if want <= max(1.0, latest - oldest):
            return rows, "memory"
        head = self._cache_rows(max(0.0, latest - want), oldest - 0.001,
                                max(1, min(self.history_limit, len(rows) + 1000)))
        if not head:
            return rows, "memory"
        return head + rows, "mixed"

    def history_window(self, start: Optional[float] = None,
                       end: Optional[float] = None) -> Dict[str, Any]:
        """取 [start, end] 内的历史样本（单位同 /api/history 的 t_ms）。"""
        with self._lock:
            rows = list(self.history)
            signals = self._signals_meta()
            generation = self.generation
        if not rows:
            return {"signals": signals, "samples": [], "oldest": None,
                    "latest": None, "start": start, "end": end,
                    "generation": generation, "count": 0, "source": "history"}
        oldest, latest = float(rows[0][0]), float(rows[-1][0])
        t0 = oldest if start is None else float(start)
        t1 = latest if end is None else float(end)
        if t1 < t0:
            t0, t1 = t1, t0
        selected = [row for row in rows if t0 <= float(row[0]) <= t1]
        return {
            "signals": signals,
            "samples": selected,
            "oldest": oldest,
            "latest": latest,
            "start": (float(selected[0][0]) if selected else t0),
            "end": (float(selected[-1][0]) if selected else t1),
            "requested_start": t0,
            "requested_end": t1,
            "generation": generation,
            "count": len(selected),
            "source": "history",
        }

    def _signals_meta(self) -> List[Dict[str, Any]]:
        return [s.to_dict() for s in self.signals]

    def app_wall_start_ms(self) -> Optional[float]:
        """t_ms 对应的墙钟起点（由 App 注入；独立用 Sampler 时为空）。"""
        fn = getattr(self, "wall_start", None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                return None
        return None

    def retention_info(self) -> Dict[str, Any]:
        """内存历史能回看多久、以及更早的数据兜底在哪（录制缓存）。"""
        with self._lock:
            rows = list(self.history)
        oldest = rows[0][0] if rows else None
        latest = rows[-1][0] if rows else None
        cache_enabled = bool(getattr(self.cache, "enabled", False))
        return {
            "points": self.history_limit,
            "count": len(rows),
            "oldest": oldest,
            "latest": latest,
            "span_ms": (latest - oldest) if (oldest is not None and latest is not None) else None,
            "cache_enabled": cache_enabled,
            "api": ("GET /api/history?start=<t_ms>&end=<t_ms>&max_points=N（运行时间轴）"
                    " 或 ?wall_start=<epoch_ms>&wall_end=<epoch_ms>（现实时间轴）；"
                    "窗口不受点数限制，max_points 只抽稀"),
            "hint": ("越界部分自动从录制缓存补齐；跨进程重启的历史用 "
                     "/api/record-cache/window?session=<uid>&start=&end= 读。"
                     + ("当前已开启录制缓存" if cache_enabled
                        else "当前未开启录制缓存（--no-record-cache），内存窗口外的数据服务端已不再保留")),
        }

    def history_before(self, before: Optional[float] = None, limit: int = 1000) -> Dict[str, Any]:
        """读 before 之前的最近 limit 点; before 缺省=最新, 立即返回."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 1000
        limit = max(1, min(self.history_limit, limit))
        with self._lock:
            rows = list(self.history)
            signals = self._signals_meta()
            generation = self.generation
            if not rows:
                return {"signals": signals, "samples": [], "cursor": before,
                        "oldest": None, "latest": None, "gap": False,
                        "reset": False, "generation": generation, "count": 0,
                        "run_id": self.epoch}
            oldest, latest = rows[0][0], rows[-1][0]
            if before is None:
                before = latest
            try:
                before = float(before)
            except (TypeError, ValueError):
                before = latest
            gap = before < oldest
            end = 0
            while end < len(rows) and rows[end][0] <= before:
                end += 1
            start = max(0, end - limit)
            selected = rows[start:end]
            source = "memory"
            if not selected and before < oldest:
                # 内存窗口外的分页：直接问录制缓存，别让调用方撞墙
                period = 1000.0 / max(0.1, float(self.rate or 100.0))
                span = max(period, period * float(limit) * 1.5)
                cached = self._cache_rows(max(0.0, before - span), before + period * 0.5,
                                          max(1, limit))
                if cached:
                    selected = cached[-limit:]
                    source = "cache"
                    gap = False
            cursor = selected[-1][0] if selected else before
            return {"signals": signals, "samples": selected, "cursor": cursor,
                    "oldest": oldest, "latest": latest, "gap": gap,
                    "reset": False, "generation": generation, "count": len(selected),
                    "run_id": self.epoch, "retention": self.retention_info(),
                    "source": source,
                    # t_ms 与墙钟的唯一换算依据：wall_ms = wall_start_ms + t_ms
                    "wall_start_ms": self.app_wall_start_ms()}

    def history_after(self, after: Optional[float] = None, limit: int = 1000,
                      timeout: float = 20.0) -> Dict[str, Any]:
        """long-poll: 返回 after 之后的样本; 没有就等, 最多 timeout 秒."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 1000
        limit = max(1, min(self.history_limit, limit))
        try:
            timeout = float(timeout)
        except (TypeError, ValueError):
            timeout = 20.0
        timeout = max(0.0, min(60.0, timeout))
        deadline = time.monotonic() + timeout
        run_id = self.epoch
        with self._cond:
            start_gen = self.generation
            if after is None:
                after = self.history[-1][0] if self.history else -1.0
            else:
                try:
                    after = float(after)
                except (TypeError, ValueError):
                    after = -1.0
            while True:
                rows = list(self.history)
                signals = self._signals_meta()
                generation = self.generation
                oldest = rows[0][0] if rows else None
                latest = rows[-1][0] if rows else None
                if generation != start_gen:
                    # 配置/信号源变了, 旧 cursor 作废
                    return {"signals": signals, "samples": [], "cursor": after,
                            "oldest": oldest, "latest": latest, "gap": True,
                            "reset": True, "timeout": False,
                            "generation": generation, "count": 0,
                            "run_id": run_id}
                if rows:
                    # 服务重启后 t_ms 从头开始；旧 cursor 若在“未来”，
                    # 直接判定 reset，避免客户端 long-poll 一直等不到数据。
                    if after > latest + 5000.0:
                        return {"signals": signals, "samples": [], "cursor": latest,
                                "oldest": oldest, "latest": latest, "gap": True,
                                "reset": True, "timeout": False,
                                "generation": generation, "count": 0,
                                "run_id": run_id}
                    gap = after < oldest
                    start = 0
                    if not gap:
                        while start < len(rows) and rows[start][0] <= after:
                            start += 1
                    if start < len(rows):
                        selected = rows[start:start + limit]
                        return {"signals": signals, "samples": selected,
                                "cursor": selected[-1][0], "oldest": oldest,
                                "latest": latest, "gap": gap, "reset": False,
                                "timeout": False, "generation": generation,
                                "count": len(selected), "run_id": run_id}
                if self._stop.is_set():
                    return {"signals": signals, "samples": [], "cursor": after,
                            "oldest": oldest, "latest": latest, "gap": False,
                            "reset": False, "timeout": False, "stopped": True,
                            "generation": generation, "count": 0,
                            "run_id": run_id}
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return {"signals": signals, "samples": [], "cursor": after,
                            "oldest": oldest, "latest": latest, "gap": False,
                            "reset": False, "timeout": True,
                            "generation": generation, "count": 0,
                            "run_id": run_id}
                self._cond.wait(min(remain, 1.0))

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "rate": self.rate,
                "rate_actual": round(self.rate_actual, 1),
                "busy_ms": round(self.busy_ms, 2),
                "duty": round(self.duty, 3),
                "samples": self.samples,
                "last_t": round(self.last_t, 1),
                "error": self.error,
                "signals": len(self.signals),
                "generation": self.generation,
                "run_id": self.epoch,
                "history": len(self.history),
                "oldest_t": self.history[0][0] if self.history else None,
                "latest_t": self.history[-1][0] if self.history else None,
            }



# --------------------------------------------------------------------------
# 多输入源：SourceInstance / AggregateSource / SourceManager
# --------------------------------------------------------------------------
# 源形式全部在 sources/ 里注册（每个模块一个文件），这里只是引用。
# 新增一种源 = 新建 sources/<kind>.py + register()，不需要改本文件的选择逻辑。
SOURCE_KINDS = tuple(sources.kind_list())


def _source_slug(text: str, fallback: str = "source") -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", str(text or "").strip().lower()).strip("-")
    return (s or fallback)[:24]


def _source_color(index: int) -> str:
    return PALETTE[int(index) % len(PALETTE)]


def debugger_identity(kind: str, connection: Optional[Dict[str, Any]],
                      source_id: str = "") -> str:
    """调试器身份：只由“用哪颗探针 / 哪个端点”决定，与机型、页面无关。

    - OpenOCD：有 USB serial 用 serial（同款多设备也能区分）；没有 serial 时
      退化为 openocd 根目录 + interface + target，保证“同一个调试参数”稳定。
    - 附加 TCL（CH906A 等桥）：host:port。
    - 仿真：本身不是一个硬件调试器，给一个稳定的 sim:<sid>。

    这是分层模型里“调试器”这一层的身份键；``SourceInstance`` 是“机型 ↔ 调试器”
    的绑定，换机型不应改变这个键。
    """
    kind = str(kind or "openocd").lower()
    conn = dict(connection or {})
    if kind == "openocd":
        serial = str(conn.get("serial") or "").strip()
        if serial:
            return "dap:" + serial.lower()
        parts = [str(conn.get(k) or "").strip()
                 for k in ("openocd", "iface", "target")]
        return "ocd:" + "|".join(parts)
    if kind == "attach":
        host = str(conn.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        try:
            port = int(conn.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        return "tcl:%s:%s" % (host, port)
    if kind == "sim":
        return "sim:" + str(source_id or "default")
    return "%s:%s" % (kind, source_id or "")


class SourceInstance:
    """一个输入源实例 = 机型 ↔ 调试器 的**绑定** + 采样集 + 状态。

    分层模型里它不是“一个页面”，也不是“一颗调试器”，而是两者之间的绑定：

      machine   = ``profile_id``（芯片 + 符号表 AXF/SVD + 默认参数）
      debugger  = ``debugger_identity(kind, connection)``（探针/端点，独立于机型）
      params    = ``connection`` / ``launch``（调试参数，挂在绑定上）
      view      = 前端按机型保存（不在这里）

    换机型只改 ``profile_id`` 并重映射 ``signals``；换调试器只改
    ``kind/connection``。两者都不需要新建页面。
    """

    def __init__(self, sid: str, label: str, kind: str = "openocd",
                 profile_id: str = "", rate: float = 100.0,
                 connection: Optional[Dict[str, Any]] = None,
                 color: str = "") -> None:
        self.id = str(sid)
        self.label = str(label or sid)
        self.kind = kind if kind in SOURCE_KINDS else "openocd"
        self.profile_id = str(profile_id or "")
        self.rate = max(0.1, min(300.0, float(rate or 100.0)))
        # 只保留本 kind 认识的连接字段，杂键不落盘（配置按机型隔离的前提）
        self.connection = dict(sources.kind_cls(self.kind).connection.normalize(
            connection, {}))
        self.color = color or ""
        self.profile: Dict[str, Any] = {}
        self.catalog: Dict[str, Any] = {}
        # 绑定的调试器在注册表里的 id（与 profile 解耦；换机型不变）
        self.debugger_id: str = ""
        self.arch = "cw32"
        self.mcu = ""
        self.chip: Optional[Dict[str, Any]] = None
        self.backend: Optional[Source] = None
        self.signals: List[Signal] = []
        # 每机型独立的调试参数（target/iface/arch）：同一颗调试器换绑机型时，
        # 不该把上一个机型的 n32g003.cfg 带到 LKS32-FOC 上。
        self.params_by_machine: Dict[str, Dict[str, Any]] = {}
        self.error = ""
        self.connected = False
        # 关闭的源不参与采样、不写录制；历史仍可回看。
        self.enabled = True
        self.started_at_ms: Optional[float] = None
        self.last_t: Optional[float] = None
        self.rate_actual = 0.0
        self.busy_ms = 0.0
        self.duty = 0.0
        self.next_due = 0.0
        self.last_values: Dict[str, Any] = {}
        self.last_read_at: Optional[float] = None
        self.recovering = False
        # 被拒收的坏读 / 重建会话的次数：给页面看“这里掉过点”
        self.drops = 0
        self.recoveries = 0
        # 每通道最近被接受的 |值|（自适应判据用，防“静默错位”那种日志里看不出来的腐坏）
        self._recent_abs: Dict[str, Deque[float]] = {}
        self._last_raw: Dict[str, Tuple[Any, int]] = {}
        self.suspect = ""
        self._suspect_since = 0.0
        self.last_bad: Dict[str, Any] = {}
        # None=按源类型自动（只对真实调试器启用）；True/False=显式覆盖
        self.filter_suspect: Optional[bool] = None
        self._last_rebuild = 0.0
        self._error_since = 0.0
        self.session = secrets.token_hex(8)
        # 本次成功连接的签名（kind + 机型 + 连接参数）：用于 connect 幂等，
        # 避免页面/脚本重复“连接”时先断开再重开，制造采样空洞。
        self.connect_sig: Any = None
        self.lifecycle = threading.RLock()
        self.worker: Optional["SourceWorker"] = None
        # 自定义源自动启动配置 {cmd, cwd, timeout}（来自 profile.launch 或源自身）
        self.launch: Dict[str, Any] = {}
        self.launch_proc: Optional[subprocess.Popen] = None
        self.launch_log: str = ""
        # 进程所有权：boot=服务启动时自动拉起（断开源不停）；connect=连源时拉起（断开即停）
        self.launch_own: str = ""
        self._rate_t0 = time.monotonic()
        self._rate_n = 0
        self.lock = threading.RLock()

    def _launch_cfg(self) -> Dict[str, Any]:
        """自动启动配置：机型 profile.launch 与源自身 launch 合并，源优先。"""
        cfg: Dict[str, Any] = {}
        prof_launch = (self.profile or {}).get("launch")
        if isinstance(prof_launch, dict):
            cfg.update(prof_launch)
        if isinstance(self.launch, dict) and self.launch:
            cfg.update(self.launch)
        return cfg

    def _panel_url(self) -> str:
        wp = self._launch_cfg().get("web_port")
        if not wp:
            return ""
        host = str((self.connection or {}).get("host") or "127.0.0.1")
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        return "http://%s:%s/" % (host, int(wp))

    def _panel_running(self, fresh: bool = True) -> bool:
        url = self._panel_url()
        if not url:
            return False
        wp = int(self._launch_cfg().get("web_port"))
        host = str((self.connection or {}).get("host") or "127.0.0.1")
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        return tcp_port_open(host, wp, timeout=0.4, fresh=fresh)

    def _service_running(self, fresh: bool = True) -> bool:
        """attach 源：外部 TCL 服务是否已运行（未运行时连接会自动拉起）。"""
        if self.kind != "attach":
            return False
        host = str((self.connection or {}).get("host") or "127.0.0.1")
        port = int((self.connection or {}).get("port") or 0)
        if not port:
            return False
        return tcp_port_open(host, port, timeout=0.4, fresh=fresh)

    def _tcl_endpoint(self) -> str:
        """当前后端的 TCL 端点（openocd 自带 tcl_port；attach 即接入的外部端点）。"""
        cl = getattr(self.backend, "client", None)
        host = getattr(cl, "host", None)
        port = getattr(cl, "port", None)
        if host is None or port is None or not self.connected:
            return ""
        try:
            return "%s:%d" % (host, int(port))
        except (TypeError, ValueError):
            return ""

    def to_workspace(self) -> Dict[str, Any]:
        sigs = []
        for s in self.signals:
            d = s.to_dict()
            # 只存本地信号定义，source/key 由加载时重新生成
            d.pop("source", None)
            d.pop("key", None)
            sigs.append(d)
        return {
            "id": self.id, "label": self.label, "kind": self.kind,
            # schema 3 语义：machine = 机型，debugger = 调试器身份；
            # 保留 profile 字段让旧版本/旧脚本继续可读。
            "profile": self.profile_id, "machine": self.profile_id,
            "debugger": self.debugger_id or debugger_identity(self.kind, self.connection, self.id),
            "rate": self.rate,
            "color": self.color, "connection": dict(self.connection),
            "enabled": bool(self.enabled),
            "filter_suspect": self.filter_suspect,
            "launch": dict(self.launch or {}),
            # 每机型独立的调试参数（target/iface/arch），换绑时按新机型回填
            "params_by_machine": {
                str(k): dict(v) for k, v in (self.params_by_machine or {}).items()
                if isinstance(v, dict)
            },
            "started_at_ms": self.started_at_ms, "signals": sigs,
        }

    def status(self) -> Dict[str, Any]:
        catalog = self.catalog or {}
        dbg = debugger_identity(self.kind, self.connection, self.id)
        return {
            "id": self.id, "label": self.label, "kind": self.kind,
            "profile": self.profile_id,
            # 分层模型：机型 / 调试器 / 绑定三者分开暴露，前端不必再猜。
            "machine": self.profile_id,
            "debugger": dbg,
            "binding": {
                "machine": self.profile_id,
                "debugger": dbg,
                "kind": self.kind,
                "rate": round(float(self.rate or 0), 1),
                "signals": len(self.signals),
            },
            "profile_name": str((self.profile or {}).get("name") or self.profile_id or ""),
            "arch": self.arch, "mcu": self.mcu,
            "chip": self.chip,
            "connected": bool(self.connected and self.backend is not None),
            "enabled": bool(self.enabled),
            "launch": bool(self._launch_cfg()),
            "launch_owned": bool(self.launch_proc and self.launch_proc.poll() is None),
            "panel_url": self._panel_url(),
            "panel_running": self._panel_running(fresh=False),
            # attach 源的外部服务（TCL 桥）是否在线：调试器列表据此显示状态
            "service_running": self._service_running(fresh=False),
            "tcl": self._tcl_endpoint(),
            "rate": round(float(self.rate or 0), 1),
            "rate_actual": round(float(self.rate_actual or 0), 1),
            "busy_ms": round(float(self.busy_ms or 0), 2),
            "duty": round(float(self.duty or 0), 3),
            "error": self.error,
            "recovering": self.recovering,
            "suspect": str(getattr(self, "suspect", "")),
            "filter_suspect": suspect_filter_enabled(self),
            "last_bad": dict(getattr(self, "last_bad", {}) or {}),
            "drops": int(getattr(self, "drops", 0)),
            "recoveries": int(getattr(self, "recoveries", 0)),
            "session": self.session,
            "last_t": (round(self.last_t, 1) if self.last_t is not None else None),
            "started_at_ms": self.started_at_ms,
            "signals": len(self.signals),
            "catalog": {
                "variables": len(catalog.get("variables") or []),
                "peripherals": len(catalog.get("peripherals") or []),
            },
            "color": self.color,
            "connection": dict(self.connection),
            "machine_params": {
                str(k): dict(v) for k, v in (self.params_by_machine or {}).items()
                if isinstance(v, dict)
            },
        }


# 静默腐坏的判据：OpenOCD 有时会“不报错但返回错位的字”（现场症状是
# motor.rpm 突然变成 16777217 / 0x01000001 并持续几十秒）。这类值在日志里
# 没有痕迹，只能按量级判断：
#   - 信号声明了 valid_min/valid_max 就按它来；
#   - 否则用“比该通道近期最大幅值还大 50 倍”且超过 1e6 的绝对下限；
#     正常缓慢增长（计数器）不会被误伤，因为历史最大值同步在涨。
SUSPECT_ABS_FLOOR = 1e6
SUSPECT_RATIO = 50.0
SUSPECT_HISTORY = 200
SUSPECT_MIN_PEAK = 1e3      # 基线至少这么大才拿来比（0 基线不判）
SUSPECT_FREEZE = 2          # 连续 3 次同一个原始值才认为“卡住”
SUSPECT_ABS_HUGE = 1e7      # 没有基线时的绝对兜底（仅对真实调试器启用）


class _SkipStore(Exception):
    """本轮有坏读列：不写 pipeline（fusion 用 null 表达缺帧）。"""


def suspect_filter_enabled(inst: "SourceInstance") -> bool:
    """值级腐坏判据只对“真实调试器/烧录器”源启用。

    这是给 CMSIS-DAP 这类探针的静默错位准备的（现场症状 motor.rpm=16777217）。
    TCL 桥（CH906A）、仿真源的量纲完全不同（µV 就是上千万），套用统计判据只会
    把正常读数判死，所以默认不启用；需要时可以在源上显式打开。
    """
    flag = getattr(inst, "filter_suspect", None)
    if flag is not None:
        return bool(flag)
    try:
        return bool(sources.kind_cls(inst.kind).needs_probe)
    except Exception:
        return False


def suspect_value(inst: "SourceInstance", sig: "Signal", value: Any) -> str:
    """返回非空字符串表示这个读数不可信（原因），空串表示正常。"""
    if value is None:
        return ""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "非数值"
    if not math.isfinite(v):
        return "非有限值"
    lo, hi = getattr(sig, "valid_min", None), getattr(sig, "valid_max", None)
    if lo is not None and v < lo:
        return "低于合法下限 %g" % lo
    if hi is not None and v > hi:
        return "高于合法上限 %g" % hi
    hist = inst._recent_abs.get(sig.key)
    if not hist or len(hist) < 3:
        # 刚连上还没基线：先不判（几毫秒内做量级判断没有依据）
        return ""
    peak = max(hist) if hist else 0.0
    if peak < SUSPECT_MIN_PEAK:
        # 通道一直是 0/很小（比如电机停着）：没有可比基线，只能靠绝对量级兜底。
        # 这类判据只对真实调试器启用，所以放下限是安全的。
        if abs(v) >= SUSPECT_ABS_HUGE:
            return "绝对值异常（%g，基线≈0）" % v
        return ""
    limit = max(SUSPECT_ABS_FLOOR, SUSPECT_RATIO * peak)
    if abs(v) > limit:
        return "量级异常（%g，近期峰值 %g）" % (v, peak)
    return ""


def note_raw(inst: "SourceInstance", sig: "Signal", value: Any) -> None:
    """记录“这个通道连续读到同一个原始值多少次”（坏读的特征是卡住不动）。"""
    last = inst._last_raw.get(sig.key)
    if last is not None and last[0] == value:
        inst._last_raw[sig.key] = (value, last[1] + 1)
    else:
        inst._last_raw[sig.key] = (value, 0)


def remember_value(inst: "SourceInstance", sig: "Signal", value: Any) -> None:
    if value is None:
        return
    try:
        v = abs(float(value))
    except (TypeError, ValueError):
        return
    if not math.isfinite(v):
        return
    hist = inst._recent_abs.get(sig.key)
    if hist is None:
        hist = deque(maxlen=SUSPECT_HISTORY)
        inst._recent_abs[sig.key] = hist
    hist.append(v)


class SourceWorker(threading.Thread):
    """每个输入源一个独立读线程。

    单个调试器内部仍然是“按自己的 rate 串行读”，但不同源之间互不等待：
    慢源/挂起的源只会让自己的 last_values 变旧，融合层不会跟着卡住。
    """

    def __init__(self, manager: "SourceManager", inst: SourceInstance) -> None:
        super().__init__(name="motor-scope-src-%s" % inst.id, daemon=True)
        self.manager = manager
        self.inst = inst
        self._stop_evt = threading.Event()
        self._wake = threading.Event()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _wait(self, seconds: float) -> None:
        """睡到 deadline（可被 wake 提前打断）。

        **绝对 deadline 排程 + 纯 Event.wait，不做末段自旋**。

        为什么不自旋：CPython 里 `while time.monotonic() < deadline: pass`
        每轮都会释放/重抢 GIL，多个源线程同时自旋会把 GIL 抢成瓶颈，
        饿死 HTTP/SSE 线程——实测 4 个自旋线程下，SSE 侧一小段 Python
        工作 p95 从 0.75ms 劣化到 26ms、最大 200ms，页面就变成“1 秒才
        刷新一次”，看起来像丢包。

        为什么不担心精度：调用方用绝对时间排程（`next_due = t0 + period`），
        单轮 `Event.wait` 的 ~0.1ms 过冲不会累积。实测 300 轮 5ms 目标
        实际 1.5001s = 200.0 Hz。

        Windows 上仍需 `timeBeginPeriod(1)`（main 里已调）把定时器粒度
        从 15.6ms 降到 1ms，否则 5ms 的等待会变成 15.6ms。
        """
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self._stop_evt.is_set():
                return
            remain = deadline - time.monotonic()
            if remain <= 0:
                return
            # 一次性等到 deadline；被 wake 唤醒时清标志后继续算剩余时间，
            # 仍按同一个绝对 deadline，不会因为提前唤醒而少睡。
            self._wake.wait(remain)
            if self._wake.is_set():
                self._wake.clear()
                if self._stop_evt.is_set():
                    return
                return

    def run(self) -> None:
        inst = self.inst
        app = self.manager.app
        next_due = 0.0
        failures = 0
        attempts = 0
        drop_times: List[float] = []
        reopen = None
        while not self._stop_evt.is_set():
            if reopen is not None:
                if time.monotonic() < next_due:
                    self._wait(min(0.2, next_due - time.monotonic()))
                    continue
                result = self.manager._try_source_recovery(self, reopen)
                if result == "busy":
                    self._wait(0.05)
                    continue
                if result == "cancelled":
                    # 被手动断开/关闭/换机型取消：放弃这轮重连，线程继续待命
                    # （再次连接会重开 worker，但关闭再启用时也能原地恢复）。
                    reopen = None
                    attempts = 0
                    self._wait(0.2)
                    continue
                if result == "retry":
                    attempts += 1
                    next_due = time.monotonic() + min(30.0, 2.0 ** min(attempts, 5))
                    continue
                reopen = None
                failures = 0
                attempts = 0
                drop_times = []
                next_due = 0.0
            if not inst.connected or inst.backend is None or not getattr(inst, "enabled", True):
                self._wait(0.2)
                continue
            # 兜底：红字挂了很久、期间一次成功读都没有 → 不管错误类型都重建一次。
            # （有些断连表现为普通 OcdError，靠“连续 3 次”永远等不到。）
            with inst.lock:
                stuck_since = getattr(inst, "_error_since", 0.0)
                stuck = bool(inst.error) and stuck_since > 0.0
            if (stuck and time.monotonic() - stuck_since >= 5.0
                    and time.monotonic() - getattr(inst, "_last_rebuild", 0.0) >= 5.0):
                reopen = self.manager._begin_source_recovery(self, inst.backend)
                if reopen is not None:
                    attempts += 1
                    next_due = time.monotonic() + min(30.0, 2.0 ** min(attempts, 5))
                    continue
            signals = list(inst.signals)
            if not signals:
                self._wait(0.2)
                continue
            now = time.monotonic()
            if now < next_due:
                self._wait(min(next_due - now, 0.2))
                continue
            t0 = time.monotonic()
            backend = inst.backend
            check_values = suspect_filter_enabled(inst)
            try:
                values = backend.read(list(signals))
                if len(values) != len(signals):
                    raise RuntimeError("source %s read returned %d/%d" % (
                        inst.id, len(values), len(signals)))
                # 值级检查：静默错位的字按“坏读”处理——留空、计丢点，
                # 不把它当采样点画出来/录进去。
                suspects = []
                stuck_corrupt = False
                cleaned = list(values)
                if check_values:
                    for i, sig in enumerate(signals):
                        note_raw(inst, sig, cleaned[i])
                    for i, sig in enumerate(signals):
                        reason = suspect_value(inst, sig, cleaned[i])
                        if reason:
                            suspects.append((sig, cleaned[i], reason))
                            cleaned[i] = None
                    values = cleaned
                if suspects:
                    # 数据质量事件：这个点留空（历史/录制里不会有坏值），计 drops。
                    # 但它本身不算“源错误”；只有连续 1 秒都这样，才认为探针
                    # 卡在错乱状态并重建会话（手动断开重连能治好，说明有效）。
                    sig, bad, reason = suspects[0]
                    now = time.monotonic()
                    with inst.lock:
                        inst.drops = int(getattr(inst, "drops", 0)) + 1
                        inst.suspect = "%s: %s" % (sig.name, reason)
                        inst.last_bad = {"t": round(t0 - app.sampler.epoch, 1),
                                         "signal": sig.name, "raw": bad,
                                         "reason": reason}
                        if not inst._suspect_since:
                            inst._suspect_since = now
                        # 负载引起的瞬时错位会连续出现很多次；只有持续 10 秒
                        # 才认为探针真的卡住（否则重建反而制造更多断点）。
                        stuck_corrupt = (now - inst._suspect_since >= 10.0
                                         and now - getattr(inst, "_last_rebuild", 0.0) >= 30.0)
                        log_at = getattr(inst, "_suspect_log_at", 0.0)
                        if now - log_at >= 5.0:
                            inst._suspect_log_at = now
                            app.add_log("丢弃可疑读数: %s（%s）%s = %r：%s" % (
                                inst.label, inst.id, sig.name, bad, reason))
                if suspects and check_values and stuck_corrupt:
                    # 读数连续 1 秒都不可信 = 探针卡在错乱状态；重建会话
                    reopen = self.manager._begin_source_recovery(self, backend)
                    if reopen is not None:
                        attempts += 1
                        next_due = time.monotonic() + min(30.0, 2.0 ** min(attempts, 5))
                        continue
                t_ms = (t0 - app.sampler.epoch) * 1000.0
                with inst.lock:
                    if (self._stop_evt.is_set() or backend is not inst.backend
                            or not inst.connected or not inst.enabled):
                        continue
                    if (inst.error or inst.recovering) and not suspects:
                        app.add_log("输入源采样已恢复: %s（%s）" % (inst.label, inst.id))
                    if not suspects:
                        inst._suspect_since = 0.0
                        inst.error = ""
                        inst._error_since = 0.0
                        inst.recovering = False
                        failures = attempts = 0
                    inst.last_read_at = time.monotonic()
                    for sig, val in zip(signals, values):
                        if val is not None:
                            remember_value(inst, sig, val)
                        inst.last_values[sig.key] = val
                    inst._rate_n += 1
                    inst.last_t = t_ms
                    if inst.started_at_ms is None:
                        inst.started_at_ms = inst.last_t
                    if t0 - inst._rate_t0 >= 1.0:
                        measured = inst._rate_n / (t0 - inst._rate_t0)
                        # EMA 平滑：1 秒窗口的原始值会在 19.x/20.x 间跳，
                        # 速率表看起来“一顿一顿”；平滑后仍能跟上真实的降速
                        inst.rate_actual = (measured if not inst.rate_actual
                                            else inst.rate_actual * 0.6 + measured * 0.4)
                        inst._rate_t0 = t0
                        inst._rate_n = 0
                store = getattr(app, "sample_store", None)
                if store is not None:
                    try:
                        last_seq = store.latest_seq(inst.id)
                        seq = max(int(getattr(inst, "_block_seq", 0)), last_seq) + 1
                        inst._block_seq = seq
                        if any(v is None for v in values):
                            # 有列被判定为坏读：这一行不进 pipeline（保持对齐
                            # 由 fusion 的 null 表达），避免 int(None) 报警刷屏
                            raise _SkipStore()
                        store.append(SampleBlock(
                            device=inst.id, seq=seq, t0_ms=t_ms,
                            dt_us=int(1e6 / max(0.1, inst.rate)),
                            signals=[s.key for s in signals],
                            values=[[int(v)] for v in values]))
                    except _SkipStore:
                        pass
                    except Exception as exc:
                        app.add_log("SampleStore 追加失败: %s" % exc)
            except Exception as exc:
                # 断开/切换源时在途 read 拿到的是 socket 已关闭或后端已被替换；
                # 这是收尾，不是故障，不写 inst.error。
                with inst.lock:
                    if (self._stop_evt.is_set() or backend is not inst.backend
                            or not inst.connected or not inst.enabled
                            or getattr(backend, "closed", False)):
                        continue
                    if not inst.error:
                        app.add_log("输入源采样失败: %s（%s）: %s" % (inst.label, inst.id, exc))
                    inst.error = str(exc) or type(exc).__name__
                    inst._error_since = getattr(inst, "_error_since", 0.0) or time.monotonic()
                    inst.last_values.clear()
                    inst.last_read_at = None
                    inst.rate_actual = inst.busy_ms = inst.duty = 0.0
                    inst._rate_n = 0
                    inst._rate_t0 = time.monotonic()
                recoverable = isinstance(exc, (ocd.OcdTransportError, ocd.OcdReadIntegrityError))
                if recoverable:
                    failures += 1
                    drop_times.append(time.monotonic())
                    inst.drops = int(getattr(inst, "drops", 0)) + 1
                else:
                    failures = 0
                # 10 秒内坏读 >=3 次也重建：间歇性错乱会把大部分点都污染掉，
                # 只等“连续 3 次”往往永远等不到。
                while drop_times and time.monotonic() - drop_times[0] > 10.0:
                    drop_times.pop(0)
                # 失败后短暂退避再试：按采样率收窄（3 个周期，20ms~0.4s）。
                # 固定 0.4s 在 200Hz 下等于丢 80 个点，波形表现为“一顿一顿”。
                next_due = time.monotonic() + min(0.4, max(0.02, 3.0 / max(0.1, inst.rate)))
                if (failures >= 3 or len(drop_times) >= 3
                        or isinstance(exc, ocd.OcdTransportError)) and (
                        isinstance(exc, ocd.OcdTransportError)
                        or time.monotonic() - getattr(inst, "_last_rebuild", 0.0) >= 5.0):
                    reopen = self.manager._begin_source_recovery(self, backend)
                    if reopen is not None:
                        next_due = time.monotonic() + min(30.0, 2.0 ** min(attempts, 5))
                continue
            elapsed = time.monotonic() - t0
            period = 1.0 / max(0.1, inst.rate)
            with inst.lock:
                inst.busy_ms = (elapsed * 1000.0 if not inst.busy_ms
                                else inst.busy_ms * 0.8 + elapsed * 1000.0 * 0.2)
                inst.duty = (inst.busy_ms / (period * 1000.0)) if period > 0 else 0.0
            next_due = t0 + period
            if next_due <= time.monotonic():
                next_due = time.monotonic()


class AggregateSource(Source):
    """Sampler 眼中的“一个源”，内部按 source 分派给多个后端。"""

    def __init__(self, manager: "SourceManager") -> None:
        self.manager = manager

    def info(self) -> Dict[str, Any]:
        return {
            "kind": "multi",
            "connected": any(s.connected and s.backend is not None
                             for s in self.manager.sources.values()),
            "sources": self.manager.app._sources_status(),
        }

    def _read_one(self, inst: SourceInstance, signals: Sequence[Signal]) -> List[Any]:
        with inst.lock:
            if inst.backend is None or not inst.connected:
                return [None for _ in signals]
            now = time.monotonic()
            if now < inst.next_due:
                return [None if inst.error else inst.last_values.get(s.key) for s in signals]
            t0 = time.monotonic()
            backend = inst.backend
            try:
                values = backend.read(list(signals))
                if len(values) != len(signals):
                    raise RuntimeError("source %s read returned %d/%d" % (
                        inst.id, len(values), len(signals)))
                inst.error = ""
                for sig, val in zip(signals, values):
                    inst.last_values[sig.key] = val
                inst._rate_n += 1
                inst.last_t = (t0 - self.manager.app.sampler.epoch) * 1000.0
                if inst.started_at_ms is None:
                    inst.started_at_ms = inst.last_t
                if t0 - inst._rate_t0 >= 1.0:
                    inst.rate_actual = inst._rate_n / (t0 - inst._rate_t0)
                    inst._rate_t0 = t0
                    inst._rate_n = 0
            except Exception as exc:
                # 断开/切换源时，在途 read 拿到的是 socket 已关闭（WinError 10038）
                # 或后端已被替换；这是收尾，不是故障，不写 inst.error。
                if (backend is not inst.backend or not inst.connected
                        or getattr(backend, "closed", False)):
                    return [None for _ in signals]
                inst.error = str(exc) or type(exc).__name__
                inst.last_values.clear()
                inst.rate_actual = 0.0
                inst.next_due = now + 0.4
                return [None for _ in signals]
            elapsed = time.monotonic() - t0
            period = 1.0 / max(0.1, inst.rate)
            inst.busy_ms = (elapsed * 1000.0 if not inst.busy_ms
                            else inst.busy_ms * 0.8 + elapsed * 1000.0 * 0.2)
            inst.duty = (inst.busy_ms / (period * 1000.0)) if period > 0 else 0.0
            inst.next_due = now + period
            return [inst.last_values.get(s.key) for s in signals]

    def read(self, signals: Sequence[Signal]) -> List[Any]:
        groups: Dict[str, List[Signal]] = {}
        for sig in signals:
            groups.setdefault(sig.source or "default", []).append(sig)
        out: Dict[str, Any] = {}
        for sid, sigs in groups.items():
            inst = self.manager.sources.get(sid)
            if inst is None or not getattr(inst, "enabled", True):
                for sig in sigs:
                    out[sig.key] = None
                continue
            if getattr(inst, "worker", None) is not None:
                # P3：每源独立 worker 已经按自己的 rate 在后台读；融合层只做
                # 非阻塞快照，慢源/挂起源不会再拖住别的源。
                with inst.lock:
                    # 保留正常低速源的零阶保持；读阻塞超过多个周期时不再伪造新点。
                    fresh = (inst.enabled and inst.connected and not inst.error
                             and inst.last_read_at is not None
                             and time.monotonic() - inst.last_read_at <= max(1.5, 3.0 / inst.rate))
                    for sig in sigs:
                        out[sig.key] = inst.last_values.get(sig.key) if fresh else None
                continue
            # 兼容没有 worker 的调用（旧测试/单源直连）：保持原来的同步读
            vals = self._read_one(inst, sigs)
            for sig, val in zip(sigs, vals):
                out[sig.key] = val
        return [out.get(sig.key) for sig in signals]

    def read_word(self, source_id: str, addr: int) -> int:
        inst = self.manager.sources.get(source_id)
        if inst is None or inst.backend is None:
            raise RuntimeError("源未连接: %s" % source_id)
        return inst.backend.read_word(addr)

    def write(self, source_id: str, addr: int, size: int, value: int) -> None:
        inst = self.manager.sources.get(source_id)
        if inst is None or inst.backend is None:
            raise RuntimeError("源未连接: %s" % source_id)
        inst.backend.write(addr, size, value)

    def close(self) -> None:
        for inst in list(self.manager.sources.values()):
            self.manager.disconnect_source(inst.id, quiet=True)


class SourceManager:
    """多源注册、连接、配置与 workspace 持久化。"""

    def __init__(self, app: "App") -> None:
        self.app = app
        self.lock = threading.RLock()
        self.sources: Dict[str, SourceInstance] = {}
        self.primary_id = ""
        self.fusion_rate = max(1.0, min(300.0, float(app.args.rate or 100.0)))
        self.aggregate = AggregateSource(self)
        self.workspace_path = WORKSPACE_PATH
        # 调试器注册表（硬件探针 / TCL 端点）：与机型解耦的独立一层。
        # 路径跟 workspace 同目录，测试用 isolate_runtime 换 workspace 时自动隔离。
        self.debuggers: Dict[str, Dict[str, Any]] = {}
        self.debuggers_loaded = False
        # MCU 型号库（SVD/外设 JSON + OpenOCD target cfg）：机型只引用型号
        self.mcus: Dict[str, Dict[str, Any]] = {}
        self.mcus_loaded = False
        # 只切视图时（目标机型没有绑定）记住要恢复到 App.profile/catalog 的机型
        self._view_machine = ""
        self._loaded = False

    # ---- MCU 型号库（SVD / 外设 JSON / OpenOCD cfg） ----
    @property
    def mcus_path(self) -> str:
        return os.path.join(os.path.dirname(self.workspace_path), "mcus.json")

    def _load_mcus(self) -> None:
        if self.mcus_loaded:
            return
        self.mcus_loaded = True
        try:
            with open(self.mcus_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            for item in (data.get("mcus") if isinstance(data, dict) else None) or []:
                if isinstance(item, dict) and item.get("id"):
                    self.mcus[str(item["id"])] = dict(item)
        except Exception:
            pass
        # 从现有机型补齐：同一 MCU 型号只留一条（SVD/target 取第一个机型的）
        try:
            metas = profiles.list_profiles(self.app.profiles_root)
        except Exception:
            metas = []
        before = len(self.mcus)
        for meta in metas:
            self._register_profile_mcu(meta, save=False)
        if len(self.mcus) != before:
            self._save_mcus()

    def _register_profile_mcu(self, meta: Dict[str, Any],
                              save: bool = True) -> str:
        mcu = str((meta or {}).get("mcu") or "").strip()
        if not mcu:
            return ""
        # 优先用机型记录的稳定型号 ID（改名不会丢关联）；老机型回退到型号字符串
        mid = str((meta or {}).get("mcu_id") or "").strip() or mcu
        src = (meta or {}).get("source") or {}
        cur = self.mcus.get(mid)
        if cur is None:
            self.mcus[mid] = {
                "id": mid, "mcu": mcu,
                "arch": str(meta.get("arch") or "cw32"),
                "target": str(meta.get("target") or ""),
                "svd": str(src.get("svd") or ""),
                "table": str(src.get("table") or ""),
                "note": str(meta.get("note") or ""),
            }
            if save:
                self._save_mcus()
        return mid

    def _save_mcus(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.mcus_path), exist_ok=True)
            payload = {"schema": 1, "mcus": list(self.mcus.values())}
            tmp = self.mcus_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
                f.write("\n")
            os.replace(tmp, self.mcus_path)
        except Exception as exc:
            try:
                self.app.add_log("保存 MCU 型号库失败: %s" % exc)
            except Exception:
                pass

    def mcus_payload(self) -> Dict[str, Any]:
        self._load_mcus()
        users: Dict[str, List[Dict[str, Any]]] = {}
        try:
            metas = profiles.list_profiles(self.app.profiles_root)
        except Exception:
            metas = []
        for meta in metas:
            # 先按稳定 mcu_id 归属；老机型没有 mcu_id 时回退到型号字符串
            mid = str(meta.get("mcu_id") or "").strip()
            if not mid:
                mid = str(meta.get("mcu") or "").strip()
            if not mid:
                continue
            self._register_profile_mcu(meta, save=False)
            users.setdefault(mid, []).append({
                "profile": meta.get("id"), "name": meta.get("name") or meta.get("id"),
            })
        out = []
        for mid, item in self.mcus.items():
            row = dict(item)
            row["id"] = mid
            row["used_by"] = users.get(mid, [])
            out.append(row)
        out.sort(key=lambda x: (not x["used_by"], x["id"]))
        return {"ok": True, "mcus": out}

    def _mcu_new_id(self, mcu: str) -> str:
        import hashlib
        import time as _time
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(mcu or "mcu")).strip("._-")[:24] or "mcu"
        digest = hashlib.sha1(
            ("%s|%s" % (mcu, _time.time())).encode("utf-8")).hexdigest()[:6]
        mid = "mcu:%s-%s" % (slug, digest)
        n = 2
        base = mid
        while mid in self.mcus:
            mid = "%s-%d" % (base, n)
            n += 1
        return mid

    def save_mcu(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """新增/更新 MCU 型号。

        ``id`` 是稳定主键（创建后不再变），``mcu`` 只是显示/型号名。
        改名只更新显示名，并同步引用它的机型的 ``mcu`` 字段，**不会**动
        机型的 AXF / SVD / target / 连接配置。
        """
        self._load_mcus()
        payload = dict(payload or {})
        old_id = str(payload.get("id") or "").strip()
        old = self.mcus.get(old_id) if old_id else None
        mcu = str(payload.get("mcu") or (old or {}).get("mcu") or "").strip()
        if old is None and mcu:
            # 没有 id 但同名型号已存在：按更新处理，避免建出重复型号
            for k, v in self.mcus.items():
                if str(v.get("mcu") or "").strip().lower() == mcu.lower():
                    old, old_id = v, k
                    break
        if not mcu:
            raise RuntimeError("请填写 MCU 型号")
        # 新建才生成 ID；编辑永远沿用原 ID（否则改名会断开所有机型引用）
        mid = old_id if old is not None else self._mcu_new_id(mcu)
        old_mcu = str((old or {}).get("mcu") or "").strip()

        def _clean(key: str) -> str:
            return str(payload.get(key) or "").strip()

        entry = {
            "id": mid, "mcu": mcu,
            "arch": _clean("arch") or (old or {}).get("arch") or "cw32",
            "target": _clean("target") if "target" in payload
                      else str((old or {}).get("target") or ""),
            "svd": _clean("svd") if "svd" in payload
                   else str((old or {}).get("svd") or ""),
            "table": _clean("table") if "table" in payload
                     else str((old or {}).get("table") or ""),
            "note": _clean("note") if "note" in payload
                    else str((old or {}).get("note") or ""),
        }
        if entry["svd"] and entry["table"]:
            entry["table"] = ""
        self.mcus[mid] = entry
        # 改名：只同步引用该型号的机型显示名 + 补 mcu_id，不动它们别的配置
        if old_mcu and old_mcu != mcu:
            for meta in profiles.list_profiles(self.app.profiles_root):
                same = (str(meta.get("mcu_id") or "") == mid
                        or (not meta.get("mcu_id")
                            and str(meta.get("mcu") or "") == old_mcu))
                if not same:
                    continue
                meta["mcu"] = mcu
                meta["mcu_id"] = mid
                profiles.write_profile(meta, self.app.profiles_root)
            self.app._invalidate_profiles_cache()
            try:
                self.app.add_log("MCU 型号改名: %s → %s（机型引用已同步）"
                                 % (old_mcu, mcu))
            except Exception:
                pass
        elif mcu:
            # 未改名时也把引用补上稳定 ID（老数据迁移）
            for meta in profiles.list_profiles(self.app.profiles_root):
                if str(meta.get("mcu_id") or "") == mid:
                    continue
                if str(meta.get("mcu") or "") != mcu:
                    continue
                meta["mcu_id"] = mid
                profiles.write_profile(meta, self.app.profiles_root)
        self._save_mcus()
        self.app.add_log("MCU 型号已保存: %s（%s）" % (mcu, mid))
        return {"ok": True, "mcu": entry, "mcus": self.mcus_payload()["mcus"]}

    def remove_mcu(self, mcu_id: str) -> Dict[str, Any]:
        self._load_mcus()
        mid = str(mcu_id or "")
        if mid not in self.mcus:
            raise RuntimeError("未知 MCU 型号: %s" % mid)
        row = next((x for x in self.mcus_payload()["mcus"] if x["id"] == mid), None)
        used = (row or {}).get("used_by") or []
        if used:
            raise RuntimeError("仍有机器在用该型号：%s" % ", ".join(
                str(u.get("profile")) for u in used))
        self.mcus.pop(mid, None)
        self._save_mcus()
        return {"ok": True, "mcus": self.mcus_payload()["mcus"]}

    def apply_mcu(self, profile_id: str, mcu_id: str) -> Dict[str, Any]:
        """把型号库里的 SVD/外设 JSON/target cfg 套到某个机型上。"""
        self._load_mcus()
        pid = str(profile_id or "").strip()
        mid = str(mcu_id or "").strip()
        meta = profiles.read_profile(pid, self.app.profiles_root) if pid else None
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        entry = self.mcus.get(mid)
        if entry is None:
            raise RuntimeError("未知 MCU 型号: %s" % (mid or "?"))
        meta["mcu"] = entry.get("mcu") or mid
        meta["mcu_id"] = mid
        meta["arch"] = entry.get("arch") or meta.get("arch") or "cw32"
        if entry.get("target"):
            meta["target"] = entry["target"]
        src = dict(meta.get("source") or {})
        if entry.get("svd"):
            src["svd"] = entry["svd"]
            src["table"] = ""
        elif entry.get("table"):
            src["table"] = entry["table"]
            src["svd"] = ""
        meta["source"] = src
        profiles.write_profile(meta, self.app.profiles_root)
        # 重建符号表可能因为 AXF 暂时不存在（换了电脑/还没编译）失败：
        # 型号属性已经写进 profile，返回 warning 而不是整体失败。
        warning = ""
        res: Dict[str, Any] = {}
        try:
            res = self.app.build_profile(pid)
        except Exception as exc:
            warning = str(exc)
            self.app.add_log("套用 MCU 型号后重建符号失败（型号已保存）: %s" % exc)
        # 绑定该机型的源同步新符号（不是当前激活机型时 build_profile 不刷新它们）
        for inst in self.sources.values():
            if str(inst.profile_id or "") == pid:
                try:
                    self._load_profile_for(inst)
                except Exception:
                    pass
                inst.debugger_id = self._register_binding_debugger(inst)
        self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=True)
        self._broadcast_sources()
        self.app.add_log("机型 %s 已套用 MCU 型号: %s" % (pid, mid))
        out = {"ok": True, "profile": profiles.summary(
            profiles.read_profile(pid, self.app.profiles_root), self.app.profiles_root),
            "mcus": self.mcus_payload()["mcus"], "catalog": res.get("catalog")}
        if warning:
            out["warning"] = warning
        return out

    # ---- 调试器注册表（L3） ----
    @property
    def debuggers_path(self) -> str:
        return os.path.join(os.path.dirname(self.workspace_path), "debuggers.json")

    def _load_debuggers(self) -> None:
        if self.debuggers_loaded:
            return
        self.debuggers_loaded = True
        try:
            with open(self.debuggers_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            items = data.get("debuggers") if isinstance(data, dict) else None
            for item in items or []:
                if isinstance(item, dict) and item.get("id"):
                    self.debuggers[str(item["id"])] = dict(item)
        except Exception:
            pass
        # 从现有绑定补齐（老 workspace 没有 debuggers.json 时自动迁移）
        for inst in self.sources.values():
            self._register_binding_debugger(inst)
        # 清理历史脏数据：target 属于机型，不该留在调试器连接里；
        # 「TCL 源」这类泛化名用绑定机型的名字替换。
        generic = {"tcl 源", "tcl源", "tcl", "自定义源", "custom 源", "custom"}
        changed = False
        for did, item in list(self.debuggers.items()):
            conn = item.get("connection")
            if isinstance(conn, dict) and "target" in conn:
                conn.pop("target", None)
                changed = True
            label = str(item.get("label") or "").strip()
            if label.lower() in generic:
                for inst in self.sources.values():
                    if str(getattr(inst, "debugger_id", "") or "") != did:
                        continue
                    name = str((inst.profile or {}).get("name") or inst.profile_id or "").strip()
                    if name:
                        item["label"] = name + " · 桥"
                        changed = True
                        break
        if changed:
            self._save_debuggers()

    def _save_debuggers(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.debuggers_path), exist_ok=True)
            payload = {"schema": 1, "debuggers": list(self.debuggers.values())}
            tmp = self.debuggers_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
                f.write("\n")
            os.replace(tmp, self.debuggers_path)
        except Exception as exc:
            try:
                self.app.add_log("保存调试器注册表失败: %s" % exc)
            except Exception:
                pass

    def _register_binding_debugger(self, inst: SourceInstance) -> str:
        """把一条绑定的调试器登记进注册表（幂等），返回 debugger_id。"""
        dbg_id = str(getattr(inst, "debugger_id", "") or "") or debugger_identity(
            inst.kind, inst.connection, inst.id)
        inst.debugger_id = dbg_id
        cur = self.debuggers.get(dbg_id)
        if cur is None:
            self.debuggers[dbg_id] = {
                "id": dbg_id,
                "label": str(inst.label or inst.id),
                "kind": str(inst.kind or "openocd"),
                "connection": dict(inst.connection or {}),
                "launch": dict(getattr(inst, "launch", {}) or {}),
            }
            self._save_debuggers()
        return dbg_id

    def debuggers_payload(self) -> Dict[str, Any]:
        """注册表 + 每条调试器的绑定/在线状态（不阻塞：只查已连接状态）。"""
        self._load_debuggers()
        by_dbg: Dict[str, List[Dict[str, Any]]] = {}
        for inst in self.sources.values():
            did = self._register_binding_debugger(inst)
            by_dbg.setdefault(did, []).append({
                "source": inst.id,
                "machine": inst.profile_id,
                "machine_name": str((inst.profile or {}).get("name") or inst.profile_id or ""),
                "connected": bool(inst.connected and inst.backend is not None),
                "error": inst.error,
                "session": inst.session,
            })
        out = []
        for did, meta in self.debuggers.items():
            bound = by_dbg.get(did, [])
            item = dict(meta)
            item["id"] = did
            item["bound"] = bound
            item["connected"] = any(b["connected"] for b in bound)
            item["step"] = debugger_identity(meta.get("kind") or "openocd",
                                             meta.get("connection") or {}, "")
            out.append(item)
        out.sort(key=lambda x: (not x["bound"], not x["connected"], x["label"]))
        return {"ok": True, "debuggers": out}

    def save_debugger(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """新增/更新一颗调试器（硬件探针或 IP/TCL 端点）。"""
        self._load_debuggers()
        payload = dict(payload or {})
        kind = str(payload.get("kind") or "openocd").lower()
        if kind not in SOURCE_KINDS:
            raise RuntimeError("不支持的调试器类型: %s" % kind)
        try:
            conn = sources.kind_cls(kind).connection.normalize(
                payload.get("connection") or {}, {})
        except Exception as exc:
            raise RuntimeError("调试器参数无效: %s" % exc)
        old_id = str(payload.get("id") or "")
        new_id = debugger_identity(kind, conn, "") or old_id
        if old_id and old_id != new_id and old_id in self.debuggers:
            # 身份变了（改 serial/端口）：迁移引用
            self.debuggers.pop(old_id, None)
            for inst in self.sources.values():
                if str(getattr(inst, "debugger_id", "") or "") == old_id:
                    inst.debugger_id = new_id
        item = {
            "id": new_id,
            "label": str(payload.get("label") or (self.debuggers.get(new_id, {}) or {}).get("label")
                         or kind),
            "kind": kind,
            "connection": conn,
            "launch": dict(payload.get("launch") or {}),
        }
        self.debuggers[new_id] = item
        # 引用它的绑定同步参数（已连接的先断开，下次连接生效）
        touched = []
        for inst in self.sources.values():
            if str(getattr(inst, "debugger_id", "") or "") != new_id:
                continue
            changed = (str(inst.kind) != kind) or (dict(inst.connection or {}) != dict(conn))
            if not changed:
                continue
            if inst.connected or getattr(inst, "recovering", False):
                self.disconnect_source(inst.id, quiet=True)
            inst.kind = kind
            inst.connection = dict(conn)
            inst.connect_sig = None
            touched.append(inst.id)
        self._save_debuggers()
        self._save_workspace()
        self._broadcast_sources()
        if touched:
            self.app.add_log("调试器参数已更新: %s（绑定 %s 下次连接生效）"
                             % (new_id, ", ".join(touched)))
        return {"ok": True, "debugger": item,
                "debuggers": self.debuggers_payload()["debuggers"],
                "touched_sources": touched}

    def test_debugger(self, debugger_id: str) -> Dict[str, Any]:
        """探测一颗调试器是否就绪（不建立采样、不占用探针）。"""
        self._load_debuggers()
        did = str(debugger_id or "")
        meta = self.debuggers.get(did)
        if meta is None:
            raise RuntimeError("未知调试器: %s" % did)
        kind = str(meta.get("kind") or "openocd")
        conn = dict(meta.get("connection") or {})
        if kind == "attach":
            host = str(conn.get("host") or "127.0.0.1")
            try:
                port = int(conn.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            ok = bool(port) and tcp_port_open(host, port, timeout=1.0, fresh=True)
            return {"ok": True, "reachable": ok, "kind": kind,
                    "endpoint": "%s:%s" % (host, port or "?")}
        if kind == "sim":
            return {"ok": True, "reachable": True, "kind": kind, "endpoint": "仿真"}
        # openocd：看 USB 枚举里是否有匹配 serial
        serial = str(conn.get("serial") or "").strip().lower()
        try:
            devs = usb_devices.enumerate_devices(include_all=False).get("supported") or []
        except Exception:
            devs = []
        hit = [d for d in devs if not serial or
               str(d.get("serial") or "").strip().lower() == serial]
        return {"ok": True, "reachable": bool(hit), "kind": kind,
                "endpoint": serial or "自动探针",
                "devices": len(hit)}

    def remove_debugger(self, debugger_id: str) -> Dict[str, Any]:
        self._load_debuggers()
        did = str(debugger_id or "")
        if did not in self.debuggers:
            raise RuntimeError("未知调试器: %s" % did)
        bound = [inst.id for inst in self.sources.values()
                 if str(getattr(inst, "debugger_id", "") or "") == did]
        if bound:
            raise RuntimeError("调试器仍被绑定：%s；请先解除机型绑定或删除对应源"
                               % ", ".join(bound))
        self.debuggers.pop(did, None)
        self._save_debuggers()
        return {"ok": True, "debuggers": self.debuggers_payload()["debuggers"]}

    def bind_machine_to_debugger(self, machine_id: str,
                                 debugger_id: str) -> Dict[str, Any]:
        """机型绑定注册表里的调试器（机型不能直接配置调试器参数）。"""
        self._load_debuggers()
        pid = str(machine_id or "").strip()
        did = str(debugger_id or "").strip()
        meta = profiles.read_profile(pid, self.app.profiles_root) if pid else None
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        dbg = self.debuggers.get(did)
        if dbg is None:
            raise RuntimeError("未知调试器: %s" % (did or "?"))
        # 这颗调试器已有的绑定：直接改绑到目标机型（一颗调试器可被多机型指定，
        # 但同一机型只有一条绑定）
        existing = next((x for x in self.sources.values()
                         if str(getattr(x, "debugger_id", "") or "") == did
                         and str(x.profile_id or "") == pid), None)
        if existing is not None:
            return {"ok": True, "reused": True, "source": existing.status(),
                    "sources": [s.status() for s in self.sources.values()]}
        conn = dict(dbg.get("connection") or {})
        kind = str(dbg.get("kind") or "openocd")
        # 机型唯一：目标机型已有绑定 → **就地改造成新调试器**（不留空壳源）
        old = next((x for x in self.sources.values()
                    if str(x.profile_id or "") == pid), None)
        if old is not None:
            if old.connected or getattr(old, "recovering", False):
                self.disconnect_source(old.id, quiet=True)
            old.kind = kind
            old.connection = conn
            old.launch = dict(dbg.get("launch") or {})
            old.debugger_id = did
            # 源的名字跟机型走，不能变成调试器的名字（否则“已选择”里
            # 会出现 WCH-Link 这种不是机型的标题）
            old.label = str(meta.get("name") or pid)
            old.connect_sig = None
            self._assign_profile(old, pid, meta)
            self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=True)
            self._sync_app_primary()
            self._broadcast_sources()
            self.app.add_log("机型 %s 改绑调试器: %s（%s）" % (pid, old.label, did))
            return {"ok": True, "reused": True, "source": old.status(),
                    "sources": [s.status() for s in self.sources.values()]}
        added = self.add_source({
            "label": str(meta.get("name") or pid),
            "kind": kind,
            "profile": pid,
            "rate": float(self.app.args.rate or 100.0),
            "connection": conn,
            "launch": dbg.get("launch") or {},
        })
        new_inst = self.sources.get(str(added["source"]["id"]))
        if new_inst is not None:
            new_inst.debugger_id = did
            self._save_workspace()
        self.app.add_log("机型 %s 绑定调试器: %s（%s）" % (pid, dbg.get("label") or did, did))
        return {"ok": True, "reused": bool(added.get("reused")),
                "source": added.get("source"),
                "sources": [s.status() for s in self.sources.values()]}


    # ---- 初始化 / 迁移 ----
    def initialize(self) -> None:
        try:
            if not self._load_workspace():
                self._migrate_legacy()
            if not self.primary_id or self.primary_id not in self.sources:
                self.primary_id = next(iter(self.sources), "")
            self._load_debuggers()
            # 源的名字跟机型走：历史上“绑定调试器”把源名改成了调试器名
            # （WCH-Link / H7Tool），会让“已选择”标题看起来不是机型。
            try:
                dbg_labels = {str(d.get("label") or "").strip()
                              for d in self.debuggers.values()}
                renamed = False
                for _inst in self.sources.values():
                    name = str((_inst.profile or {}).get("name")
                               or _inst.profile_id or "").strip()
                    raw_label = str(_inst.label or "").strip()
                    if (name and raw_label in dbg_labels
                            and " · " not in raw_label):
                        _inst.label = name
                        renamed = True
                if renamed:
                    self._save_workspace()
            except Exception:
                pass
            self._load_mcus()
            try:
                self.prune_source_refs()
            except Exception as exc:
                self.app.add_log("启动清理失效源引用失败: %s" % exc)
            self._restore_active_machine()
            self._sync_app_primary()
            # 上次停在一个“没有绑定调试器”的机型：恢复视图，但不要把
            # 别的机型的绑定改嫁过来（多源时只切视图）。
            self._apply_view_machine()
            self._apply_signals(self._flat_signals(), self._fusion_rate(),
                                persist=False)
            self._save_workspace()
            self._loaded = True
            self.app.add_log("多源工作区: %d 个输入源（%s）" % (
                len(self.sources), ", ".join(self.sources.keys())))
        except Exception as exc:
            self.app.add_log("初始化多源工作区失败，回退单源: %s" % exc)
            if not self.sources:
                self._migrate_legacy()
            self._loaded = True

    def _restore_active_machine(self) -> None:
        """重启后回到“上次明确选择的机型”，而不是永远停在 workspace 里的第一个源。

        机型切换（``/api/profiles/switch``）只写 ``profiles/index.json``；workspace 的
        ``primary`` 只是最后点过的源。两者不一致时以机型为准：优先把绑定该机型的源
        当成当前源（UI 的“当前源 + 机型”一起恢复）；没有源绑定时，把这个机型装到
        当前源上，避免出现“机型卡是 A、符号表是 B”。
        """
        app = self.app
        try:
            pid = str(profiles.get_active(app.profiles_root) or "")
        except Exception:
            return
        if not pid:
            return
        primary = self.primary()
        if primary is not None and str((primary.profile or {}).get("id")
                                       or primary.profile_id or "") == pid:
            return
        try:
            meta = profiles.read_profile(pid, app.profiles_root)
        except Exception:
            meta = None
        if meta is None:
            return
        same = next((inst for inst in self.sources.values()
                     if str(inst.profile_id or "") == pid), None)
        if same is not None:
            before = self.primary_id
            self.primary_id = same.id
            if before != same.id:
                app.add_log("恢复上次机型: %s（当前源 %s）" % (pid, same.id))
            return
        if len(self.sources) > 1:
            # 多源且目标机型没有绑定：只恢复“机型视图”，不抢占任何调试器。
            self._view_machine = pid
            app.add_log("恢复上次机型视图: %s（不改变现有绑定）" % pid)
            return
        inst = primary
        if inst is None:
            return
        app.add_log("恢复上次机型: %s（应用到当前源 %s）" % (pid, inst.id))
        self._assign_profile(inst, pid, meta)
        self._sync_app_primary()

    def _apply_view_machine(self) -> None:
        """把“只切视图”的机型装到 App 的 profile/catalog 上（不动绑定）。"""
        pid = str(getattr(self, "_view_machine", "") or "")
        if not pid:
            return
        self._view_machine = ""
        app = self.app
        try:
            meta = profiles.read_profile(pid, app.profiles_root)
            cat = profiles.load_catalog(pid, app.profiles_root)
        except Exception:
            return
        if meta is None:
            return
        app._apply_profile_meta(meta)
        app.signals_path = profiles.signals_path(pid, app.profiles_root)
        if cat is not None:
            with app.catalog_lock:
                app.catalog = cat
        app.chip = None
        try:
            profiles.set_active(pid, app.profiles_root)
        except Exception:
            pass

    def _migrate_legacy(self) -> None:
        app = self.app
        meta = dict(app.profile or {})
        catalog = app.catalog or {}
        pid = str(meta.get("id") or "")
        try:
            saved = app.saved_sampler_config() or app.default_config()
        except Exception:
            saved = app.default_config()
        raw = []
        for _item in (saved.get("signals") or []):
            if isinstance(_item, Signal):
                raw.append(_item.to_dict())
            elif isinstance(_item, dict):
                raw.append(_item)
        rate = float(saved.get("rate") or app.sampler.rate or app.args.rate or 100.0)
        label = str(meta.get("name") or pid or "默认输入源")
        # 源类型必须跟机型走：CH906A 是串口电池模拟器，只能走 TCL 桥（attach），
        # 硬编码 openocd 会拿 DAP 探针去读 0x4000_0000 寄存器，永远读不到数据。
        # 机型 profile 里配了 launch / 或 mcu 是桥类设备时按 attach 迁移。
        kind = "openocd"
        launch_cfg = meta.get("launch") if isinstance(meta.get("launch"), dict) else {}
        core = str(meta.get("core") or "").lower()
        if launch_cfg or core in ("sim", "bridge", "tcl"):
            kind = "attach"
        conn = {}
        if kind == "attach":
            lp = launch_cfg.get("cmd") if isinstance(launch_cfg.get("cmd"), list) else []
            port = 0
            for i, tok in enumerate(lp):
                tok_port = ""
                if str(tok) == "--tcl-port" and i + 1 < len(lp):
                    tok_port = str(lp[i + 1])
                elif str(tok).startswith("--tcl-port="):
                    tok_port = str(tok).split("=", 1)[1]
                # "--tcl-port {port}" 是模板占位（实际端口由服务分配），跳过
                if tok_port and not tok_port.startswith("{"):
                    try:
                        port = int(tok_port)
                    except (TypeError, ValueError):
                        pass
            # 没有显式端口就用 CH906A 桥的默认端口（6767），不要用 OpenOCD 的 6666
            conn = {"host": "127.0.0.1", "port": port or 6767}
        inst = SourceInstance("default", label, kind, pid, rate,
                              connection=conn, color=_source_color(0))
        inst.service = self
        inst.profile = meta
        inst.catalog = catalog
        inst.arch = "riscv" if str(meta.get("arch") or "").lower() == "riscv" else "cw32"
        inst.mcu = str(meta.get("mcu") or "")
        inst.signals = self._signals_with_source(raw, inst)
        self.sources[inst.id] = inst
        self.primary_id = inst.id

    def _load_workspace(self) -> bool:
        path = self.workspace_path
        if not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception:
            return False
        if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
            return False
        loaded: Dict[str, SourceInstance] = {}
        for i, raw in enumerate(data.get("sources") or []):
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("id") or "")
            if not sid or sid in loaded:
                continue
            kind = str(raw.get("kind") or "openocd").lower()
            # schema 2 只有 profile；schema 3 写 machine（同义）。两者都读。
            machine_id = str(raw.get("machine") or raw.get("profile") or "")
            inst = SourceInstance(
                sid, str(raw.get("label") or sid), kind,
                machine_id,
                float(raw.get("rate") or 100.0),
                raw.get("connection") if isinstance(raw.get("connection"), dict) else {},
                str(raw.get("color") or _source_color(i)),
            )
            inst.enabled = raw.get("enabled", True) is not False
            if raw.get("filter_suspect") is not None:
                inst.filter_suspect = bool(raw.get("filter_suspect"))
            inst.service = self
            inst.debugger_id = str(raw.get("debugger") or "")
            inst.launch = raw.get("launch") if isinstance(raw.get("launch"), dict) else {}
            inst.params_by_machine = {
                str(k): dict(v) for k, v in (raw.get("params_by_machine") or {}).items()
                if isinstance(v, dict)
            } if isinstance(raw.get("params_by_machine"), dict) else {}
            inst.started_at_ms = (float(raw["started_at_ms"])
                                  if raw.get("started_at_ms") is not None else None)
            self._load_profile_for(inst)
            inst.signals = self._signals_with_source(
                raw.get("signals") if isinstance(raw.get("signals"), list) else [],
                inst)
            self._heal_source_signals(inst)
            loaded[sid] = inst
        if not loaded:
            return False
        # 数据自愈：**1 个机型只能有 1 条绑定**。同一机型出现多条绑定
        # （历史上堆出来的重复）时合并成一条，保留“机型与通道一致”的那条。
        # 注意：同一调试器（serial / TCL 端点）出现在多条绑定里是**合法**的
        # （调试器可被多个机型指定），不做合并；连接时才保证只有一个采样。
        seen_machine: Dict[str, SourceInstance] = {}

        def _owned(x: SourceInstance) -> int:
            names = {str(v.get("name") or v.get("id") or "")
                     for v in (x.catalog or {}).get("variables") or []}
            return sum(1 for sg in (x.signals or []) if str(sg.name) in names)

        for sid in list(loaded):
            inst = loaded[sid]
            mid = str(inst.profile_id or "")
            if not mid:
                continue
            keep = seen_machine.get(mid)
            if keep is None:
                seen_machine[mid] = inst
                continue

            def score(x: SourceInstance):
                # “机型与通道一致”优先：全部通道都属于自己机型的绑定才是
                # 正确归属；混着别的机型通道的（误绑）排后面。
                sigs = x.signals or []
                own = _owned(x)
                all_own = bool(sigs) and own == len(sigs)
                return (all_own, own, getattr(x, "enabled", True), len(sigs))

            if score(inst) > score(keep):
                keep, loser = inst, keep
            else:
                loser = inst
            if len(loser.signals or []) > len(keep.signals or []):
                names = {str(v.get("name") or v.get("id") or "")
                         for v in (keep.catalog or {}).get("variables") or []}
                moved = []
                for sg in loser.signals:
                    if names and str(sg.name) not in names:
                        continue   # 不把别的机型的通道带进保留者
                    d = sg.to_dict()
                    d["source"] = keep.id
                    d["key"] = keep.id + "::" + str(sg.id)
                    try:
                        moved.append(Signal(d))
                    except Exception:
                        continue
                if moved:
                    keep.signals = moved   # 别丢用户选的通道
            # 调试器身份随保留者；机型参数并进 params_by_machine
            for k, v in (getattr(loser, "params_by_machine", None) or {}).items():
                if k != mid:
                    keep.params_by_machine.setdefault(k, v)
            del loaded[loser.id]
            if str(data.get("primary") or "") == loser.id:
                data["primary"] = keep.id
            try:
                self.app.add_log("合并机型 %s 的重复绑定（保留 %s，丢弃 %s）"
                                 % (mid, keep.id, loser.id))
            except Exception:
                pass
        # 数据自愈（2）：历史遗留的泛化「TCL 源」是误建的空壳绑定。
        # 同一端点上已有具名绑定时丢弃泛化那条；只剩它自己时改名为“机型 · TCL”。
        # 说明：一颗调试器被多个**具名**机型绑定是合法的（同时只允许一个采样），
        # 这里只针对看不出归属的泛化标签。
        generic_labels = {"tcl 源", "tcl源", "tcl", "自定义源", "custom 源", "custom"}
        by_endpoint: Dict[Tuple[str, int], List[SourceInstance]] = {}
        for inst in loaded.values():
            if str(inst.kind or "") != "attach":
                continue
            conn = inst.connection or {}
            try:
                port = int(conn.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            if not port:
                continue
            by_endpoint.setdefault(
                (str(conn.get("host") or "127.0.0.1"), port), []).append(inst)
        for key, group in by_endpoint.items():
            named = [x for x in group
                     if str(x.label or "").strip().lower() not in generic_labels]
            generic = [x for x in group if x not in named]
            if named:
                for inst in generic:
                    loaded.pop(inst.id, None)
                    if str(data.get("primary") or "") == inst.id:
                        data["primary"] = named[0].id
                    try:
                        self.app.add_log("移除泛化调试器绑定: %s（%s:%d，保留 %s）"
                                         % (inst.label or inst.id, key[0], key[1],
                                            named[0].label or named[0].id))
                    except Exception:
                        pass
            else:
                for inst in generic:
                    name = str((inst.profile or {}).get("name")
                               or inst.profile_id or "").strip()
                    if name:
                        inst.label = "%s · TCL" % name
        self.sources = loaded
        self.primary_id = str(data.get("primary") or next(iter(loaded), ""))
        try:
            self.fusion_rate = max(1.0, min(300.0, float(
                data.get("fusion_rate") or self.fusion_rate)))
        except (TypeError, ValueError):
            pass
        return True

    def _load_profile_for(self, inst: SourceInstance) -> None:
        app = self.app
        meta: Optional[Dict[str, Any]] = None
        if inst.profile_id:
            try:
                meta = profiles.read_profile(inst.profile_id, app.profiles_root)
            except Exception:
                meta = None
        if meta is None and inst.profile_id and str((app.profile or {}).get("id") or "") == inst.profile_id:
            meta = dict(app.profile or {})
        if meta is not None:
            inst.profile = dict(meta)
            inst.arch = "riscv" if str(meta.get("arch") or "").lower() == "riscv" else "cw32"
            inst.mcu = str(meta.get("mcu") or "")
            try:
                cat = profiles.load_catalog(inst.profile_id, app.profiles_root)
                if cat is None:
                    cat = profiles.build_catalog(meta, app.profiles_root)
                    profiles.save_catalog(inst.profile_id, cat, app.profiles_root)
                inst.catalog = cat or {}
            except Exception as exc:
                inst.error = "加载符号表失败: %s" % exc
                inst.catalog = {}
            # 工作区里的 connection 可能是上一个机型的 target/iface；按当前机型
            # 的存档/默认值校正一次（不改 serial/openocd/tcl_port）。
            self._apply_machine_params(inst, "", inst.profile_id, meta, initial=True)
        elif inst.profile_id == "" and inst.kind in ("sim", "attach", "stream"):
            # 没有 profile 的源允许为空 catalog，由 signals 或动态通道补充
            inst.catalog = inst.catalog or {}
        else:
            inst.error = "找不到机型: %s" % (inst.profile_id or "?")

    def _signals_with_source(self, items: Sequence[Any], inst: SourceInstance) -> List[Signal]:
        variables = {
            str(v.get("name") or v.get("id") or ""): v
            for v in (inst.catalog.get("variables") or [])
            if v.get("name") or v.get("id")
        }
        out: List[Signal] = []
        seen = set()
        for item in items or []:
            if not isinstance(item, dict):
                continue
            local_id = str(item.get("id") or item.get("name") or "")
            if not local_id:
                continue
            base = variables.get(local_id)
            merged = dict(base or {})
            merged.update(item)
            merged["id"] = local_id
            merged["source"] = inst.id
            merged["key"] = inst.id + "::" + local_id
            try:
                sig = Signal(merged)
            except Exception:
                continue
            if sig.key in seen:
                continue
            seen.add(sig.key)
            out.append(sig)
        return out

    def _default_signals(self, inst: SourceInstance,
                         fallback: bool = True) -> List[Signal]:
        """机型的默认信号（只取 catalog.defaults，不自动抓“前 4 个变量”）。

        ``fallback=True`` 时保留旧兼容：defaults 为空就取符号表前 4 个。
        新建/绑定机型时应传 ``fallback=False``——用户选哪些通道属于机型
        ``config.json``，不能在“新增机型/新增源”时凭空出现一批信号。
        """
        cat = inst.catalog or {}
        variables = {str(v.get("name") or v.get("id") or ""): v
                     for v in (cat.get("variables") or [])}
        defaults = list(cat.get("defaults") or [])
        if not defaults and fallback:
            defaults = [str(v.get("name") or v.get("id") or "")
                        for v in (cat.get("variables") or [])[:4]]
        items = []
        for i, name in enumerate(defaults[:8]):
            var = variables.get(name)
            if not var:
                continue
            d = dict(var)
            d["id"] = name
            d["color"] = d.get("color") or _source_color(i)
            items.append(d)
        return self._signals_with_source(items, inst)

    def _has_user_channels(self, inst: SourceInstance) -> bool:
        """这条绑定是否有“用户选择”的通道（而不是新建时的 profile.defaults）。"""
        if not inst.signals:
            return False
        chosen = {str(s.name or s.id or "") for s in inst.signals}
        saved = self._signals_from_machine_config(inst)
        if saved and {str(s.name or s.id or "") for s in saved} & chosen:
            return True
        defaults = {str(s.name or s.id or "")
                    for s in self._default_signals(inst, fallback=False)}
        return bool(chosen - defaults)

    def _heal_source_signals(self, inst: SourceInstance) -> int:
        """丢掉源里“不属于该机型符号表”的陈旧通道。

        历史 bug（``_default_signals`` 前 4 个兜底）会把测试固件的
        ``m_TempertureCof.nCofA / DebugT1`` 之类写进 CH906A 的绑定；这些
        地址在 CH906A 的 SFR 范围外，读出来全是垃圾，还会一直显示在
        “已选择”里。按机型的变量/寄存器名过滤，必要时按机型 config 恢复。
        """
        catalog = inst.catalog or {}
        variables = catalog.get("variables") or []
        if not variables:
            return 0
        names = set()
        for v in variables:
            n = str(v.get("name") or v.get("id") or "")
            if n:
                names.add(n)
        for p in catalog.get("peripherals") or []:
            for r in (p.get("regs") or []):
                n = str(r.get("name") or "")
                if n:
                    names.add("%s.%s" % (p.get("name") or "", n))
                for b in (r.get("bits") or []):
                    bn = str(b.get("name") or "")
                    if bn:
                        names.add("%s.%s.%s" % (p.get("name") or "", n, bn))
        if not names:
            return 0
        keep = [s for s in (inst.signals or []) if str(s.name or "") in names]
        dropped = [s for s in (inst.signals or []) if str(s.name or "") not in names]
        if not dropped:
            return 0
        if not keep:
            keep = self._signals_from_machine_config(inst)
        inst.signals = keep
        try:
            self.app.add_log("清理源 %s 的失效通道 %d 个（不属于机型 %s 的符号表）"
                             % (inst.id, len(dropped), inst.profile_id or "?"))
        except Exception:
            pass
        return len(dropped)

    def _signals_from_machine_config(self, inst: SourceInstance) -> List[Signal]:
        """从 ``profiles/<机型>/config.json`` 读“这个机型选过哪些通道”。

        通道选择是机型资产，不是源创建时的临时默认值：同一机型换一颗调试器、
        或在另一个页面重新建源，都应该恢复这套选择。
        """
        pid = str(inst.profile_id or "")
        if not pid:
            return []
        try:
            saved = profiles.read_config(pid, self.app.profiles_root)
        except Exception:
            return []
        cfg = saved.get("config") if isinstance(saved.get("config"), dict) else {}
        if not isinstance(cfg, dict):
            return []
        rows = cfg.get("rows") if isinstance(cfg.get("rows"), list) else cfg.get("signals")
        if not isinstance(rows, list):
            return []
        variables = {
            str(v.get("name") or v.get("id") or ""): v
            for v in ((inst.catalog or {}).get("variables") or [])
            if v.get("name") or v.get("id")
        }
        # 只认“绑定该机型的源”的行：config.json 里混进来的别的源行不能
        # 在新建源时又被恢复出来（现场表现为新增 LKS32-FOC 源却带 N32G003 变量）。
        allowed_sources = {inst.id}
        for other in self.sources.values():
            if str(other.profile_id or "") == pid:
                allowed_sources.add(other.id)
        items: List[Dict[str, Any]] = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            local = str(row.get("localId") or row.get("name") or row.get("id") or "")
            raw_key = str(row.get("key") or row.get("id") or "")
            row_sid = str(row.get("source") or "")
            if not row_sid and "::" in raw_key:
                row_sid = raw_key.split("::", 1)[0]
            if (row_sid and row_sid not in ("default",)
                    and row_sid in self.sources
                    and row_sid not in allowed_sources):
                # 只拦“明确属于别的机型”的行；已删除源的旧 id 仍按本机型配置恢复
                continue
            if "::" in local:
                local = local.split("::", 1)[1]
            if not local or local in seen:
                continue
            var = variables.get(local)
            if var is None:
                continue
            # 只取参与实时读的行：表/波/支撑；写-only 不进采样列
            if (row.get("table") is False and row.get("plot") is False
                    and not row.get("support")
                    and str(row.get("role") or "") not in ("support",)):
                continue
            merged = dict(var)
            for key in ("color", "scale", "offset", "unit", "step", "axis",
                        "valid_min", "valid_max", "type", "float", "bit"):
                if key in row and row[key] is not None:
                    merged[key] = row[key]
            merged["id"] = local
            merged["name"] = local
            seen.add(local)
            items.append(merged)
            if len(items) >= 64:
                break
        return self._signals_with_source(items, inst)

    # ---- 查询 ----
    def get(self, source_id: str) -> Optional[SourceInstance]:
        return self.sources.get(str(source_id or ""))

    def primary(self) -> Optional[SourceInstance]:
        return self.sources.get(self.primary_id) or next(iter(self.sources.values()), None)

    def source_for_machine(self, machine_id: str) -> Optional[SourceInstance]:
        """返回绑定该机型的源（优先已连接的）。

        分层模型里“机型 ↔ 调试器”是绑定关系；切机型时先找它自己已经绑定的
        调试器，而不是把当前主源改嫁过去——否则 B 机型的源会永远闲着。
        """
        pid = str(machine_id or "")
        if not pid:
            return None
        matches = [inst for inst in self.sources.values()
                   if str(inst.profile_id or "") == pid]
        if not matches:
            return None
        return next((x for x in matches if x.connected and x.backend is not None),
                    matches[0])

    def pick_source_for_machine(self, machine_id: str) -> Tuple[Optional[SourceInstance], bool]:
        """为“切到某机型视图”挑一个绑定。

        返回 ``(inst, auto_bound)``：

        - 机型已有绑定 → 直接用（``auto_bound=False``）；
        - 否则优先挑**空闲调试器**（没有机型）建立新绑定；
        - 没有空闲调试器时，把“当前调试器”绑到目标机型（用户显式切机型 =
          显式建立联系），只改这一个绑定，不碰其它机型的绑定；
        - 一个源都没有时才返回 ``(None, False)``（只切视图）。
        """
        direct = self.source_for_machine(machine_id)
        if direct is not None:
            return direct, False
        sources = list(self.sources.values())
        if not sources:
            return None, False
        idle = [s for s in sources if not str(s.profile_id or "")]
        if idle:
            return (next((x for x in idle if x.connected and x.backend is not None),
                         idle[0]), True)
        primary = self.primary()
        if primary is not None:
            return primary, True
        return sources[0], True

    def _flat_signals(self) -> List[Signal]:
        out: List[Signal] = []
        seen = set()
        for inst in self.sources.values():
            # 关闭的源也保留在列集合里：这样历史列不会重排/丢列；
            # 它的 read 返回 None（不记录新值），旧数据仍可回看。
            for sig in inst.signals:
                if sig.key in seen:
                    continue
                seen.add(sig.key)
                out.append(sig)
        return out

    def _fusion_rate(self) -> float:
        rates = [float(s.rate) for s in self.sources.values()
                 if s.signals and getattr(s, "enabled", True)]
        if rates:
            self.fusion_rate = max(1.0, min(300.0, max(rates)))
        return self.fusion_rate

    def find_signal(self, identifier: str, source: str = "") -> Optional[Signal]:
        ident = str(identifier or "")
        if not ident:
            return None
        src = str(source or "")
        if src:
            return next((s for s in self.sources.get(src, SourceInstance("", "")).signals
                         if s.key == ident or s.id == ident), None)
        for inst in self.sources.values():
            for sig in inst.signals:
                if sig.key == ident:
                    return sig
        for inst in self.sources.values():
            for sig in inst.signals:
                if sig.id == ident:
                    return sig
        return None

    # ---- 应用信号 / 配置 ----
    def _apply_signals(self, signals: Sequence[Signal], fusion_rate: float,
                       persist: bool = True) -> None:
        self.fusion_rate = max(1.0, min(300.0, float(fusion_rate or 100.0)))
        self.app.sampler.set_signals(list(signals), self.fusion_rate)
        any_connected = any(s.connected and s.backend is not None
                            and getattr(s, "enabled", True)
                            for s in self.sources.values())
        if any_connected:
            self.app.sampler.set_source(self.aggregate)
        else:
            # 所有已连接源都关闭：停采样（不写 null 行）；历史仍在缓存里。
            self.app.sampler.set_source(None)
        for inst in self.sources.values():
            worker = getattr(inst, "worker", None)
            if worker is not None:
                worker.wake()
        if persist:
            self._save_workspace()
            self._save_legacy_primary()

    def _save_legacy_primary(self) -> None:
        inst = self.primary()
        if not inst:
            return
        try:
            self.app.profile = dict(inst.profile or self.app.profile or {})
            sigs = [Signal({**s.to_dict(), "source": "", "key": ""})
                    for s in inst.signals]
            self.app.save_sampler_config(sigs, self.fusion_rate)
        except Exception:
            pass

    def _save_workspace(self) -> None:
        # 单源用户仍由 profiles/<id>/sampler.json 恢复，不必生成 workspace；
        # 只有多源或已有 workspace 时才落盘，避免普通单源使用/测试写入 runtime。
        if len(self.sources) <= 1 and not os.path.isfile(self.workspace_path):
            return
        payload = {
            "schema": 2,
            "primary": self.primary_id,
            "fusion_rate": self.fusion_rate,
            "saved_at": time.time(),
            "sources": [inst.to_workspace() for inst in self.sources.values()],
        }
        try:
            os.makedirs(os.path.dirname(self.workspace_path), exist_ok=True)
            tmp = self.workspace_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
                f.write("\n")
            os.replace(tmp, self.workspace_path)
        except Exception as exc:
            self.app.add_log("保存多源工作区失败: %s" % exc)

    def _sync_app_primary(self) -> None:
        inst = self.primary()
        if not inst:
            return
        self.app.profile = dict(inst.profile or {})
        self.app.catalog = inst.catalog or {}
        self.app.arch = inst.arch
        self.app.mcu = inst.mcu
        self.app.chip = inst.chip
        self.app.source = inst.backend if inst.connected else None
        src = (inst.profile or {}).get("source") or {}
        axf = profiles.host_path(str(src.get("axf") or ""))
        if axf:
            self.app.axf = axf
        self.app.header = profiles.host_path(str(src.get("header") or ""))
        # 当前机型跟当前源走：同时写回 index.json，重启后据此恢复机型/当前源
        pid = str((inst.profile or {}).get("id") or inst.profile_id or "")
        if pid:
            self._remember_machine()
            rc = getattr(self.app, "record_cache", None)
            if rc is not None:
                try:
                    rc.set_machine(pid)
                except Exception:
                    pass

    def apply_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raw = payload.get("signals")
        if not isinstance(raw, list):
            raw = []
        # 空采样集保护：新开一个空白页面 / 旧 localStorage / “只看不选”的客户端
        # 不应该把后台正在采的通道清空。以前 signals:[] 会清空所有源，页面一刷新
        # 就可能“采集丢失”。要显式清空必须带 allow_empty:true（API/测试用）。
        if not raw and not payload.get("allow_empty"):
            if any(inst.signals for inst in self.sources.values()):
                return {
                    "ok": True, "unchanged": True, "empty_ignored": True,
                    "attach": bool(payload.get("attach")),
                    "signals": [s.to_dict() for s in self._flat_signals()],
                    "sources": [s.status() for s in self.sources.values()],
                    "fusion_rate": self.fusion_rate,
                }
        source_cfg = payload.get("sources")
        if isinstance(source_cfg, list):
            for item in source_cfg:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "")
                if not sid or sid not in self.sources:
                    continue
                try:
                    self.sources[sid].rate = max(0.1, min(300.0, float(item.get("rate"))))
                except (TypeError, ValueError):
                    pass
        grouped: Dict[str, List[Signal]] = {sid: [] for sid in self.sources}
        flat: List[Signal] = []
        seen = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("source") or "")
            local_id = str(item.get("id") or item.get("name") or "")
            key_raw = str(item.get("key") or "")
            if not sid and "::" in key_raw:
                sid = key_raw.split("::", 1)[0]
            if not sid:
                sid = self.primary_id or next(iter(self.sources), "")
            # 旧存档把单源写成 default::x；多源工作区里源叫 speed/n32g003/...
            # 没有 default 源时按主源解析（与前端 resolveSourceId 一致）。
            if sid == "default" and "default" not in self.sources:
                sid = self.primary_id or next(iter(self.sources), "")
            if sid not in self.sources:
                # 旧页面 / 旧 localStorage 还带着已删除的源：忽略这几行，
                # 不要整份配置 500，否则新页面会一直停在“未知输入源”。
                continue
            if sid != "default" and key_raw.startswith("default::"):
                key_raw = sid + key_raw[len("default"):]
            if not local_id and "::" in key_raw:
                local_id = key_raw.split("::", 1)[1]
            if not local_id:
                continue
            key = key_raw or (sid + "::" + local_id)
            if key in seen:
                continue
            seen.add(key)
            merged = dict(item)
            merged["id"] = local_id
            merged["source"] = sid
            merged["key"] = key
            try:
                sig = Signal(merged)
            except Exception:
                continue
            grouped[sid].append(sig)
            flat.append(sig)
        for sid, sigs in grouped.items():
            # 只更新本次 payload 里真正出现的源；其它源保持原采样集。
            # 否则一个只带 N32G003 行的旧 localStorage / 另一个标签页会把
            # CH906A 等源的信号清空，表现为重启后信号丢光。
            if sigs:
                self.sources[sid].signals = sigs
        # 采样集 = 本次 payload 的信号 + 未被本次 payload 覆盖的源原有信号。
        # payload 完全为空时保持旧语义（清空缺省），供会话配置兜底测试/接口使用。
        if raw:
            flat = []
            seen = set()
            for inst in self.sources.values():
                for sig in inst.signals:
                    if sig.key in seen:
                        continue
                    seen.add(sig.key)
                    flat.append(sig)
        else:
            flat = []
        for inst in self.sources.values():
            worker = getattr(inst, "worker", None)
            if worker is not None:
                worker.wake()
        fusion = payload.get("fusion_rate") or payload.get("rate") or self._fusion_rate()
        fusion = max(1.0, min(300.0, float(fusion)))
        sig_key = (
            tuple((s.key, s.addr, s.size, s.signed, s.width, s.shift,
                   s.is_float, s.scale, s.offset, s.unit, s.color, s.step, s.axis)
                  for s in flat),
            tuple((sid, round(float(inst.rate), 3)) for sid, inst in self.sources.items()),
            round(fusion, 3),
        )
        if sig_key == getattr(self, "_last_apply_sig", None):
            return {
                "ok": True, "unchanged": True,
                "signals": [s.to_dict() for s in flat],
                "sources": [s.status() for s in self.sources.values()],
                "fusion_rate": self.fusion_rate,
            }
        self._last_apply_sig = sig_key
        self._apply_signals(flat, fusion, persist=True)
        rc = getattr(self.app, "record_cache", None)
        if rc is not None:
            # 兜底：会话还没有 profile 快照时，至少存一份“当时的通道清单+速率”，
            # 以后打开历史会话时能按这套固定波形还原列
            try:
                rc.set_config(
                    {"signals": [s.to_dict() for s in flat], "rate": self.fusion_rate},
                    str((self.app.profile or {}).get("id") or ""), only_if_empty=True)
            except Exception:
                pass
        return {
            "ok": True,
            "signals": [s.to_dict() for s in flat],
            "sources": [s.status() for s in self.sources.values()],
            "fusion_rate": self.fusion_rate,
        }

    # ---- 源 CRUD ----
    def add_source(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        label = str(payload.get("label") or payload.get("name") or "").strip()
        kind = str(payload.get("kind") or "openocd").lower()
        if kind not in SOURCE_KINDS:
            raise RuntimeError("不支持的信源类型: %s" % kind)
        kind_cls = sources.kind_cls(kind)
        raw_conn = payload.get("connection") if isinstance(payload.get("connection"), dict) else {}
        machine_id = str(payload.get("profile") or payload.get("profile_id") or "")

        # ---- 绑定规则（docs/architecture-layers.md）----
        # 1 个机型只能绑定 1 个调试器：机型已有绑定时直接复用那条绑定；
        #   给了新的探针/端点身份 = 把该机型改指到新调试器（旧引用释放）。
        # 1 个调试器可以被多个机型指定：同一 serial / TCL 端点允许多条绑定
        #   （各属不同机型）；连接时由 _check_probe_exclusive 保证
        #   “同时只有 1 个采样运行”。
        # 未指定机型的“空闲调试器入口”：同一调试器身份只留一条
        if not machine_id and not payload.get("force_new"):
            ident_keys = ("serial", "host", "port")
            has_ident = any(str(raw_conn.get(k) or "").strip() for k in ident_keys)
            if has_ident:
                for other in self.sources.values():
                    if str(other.profile_id or "") or str(other.kind or "") != kind:
                        continue
                    oconn = other.connection or {}
                    if kind == "attach":
                        try:
                            same = (str(oconn.get("host") or "127.0.0.1")
                                    == str(raw_conn.get("host") or "127.0.0.1")
                                    and int(oconn.get("port") or 0)
                                    == int(raw_conn.get("port") or 0))
                        except (TypeError, ValueError):
                            same = False
                    else:
                        same = bool(str(oconn.get("serial") or "").strip()
                                    and str(oconn.get("serial") or "").strip().lower()
                                    == str(raw_conn.get("serial") or "").strip().lower())
                    if not same:
                        continue
                    other.label = label or other.label
                    try:
                        other.rate = max(0.1, min(300.0, float(
                            payload.get("rate") or other.rate)))
                    except (TypeError, ValueError):
                        pass
                    self.app.add_log("复用空闲调试器绑定: %s（%s）"
                                     % (other.label, other.id))
                    self._save_workspace()
                    self._broadcast_sources()
                    return {"ok": True, "reused": True, "source": other.status(),
                            "sources": [x.status() for x in self.sources.values()],
                            "workspace": self._workspace_summary()}
        if machine_id and not payload.get("force_new"):
            for other in self.sources.values():
                if str(other.profile_id or "") != machine_id:
                    continue
                if str(other.kind or "") != kind:
                    continue
                # 已有绑定：更新显示名/速率；给了新调试器身份就改指过去
                other.label = label or other.label
                try:
                    other.rate = max(0.1, min(300.0, float(
                        payload.get("rate") or other.rate)))
                except (TypeError, ValueError):
                    pass
                try:
                    new_conn = kind_cls.connection.normalize(raw_conn, other.connection)
                except Exception:
                    new_conn = dict(other.connection)
                    new_conn.update(raw_conn)
                identity_keys = ("serial", "host", "port")
                has_identity = any(str(raw_conn.get(k) or "").strip()
                                   for k in identity_keys)
                if has_identity and new_conn != other.connection:
                    if other.connected:
                        self.disconnect_source(other.id, quiet=True)
                    other.connection = new_conn
                    other.connect_sig = None
                    other.params_by_machine.setdefault(machine_id, {})
                    for k in ("target", "iface"):
                        if k in new_conn:
                            other.params_by_machine[machine_id][k] = new_conn[k]
                self.app.add_log("机型 %s 已有绑定，复用: %s（%s）"
                                 % (machine_id, other.label, other.id))
                self._save_workspace()
                self._broadcast_sources()
                return {"ok": True, "reused": True, "source": other.status(),
                        "sources": [x.status() for x in self.sources.values()],
                        "workspace": self._workspace_summary()}
        base = _source_slug(payload.get("id") or label or kind, kind)
        sid = base
        n = 2
        while sid in self.sources:
            sid = "%s-%d" % (base, n)
            n += 1
        inst = SourceInstance(
            sid, label or sid, kind,
            str(payload.get("profile") or payload.get("profile_id") or ""),
            float(payload.get("rate") or self.app.args.rate or 100.0),
            payload.get("connection") if isinstance(payload.get("connection"), dict) else {},
            str(payload.get("color") or _source_color(len(self.sources))),
        )
        inst.service = self
        self._load_profile_for(inst)
        if isinstance(payload.get("launch"), dict):
            inst.launch = dict(payload["launch"])
        self._register_binding_debugger(inst)
        custom = payload.get("signals")
        if isinstance(custom, list) and custom:
            inst.signals = self._signals_with_source(custom, inst)
            if not inst.catalog.get("variables"):
                vars_ = []
                for item in inst.signals:
                    d = item.to_dict()
                    d.pop("source", None)
                    d.pop("key", None)
                    vars_.append(d)
                inst.catalog = {"variables": vars_, "peripherals": [],
                                "defaults": [v.get("id") for v in vars_],
                                "meta": {"mcu": "", "profile": sid}}
        elif not inst.signals:
            if kind == "sim" and not inst.catalog.get("variables"):
                p = self.primary()
                if p is not None:
                    inst.catalog = p.catalog
                    inst.arch = p.arch
                    inst.mcu = p.mcu
            # 通道选择属于机型（profiles/<ID>/config.json）：新源先恢复这套选择；
            # 没有存档时只用 profile.defaults，不再自动抓“符号表前 4 个变量”。
            saved = self._signals_from_machine_config(inst)
            if saved:
                inst.signals = saved
            elif kind == "sim":
                inst.signals = self._default_signals(inst)
            else:
                inst.signals = self._default_signals(inst, fallback=False)
        if not inst.color:
            inst.color = _source_color(len(self.sources))
        self.sources[sid] = inst
        if not self.primary_id:
            self.primary_id = sid
        self._save_workspace()
        self.app.sync_pipeline_from_runtime()
        self._broadcast_sources()
        self.app.add_log("新增输入源: %s（%s）" % (inst.label, sid))
        return {"ok": True, "source": inst.status(),
                "sources": [s.status() for s in self.sources.values()],
                "workspace": self._workspace_summary()}

    def update_source(self, source_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        if payload.get("label") is not None:
            inst.label = str(payload.get("label") or inst.label)
        if payload.get("rate") is not None:
            inst.rate = max(0.1, min(300.0, float(payload["rate"])))
            worker = getattr(inst, "worker", None)
            if worker is not None:
                worker.wake()
        with inst.lifecycle:
            if inst.recovering and (isinstance(payload.get("connection"), dict)
                                    or isinstance(payload.get("launch"), dict)
                                    or (payload.get("enabled") is not None and not payload["enabled"])):
                self._disconnect_instance_locked(inst)
            if isinstance(payload.get("connection"), dict):
                try:
                    kind = sources.kind_cls(inst.kind)
                    new_conn = kind.connection.normalize(
                        payload["connection"], inst.connection)
                except Exception:
                    new_conn = dict(inst.connection)
                    new_conn.update(payload["connection"])
                inst.connection = new_conn
                if inst.profile_id:
                    for key in self.MACHINE_PARAM_KEYS:
                        if key in payload["connection"] and key in new_conn:
                            inst.params_by_machine.setdefault(
                                inst.profile_id, {})[key] = new_conn.get(key, "")
            if payload.get("color"):
                inst.color = str(payload["color"])
            if isinstance(payload.get("launch"), dict):
                inst.launch = dict(payload["launch"])
            if payload.get("filter_suspect") is not None:
                inst.filter_suspect = bool(payload.get("filter_suspect"))
            if payload.get("enabled") is not None:
                with inst.lock:
                    inst.enabled = bool(payload.get("enabled"))
                    if not inst.enabled:
                        inst.last_values.clear()
                        inst.last_read_at = None
        if payload.get("enabled") is not None:
            # 关闭的源立刻停止采样；历史仍可回看，重新打开后从当前时刻续。
            self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=False)
        self._save_workspace()
        self.app.sync_pipeline_from_runtime()
        self._broadcast_sources()
        return {"ok": True, "source": inst.status(),
                "sources": [s.status() for s in self.sources.values()]}

    # ---- 机型 ↔ 调试器 绑定（分层模型里显式的“联系”层） ----
    def find_debugger_source(self, kind: str,
                             connection: Optional[Dict[str, Any]],
                             exclude: str = "") -> Optional[SourceInstance]:
        """按调试器身份找已有绑定（同 serial / 同 TCL 端点）。"""
        want = debugger_identity(kind, connection, "")
        for inst in self.sources.values():
            if exclude and inst.id == exclude:
                continue
            if debugger_identity(inst.kind, inst.connection, inst.id) == want:
                return inst
        return None

    def bind_machine(self, machine_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把机型绑定到一颗调试器（已有源或新建源），不重建页面/不重连。

        payload:
          {source: "<sid>"}                      # 复用已有绑定（只换机型）
          {kind, connection, label, rate}        # 按调试器身份找/建绑定
        """
        pid = str(machine_id or "").strip()
        meta = profiles.read_profile(pid, self.app.profiles_root) if pid else None
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        sid = str(payload.get("source") or payload.get("id") or "")
        inst: Optional[SourceInstance] = None
        created = False
        if sid:
            inst = self.sources.get(sid)
            if inst is None:
                raise RuntimeError("未知输入源: %s" % sid)
        else:
            kind = str(payload.get("kind") or "openocd").lower()
            if kind not in SOURCE_KINDS:
                raise RuntimeError("不支持的信源类型: %s" % kind)
            raw_conn = payload.get("connection") if isinstance(payload.get("connection"), dict) else {}
            conn = sources.kind_cls(kind).connection.normalize(raw_conn, {})
            inst = self.find_debugger_source(kind, conn)
            if inst is None:
                res = self.add_source({
                    "label": payload.get("label") or meta.get("name") or pid,
                    "kind": kind, "profile": pid, "connection": conn,
                    "rate": payload.get("rate") or self.app.args.rate,
                })
                inst = self.sources.get(str(res["source"]["id"]))
                created = True
        if inst is None:
            raise RuntimeError("绑定失败：没有可用的调试器")
        with inst.lifecycle:
            self._assign_profile(inst, pid, meta)
        self.primary_id = inst.id
        self._sync_app_primary()
        self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=True)
        self.app.sync_pipeline_from_runtime()
        self._broadcast_sources()
        self.app.add_log("机型绑定调试器: %s ↔ %s（%s）" % (
            pid, inst.label, inst.id))
        return {"ok": True, "created": created, "source": inst.status(),
                "sources": [s.status() for s in self.sources.values()],
                "profiles": self.app.profiles_payload()}

    def unbind_machine(self, machine_id: str,
                       source_id: str = "") -> Dict[str, Any]:
        """解除机型与调试器的绑定：调试器保留、可再绑别的机型。

        与 ``remove_source`` 不同：这里不删调试器、不关进程，只把机型/符号/采样集
        从绑定上摘掉。要彻底删掉调试器用 ``DELETE /api/sources/<id>``。
        """
        pid = str(machine_id or "").strip()
        sid = str(source_id or "").strip()
        targets = [inst for inst in self.sources.values()
                   if str(inst.profile_id or "") == pid and (not sid or inst.id == sid)]
        if not targets:
            raise RuntimeError("机型 %s 没有绑定可解除" % (pid or "?"))
        for inst in targets:
            with inst.lifecycle:
                inst.profile_id = ""
                inst.profile = {}
                inst.catalog = {}
                inst.mcu = ""
                inst.signals = []
                inst.error = ""
            if self.primary_id == inst.id:
                self.primary_id = next(
                    (x.id for x in self.sources.values() if x is not inst), "")
        self._sync_app_primary()
        self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=True)
        self.app.sync_pipeline_from_runtime()
        self._broadcast_sources()
        self.app.add_log("解除机型绑定: %s（%s）" % (
            pid, ", ".join(x.id for x in targets)))
        return {"ok": True, "unbound": [x.id for x in targets],
                "sources": [s.status() for s in self.sources.values()]}

    def service_control(self, source_id: str,
                         payload: Dict[str, Any]) -> Dict[str, Any]:
        """手动启动/停止该绑定的桥服务（如 CH906A 的 TCL 桥 + 面板）。

        ``action="start"``：按 launch 配置拉起子进程，``own="boot"`` ——
        断开采样源**不**停服务（面板常驻语义，与开机自启一致）；
        ``action="stop"``：强制停止（含 boot 级进程）。
        端口已被外部进程占用时，start 只“接入”不接管，stop 不动外部进程。
        """
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        cfg = inst._launch_cfg()
        if not cfg:
            raise RuntimeError("该绑定没有配置服务（launch）；"
                               "在机型 profile.json 里加 launch 才能在这里开关")
        action = str(payload.get("action") or "").strip().lower()
        host = str((inst.connection or {}).get("host") or "127.0.0.1")
        try:
            port = int((inst.connection or {}).get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if action == "start":
            self._ensure_launch(inst, host, port, own="boot")
            self.app.add_log("手动启动服务: %s（%s）" % (inst.label, inst.id))
        elif action == "stop":
            self._stop_launch(inst, force=True)
            self.app.add_log("手动停止服务: %s（%s）" % (inst.label, inst.id))
        else:
            raise RuntimeError("action 必须是 start 或 stop")
        self._broadcast_sources()
        return {"ok": True, "action": action, "source": inst.status(),
                "sources": [s.status() for s in self.sources.values()]}

    def apply_debug_params(self, source_id: str,
                           payload: Dict[str, Any]) -> Dict[str, Any]:
        """只改调试参数（探针/端点/launch/速率），不动机型符号。

        传输参数变了且源正在连接：默认重连一次让参数生效；``reconnect:false``
        时只落盘并返回 ``reconnect_required``，由页面显示“待重连”。
        """
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        kind = sources.kind_cls(inst.kind)
        changed = False
        with inst.lifecycle:
            if isinstance(payload.get("connection"), dict):
                new_conn = kind.connection.normalize(payload["connection"], inst.connection)
                changed = new_conn != inst.connection
                inst.connection = new_conn
                # 用户在“当前源连接”里改的机型级参数，记到该机型名下，
                # 下次换走再换回来仍然生效。
                if inst.profile_id:
                    for key in self.MACHINE_PARAM_KEYS:
                        if key in payload["connection"] and key in new_conn:
                            inst.params_by_machine.setdefault(
                                inst.profile_id, {})[key] = new_conn.get(key, "")
            if isinstance(payload.get("launch"), dict):
                inst.launch = dict(payload["launch"])
                changed = True
            if payload.get("rate") is not None:
                inst.rate = max(0.1, min(300.0, float(payload["rate"])))
        if payload.get("label") is not None:
            inst.label = str(payload.get("label") or inst.label)
        want_reconnect = payload.get("reconnect")
        if want_reconnect is None:
            want_reconnect = True
        reconnected = False
        if changed and inst.connected and inst.backend is not None and want_reconnect:
            # 直接 force 重连，不先走 disconnect_source()（后者在单源时会停掉
            # Sampler/Recorder 并 finish 录制缓存，把一次录制切成两段）。
            self.connect_source(inst.id, {"mode": inst.kind, "force": True})
            reconnected = bool(inst.connected)
        if payload.get("rate") is not None or changed:
            worker = getattr(inst, "worker", None)
            if worker is not None:
                worker.wake()
        self._save_workspace()
        self.app.sync_pipeline_from_runtime()
        self._broadcast_sources()
        return {"ok": True, "source": inst.status(), "changed": changed,
                "reconnected": reconnected,
                "reconnect_required": bool(changed and inst.connected and not reconnected),
                "sources": [s.status() for s in self.sources.values()]}

    def _broadcast_sources(self) -> None:
        """源列表/状态变化推给所有页面（SSE type=sources），别的标签页立即同步。"""
        try:
            self.app.hub.publish({
                "type": "sources",
                "primary": self.primary_id,
                "sources": [s.status() for s in self.sources.values()],
            })
        except Exception:
            pass

    def remove_source(self, source_id: str) -> Dict[str, Any]:
        sid = str(source_id or "")
        inst = self.sources.get(sid)
        if inst is None:
            raise RuntimeError("未知输入源: %s" % sid)
        self.disconnect_source(sid, quiet=True)
        del self.sources[sid]
        if self.primary_id == sid:
            self.primary_id = next(iter(self.sources), "")
        self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=True)
        self._sync_app_primary()
        self.app.sync_pipeline_from_runtime()
        try:
            self.app.prune_source_refs(sid)
        except Exception as exc:
            self.app.add_log("清理被删源的通道引用失败: %s" % exc)
        self._broadcast_sources()
        self.app.add_log("移除输入源: %s（%s）" % (inst.label, sid))
        return {"ok": True, "sources": [s.status() for s in self.sources.values()]}

    def _remap_signals_by_name(self, inst: SourceInstance,
                               previous: Sequence[Signal]) -> List[Signal]:
        """把旧机型的采样集按**通道名**映射到新符号表。

        换机型 / 换 AXF 时地址整体变了，但“用户看的是哪些变量”不应该丢。
        映射成功的通道保留颜色/缩放/单位/坐标轴，地址/宽度/类型换成新符号表的；
        新表里找不到的名字丢弃（由调用方决定要不要用 defaults 兜底）。

        这样即使不重连调试器，采样集也能立刻切到新固件的正确地址。
        """
        if not previous or not (inst.catalog or {}):
            return []
        variables: Dict[str, Dict[str, Any]] = {}
        for var in (inst.catalog.get("variables") or []):
            if not isinstance(var, dict):
                continue
            name = str(var.get("name") or var.get("id") or "")
            if name:
                variables[name] = var
        if not variables:
            return []
        out: List[Signal] = []
        for old in previous:
            var = variables.get(str(old.name or "")) or variables.get(str(old.id or ""))
            if var is None:
                continue
            data = old.to_dict()
            # 符号表是地址/类型/位域的权威；展示层设置（颜色/缩放/单位/轴）沿用。
            for key in ("addr", "size", "signed", "type", "float"):
                if key in var:
                    data[key] = var[key]
            data["bit"] = var.get("bit") or None
            data["id"] = str(var.get("name") or var.get("id") or old.id)
            data["name"] = data["id"]
            data["source"] = inst.id
            data["key"] = inst.id + "::" + data["id"]
            if not data.get("color"):
                data["color"] = old.color
            try:
                out.append(Signal(data))
            except Exception:
                continue
        return out

    MACHINE_PARAM_KEYS = ("target", "iface", "arch")

    def _machine_param_defaults(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """机型自己声明的调试参数默认值（profile.json 的 target/interface）。"""
        meta = dict(meta or {})
        target = profiles.resolve_target(str(meta.get("target") or ""), HERE)
        return {
            "target": target,
            "iface": str(meta.get("interface") or ""),
            "arch": "riscv" if str(meta.get("arch") or "").lower() == "riscv" else "cw32",
        }

    def _target_belongs_to_other_machine(self, target: str, pid: str) -> bool:
        """这个 target cfg 是否明显是别的机型的默认值。

        用于加载旧 workspace 时纠正“LKS32-FOC 的源却带着 n32g003.cfg”这类
        历史数据；用户自己填的、不在任何机型默认值里的 target 不会被覆盖。
        """
        raw = str(target or "").strip()
        if not raw:
            return False
        base = os.path.basename(raw.replace("\\", "/")).lower()
        if not base:
            return False
        try:
            metas = profiles.list_profiles(self.app.profiles_root)
        except Exception:
            metas = []
        for meta in metas:
            other = str(meta.get("id") or "")
            if not other or other == pid:
                continue
            cand = profiles.resolve_target(str(meta.get("target") or ""), HERE)
            if cand and os.path.basename(cand.replace("\\", "/")).lower() == base:
                return True
        return False

    def _apply_machine_params(self, inst: SourceInstance, old_pid: str,
                              new_pid: str, meta: Dict[str, Any],
                              initial: bool = False) -> None:
        """换机型时切换这台调试器的**机型级**调试参数。

        一颗调试器可能先后服务两个机型；target/iface 属于“机型 ↔ 调试器”
        的绑定，不属于调试器本身。这里把旧机型的当前值存进
        ``params_by_machine[旧机型]``，再按新机型自己的存档/默认值回填，
        避免 LKS32-FOC 的 target 菜单里一直显示 N32G003 的 n32g003.cfg。

        serial/openocd/tcl_port 是调试器级参数，保持不动。
        ``initial=True`` 用于加载 workspace：用户显式填过的自定义 target 保留，
        只有“明显属于别的机型”的历史值才纠正。
        """
        if not new_pid or not getattr(inst, "kind", ""):
            return
        try:
            fields = set(sources.kind_cls(
                str(getattr(inst, "kind", "") or "openocd")).connection.fields)
        except Exception:
            return
        if not (fields & set(self.MACHINE_PARAM_KEYS)):
            return
        if old_pid and old_pid != new_pid:
            saved_old = {k: inst.connection.get(k, "")
                         for k in self.MACHINE_PARAM_KEYS if k in fields}
            if any(str(v or "").strip() for v in saved_old.values()):
                inst.params_by_machine[old_pid] = saved_old
        saved = inst.params_by_machine.get(new_pid) or {}
        defaults = self._machine_param_defaults(meta)
        changed = False
        for key in self.MACHINE_PARAM_KEYS:
            if key not in fields:
                continue
            value = saved.get(key)
            if value is None:
                current = inst.connection.get(key, "")
                if initial and str(current or "").strip():
                    # 旧 workspace：自定义 target 保留；只有明显属于别的机型才纠正
                    if key == "target" and self._target_belongs_to_other_machine(
                            str(current), new_pid):
                        value = defaults.get(key, "")
                    elif key == "arch":
                        value = defaults.get(key, current)
                    else:
                        value = current
                else:
                    value = defaults.get(key, current)
            if str(inst.connection.get(key) or "") != str(value or ""):
                inst.connection[key] = value
                changed = True
        if changed:
            # 旧会话仍是旧 target 起的；下次连接用新参数。不要让 connect 幂等
            # 命中旧签名而继续用旧 cfg。
            inst.connect_sig = None

    def _assign_profile(self, inst: SourceInstance, profile_id: str,
                        meta: Optional[Dict[str, Any]] = None) -> None:
        """把一个机型装到某个源上（不动连接状态、不落盘）。"""
        pid = str(profile_id or "")
        if meta is None:
            meta = profiles.read_profile(pid, self.app.profiles_root)
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        same_profile = bool(inst.profile_id) and inst.profile_id == pid
        old_pid = str(inst.profile_id or "")
        previous = list(inst.signals or [])
        inst.profile_id = pid
        inst.profile = dict(meta)
        inst.arch = "riscv" if str(meta.get("arch") or "").lower() == "riscv" else "cw32"
        inst.mcu = str(meta.get("mcu") or "")
        self._apply_machine_params(inst, old_pid, pid, meta)
        try:
            cat = profiles.load_catalog(pid, self.app.profiles_root)
            if cat is None:
                cat = profiles.build_catalog(meta, self.app.profiles_root)
                profiles.save_catalog(pid, cat, self.app.profiles_root)
            inst.catalog = cat or {}
        except Exception as exc:
            inst.catalog = {}
            inst.error = "加载符号表失败: %s" % exc
        # 通道选择属于机型：
        #   - 同机型（刷新/重复点同一张卡/换 AXF）：保留旧通道并按名字换地址；
        #   - 换机型：只恢复目标机型 config.json / profile.defaults，**不**把上一个
        #     机型的同名通道带过来（否则 lks07x_Project 会凭空出现 LKS32-FOC 的信号）。
        if same_profile:
            remapped = self._remap_signals_by_name(inst, previous)
            if remapped:
                inst.signals = remapped
            elif previous:
                names = {str(v.get("name") or v.get("id") or "")
                         for v in (inst.catalog or {}).get("variables") or []}
                kept = [s for s in previous if not names or s.name in names]
                inst.signals = (kept or self._signals_from_machine_config(inst)
                                or self._default_signals(inst, fallback=False))
            else:
                inst.signals = (self._signals_from_machine_config(inst)
                                or self._default_signals(inst, fallback=False))
        else:
            inst.signals = (self._signals_from_machine_config(inst)
                            or self._default_signals(inst, fallback=False))

    def switch_profile(self, source_id: str, profile_id: str,
                       reconnect: bool = False) -> Dict[str, Any]:
        """把这颗调试器切到另一个机型（机型唯一性：与占用方交换）。

        规则（docs/architecture-layers.md）：
        - 1 个机型只能绑定 1 个调试器：目标机型已绑在别的调试器上时，
          两个绑定**交换机型**（两颗调试器都有归属，机型也各自有绑定），
          而不是把对方的机型抢走留空；
        - 默认**不断开**：只换符号表并把采样集按名字重映射到新地址；
          显式 ``reconnect=True``（换另一块目标板）才重建会话。
        """
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        new_pid = str(profile_id or "")
        meta = profiles.read_profile(new_pid, self.app.profiles_root)
        if meta is None:
            raise RuntimeError("未知机型: %s" % (profile_id or "?"))
        was_connected = bool(inst.connected and inst.backend is not None)
        if reconnect and was_connected:
            self.disconnect_source(inst.id, quiet=True)
        old_pid = str(inst.profile_id or "")
        # 机型唯一性：目标机型在别的调试器上 → 交换（对方拿走旧机型）
        swapped = None
        other = next((x for x in self.sources.values()
                      if x is not inst and str(x.profile_id or "") == new_pid), None)
        if other is not None and old_pid:
            other_meta = profiles.read_profile(old_pid, self.app.profiles_root)
            if other_meta is not None:
                if other.connected:
                    self.disconnect_source(other.id, quiet=True)
                self._assign_profile(other, old_pid, other_meta)
                swapped = other.id
        self._assign_profile(inst, new_pid, meta)
        if inst.id == self.primary_id:
            self._sync_app_primary()
        self._apply_signals(self._flat_signals(), self._fusion_rate(), persist=True)
        self.app.sync_pipeline_from_runtime()
        self._broadcast_sources()
        return {"ok": True, "source": inst.status(),
                "was_connected": was_connected,
                "still_connected": bool(inst.connected and inst.backend is not None),
                "swapped_with": swapped,
                "sources": [s.status() for s in self.sources.values()]}

    def set_primary(self, source_id: str) -> Dict[str, Any]:
        """把某个源设为“当前源”：机型卡/符号表/配置落盘都以它为当前机型。"""
        sid = str(source_id or "")
        inst = self.sources.get(sid)
        if inst is None:
            raise RuntimeError("未知输入源: %s" % sid)
        if self.primary_id != sid:
            self.primary_id = sid
            self._sync_app_primary()
            self._save_workspace()
            self.app.add_log("切换当前源: %s（%s）" % (inst.label, sid))
        self._remember_machine()
        return {"ok": True, "primary": self.primary_id,
                "profiles": self.app.profiles_payload(),
                "sources": [s.status() for s in self.sources.values()]}

    def _remember_machine(self) -> None:
        """把当前机型写进 profiles/index.json（重启后按它恢复机型/当前源）。"""
        inst = self.primary()
        pid = str((inst.profile or {}).get("id") or inst.profile_id or "") if inst else ""
        if not pid:
            return
        try:
            if str(profiles.get_active(self.app.profiles_root) or "") != pid:
                profiles.set_active(pid, self.app.profiles_root)
        except Exception:
            pass

    # ---- 连接 ----
    def _begin_source_recovery(self, worker: SourceWorker, src: Source) -> Any:
        inst = worker.inst
        if not inst.lifecycle.acquire(blocking=False):
            return None
        try:
            if (worker._stop_evt.is_set() or inst.worker is not worker
                    or inst.backend is not src or not inst.enabled):
                return None
            if isinstance(src, OpenOcdSource) and not src.riscv and src.proc.serial:
                # 使用真正成功的后端和序列号；不做 v1/v2 回退、不自动选择其他探针。
                # 端口只在用户显式钉死 tcl_port 时复用，否则让新进程自己挑空闲端口，
                # 免得旧进程刚退出、端口还在 TIME_WAIT 里导致一直重连不上。
                pinned = int((inst.connection or {}).get("tcl_port") or 0)
                reopen = lambda: self._restart_openocd(src, pinned or 0)
            elif isinstance(src, AttachedSource):
                reopen = lambda: self._attach_session(inst, {})
            else:
                # 不知道物理探针身份，或重新初始化会 halt（RISC-V）：只离线，不自动接管。
                reopen = None
            inst._last_rebuild = time.monotonic()
            with inst.lock:
                inst.recovering = reopen is not None
                inst.connected = False
                inst.backend = None
                inst.session = secrets.token_hex(8)
                if self.app.source is src:
                    self.app.source = None
            try:
                src.close()
            except Exception as exc:
                self.app.add_log("回收故障会话失败: %s: %s" % (inst.id, exc))
            self.app.add_log("输入源%s: %s（%s）" % (
                "等待自动重连" if reopen else "离线，请手动连接", inst.label, inst.id))
            self._broadcast_sources()
            return reopen
        finally:
            inst.lifecycle.release()

    def _try_source_recovery(self, worker: SourceWorker, reopen: Any) -> str:
        inst = worker.inst
        # 重建会话可能很慢（起 openocd / 重新打开串口），不能握着 lifecycle：
        # 否则用户点“断开”会卡住 HTTP 线程。只在状态迁移时短暂加锁。
        with inst.lifecycle:
            if (worker._stop_evt.is_set() or inst.worker is not worker
                    or not inst.recovering or not inst.enabled):
                return "cancelled"
            token = inst.session
        try:
            src = reopen()
        except Exception as exc:
            with inst.lifecycle:
                if inst.session != token:
                    return "cancelled"
                inst.error = str(exc) or type(exc).__name__
            self.app.add_log("输入源自动重连未成功: %s（%s）: %s" % (inst.label, inst.id, exc))
            return "retry"
        with inst.lifecycle:
            if (inst.session != token or not inst.recovering or not inst.enabled
                    or worker._stop_evt.is_set()):
                # 期间被手动断开/关闭/换机型：新会话立刻回收，不接管
                try:
                    src.close()
                except Exception:
                    pass
                return "cancelled"
            with inst.lock:
                inst.backend = src
                inst.connected = True
                inst.error = ""
                inst._error_since = 0.0
                inst._last_rebuild = time.monotonic()
                inst.recoveries = int(getattr(inst, "recoveries", 0)) + 1
                inst.last_values.clear()
                inst.last_read_at = None
                inst.rate_actual = inst.busy_ms = inst.duty = 0.0
                inst._rate_n = 0
                inst._rate_t0 = time.monotonic()
                if inst.id == self.primary_id:
                    self.app.source = src
            self._broadcast_sources()
            # 首个可信采样才解除 recovering；不重启融合、录制或历史会话。
            return "opened"

    def _restart_openocd(self, old: OpenOcdSource, port: int = 0) -> OpenOcdSource:
        """按原探针序列号重建 OpenOCD 会话；遇适配器报错时允许同探针 v1/v2 后端兜底。

        严格钉死 ``old.proc.serial``（绝不放宽到空 serial 或换别的探针），但在
        CMSIS-DAPv2 端点卡死报 ``CMD_INFO failed`` 时，会像首次连接一样尝试
        ``cmsis-dap.cfg`` ↔ ``cmsis-dap-v1.cfg`` 与序列号大小写变体。
        """
        p = old.proc
        ifaces = [p.paths.iface] + _cmsis_dap_iface_alternates(p.paths.iface)
        serials = _serial_case_variants(p.serial)
        proc = None
        client = None
        last_exc: Optional[BaseException] = None
        for iface_idx, cand_iface in enumerate(ifaces):
            for serial_idx, cand_serial in enumerate(serials):
                cand_paths = ocd.OcdPaths(
                    p.paths.exe, p.paths.scripts, cand_iface, p.paths.target)
                cand = ocd.OcdProcess(
                    cand_paths, port=port, serial=cand_serial, verbose=p.verbose)
                try:
                    cand_client = cand.start(require_cpuid=True)
                except Exception as exc:
                    cand.stop()
                    last_exc = exc
                    if not _is_adapter_retryable(exc):
                        raise
                    continue
                proc, client = cand, cand_client
                if iface_idx or serial_idx:
                    try:
                        self.app.add_log(
                            "自动重连切换 CMSIS-DAP 后端：%s · S/N %s"
                            % (os.path.basename(cand_iface), cand_serial))
                    except Exception:
                        pass
                break
            if proc is not None:
                break
        if proc is None or client is None:
            raise (last_exc or ocd.OcdError("自动重连 OpenOCD 失败"))
        src = OpenOcdSource(proc, client)
        src.cpuid = old.cpuid
        src.max_gap, src.max_words = old.max_gap, old.max_words
        src.region_cost, src.word_cost = old.region_cost, old.word_cost
        src.calibrated = old.calibrated
        return src

    def _start_worker(self, inst: SourceInstance) -> None:
        self._stop_worker(inst)
        if not inst.connected or inst.backend is None:
            return
        worker = SourceWorker(self, inst)
        inst.worker = worker
        worker.start()

    def _stop_worker(self, inst: SourceInstance) -> None:
        worker = getattr(inst, "worker", None)
        if worker is None:
            return
        worker.stop()
        worker.join(timeout=1.0)
        # 读卡死时 join 会超时：先保留 worker 引用，让 AggregateSource 继续走
        # 非阻塞快照；等后端关闭后 worker 自己退出，下次连接再清掉。
        if not worker.is_alive():
            inst.worker = None

    def _disconnect_instance(self, inst: SourceInstance) -> None:
        with inst.lifecycle:
            self._disconnect_instance_locked(inst)

    def _disconnect_instance_locked(self, inst: SourceInstance) -> None:
        # 先停读线程，再关后端，避免 worker 在 close 期间读旧 socket
        self._stop_worker(inst)
        with inst.lock:
            src, inst.backend = inst.backend, None
            inst.connected = False
            inst.recovering = False
            inst.connect_sig = None
            inst.session = secrets.token_hex(8)
            inst.error = ""
            inst.next_due = 0.0
            inst.last_values.clear()
            inst.last_read_at = None
            inst.last_t = None
            inst.rate_actual = inst.busy_ms = inst.duty = 0.0
            inst._rate_n = 0
            inst._rate_t0 = time.monotonic()
        if src is not None:
            try:
                src.close()
            except Exception as exc:
                self.app.add_log("关闭源 %s 失败: %s" % (inst.id, exc))
        # 只有服务自己拉起的子进程才停；用户外部启动的（端口已开）不动
        self._stop_launch(inst)
        # close() 期间在途 read 可能把 socket 关闭错误写进 error；断开后清掉，
        # 避免源卡片一直显示“错误: [WinError 10038]...”
        inst.error = ""
        if self.app.source is not None and self.app.source is src:
            self.app.source = None

    @staticmethod
    def _port_open(host: str, port: int, timeout: float = 0.6,
                   fresh: bool = True) -> bool:
        return tcp_port_open(host, port, timeout, fresh=fresh)

    def _ensure_launch(self, inst: SourceInstance, host: str, port: int,
                       own: str = "connect") -> None:
        """attach 前按需启动自定义源服务（如 CH906A TCL 桥）。

        端口已开放 = 外部已有人启动（用户自己的窗口），直接接入、不接管进程；
        否则按 launch 配置拉起子进程并等端口就绪。断开源时由 _stop_launch 停掉。
        """
        cfg = inst._launch_cfg()
        if not cfg:
            return
        host = str(host or "127.0.0.1")
        port = int(port or 0)
        # 就绪探测端口：优先 TCL 端口；源没配 connection.port 时退回 web_port
        wait_port = port or int(cfg.get("web_port") or 0)
        if not wait_port:
            raise RuntimeError("launch 需要 connection.port 或 launch.web_port 之一")
        if port and self._port_open(host, port):
            self.app.add_log("自定义源服务已在 %s:%s 运行，直接接入: %s"
                             % (host, port, inst.label))
            return
        raw_cmd = cfg.get("cmd")
        if isinstance(raw_cmd, str):
            import shlex
            raw_cmd = shlex.split(raw_cmd)
        if not isinstance(raw_cmd, list) or not raw_cmd:
            raise RuntimeError("launch.cmd 配置无效: %r" % (cfg.get("cmd"),))
        exe = self._launch_python(cfg)
        cmd = [str(x)
               .replace("{python}", exe)
               .replace("{host}", host)
               .replace("{port}", str(port))
               for x in raw_cmd]
        # 子进程 stdout 是文件：不 -u 的话启动日志要等缓冲写满才落地，
        # 拉起失败时就只剩一个空日志文件，完全看不出原因。
        if (cmd and os.path.basename(cmd[0]).lower().startswith("python")
                and "-u" not in cmd[:2]):
            cmd.insert(1, "-u")
        cwd = str(cfg.get("cwd") or "")
        cwd = os.path.abspath(os.path.join(HERE, cwd)) if cwd else HERE
        # 运行期目录可被测试/部署覆盖（默认 HERE/runtime）；测试不该往真实 runtime 里写
        run_dir = str(getattr(self.app.args, "runtime_dir", "") or os.path.join(HERE, "runtime"))
        log_path = os.path.join(run_dir,
                                "launch-%s-%s.log" % (inst.id, time.strftime("%Y%m%d-%H%M%S")))
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        timeout = max(3.0, float(cfg.get("timeout") or 20.0))
        self.app.add_log("启动自定义源服务: %s（cwd=%s, 最长等 %.0fs）"
                         % (" ".join(cmd), cwd, timeout))
        try:
            logf = open(log_path, "wb")
            proc = subprocess.Popen(cmd, cwd=cwd, stdout=logf,
                                    stderr=subprocess.STDOUT)
        except Exception as exc:
            raise RuntimeError("启动自定义源服务失败: %s" % exc)
        inst.launch_proc = proc
        inst.launch_log = log_path
        inst.launch_own = str(own or "connect")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                tail = ""
                try:
                    tail = open(log_path, "r", errors="replace").read()[-600:]
                except OSError:
                    pass
                inst.launch_proc = None
                raise RuntimeError("自定义源服务提前退出（rc=%s）：%s"
                                   % (proc.returncode, tail))
            if self._port_open(host, wait_port):
                self.app.add_log("自定义源服务已就绪: %s:%s（pid=%s）"
                                 % (host, wait_port, proc.pid))
                return
            time.sleep(0.3)
        self._stop_launch(inst, force=True)
        raise RuntimeError("自定义源服务 %.0fs 内未在 %s:%s 就绪，已停止"
                           % (timeout, host, wait_port))

    @staticmethod
    def _launch_python(cfg: Dict[str, Any]) -> str:
        """解析 {python}：自带 runtime Python 是隔离发行版（._pth 不认 cwd /
        PYTHONPATH），跑不了第三方模块（如 ch906a），要优先用外部安装的 Python。"""
        import shutil as _shutil
        cand = str(cfg.get("python") or "").strip()
        if cand and os.path.isfile(cand):
            return cand
        # 服务自己不是 runtime Python 就直接用
        exe = os.path.abspath(sys.executable or "")
        bundled = os.path.normpath(os.path.join(HERE, "runtime"))
        if exe and bundled not in exe:
            return exe
        # PATH 里的 python
        for name in ("python", "python3", "py"):
            which = _shutil.which(name)
            if which:
                if name == "py":
                    # py 启动器：换成它指向的真实解释器
                    try:
                        out = subprocess.run([which, "-3", "-c", "import sys;print(sys.executable)"],
                                             capture_output=True, text=True, timeout=10)
                        real = (out.stdout or "").strip().strip('"')
                        if real and os.path.isfile(real):
                            return real
                    except Exception:
                        pass
                else:
                    return which
        return sys.executable or "python"

    def _stop_launch(self, inst: SourceInstance, force: bool = False) -> None:
        proc = getattr(inst, "launch_proc", None)
        if proc is None:
            return
        # boot 级（服务启动时自动拉起的面板/桥）在断开源时保留，只有服务退出才停
        if not force and str(getattr(inst, "launch_own", "")) != "connect":
            return
        inst.launch_proc = None
        inst.launch_own = ""
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(3)
                except Exception:
                    proc.kill()
            self.app.add_log("已停止自定义源服务: %s（pid=%s）" % (inst.label, proc.pid))
        except Exception as exc:
            self.app.add_log("停止自定义源服务失败: %s" % exc)

    @staticmethod
    def _canonical_connect_sig(mode: str, conn: Dict[str, Any]) -> Tuple[str, str]:
        """构造稳定的连接签名：忽略 serial 大小写、路径分隔符与默认/空字段差异。

        避免页面/脚本重复调用 connect 时因大小写或简写文件名（如 cmsis-dap-v1.cfg
        与绝对路径）误判参数变更而断开重建，制造采样空洞。
        """
        norm: Dict[str, Any] = {}
        for k, v in (conn or {}).items():
            if v is None:
                continue
            if k == "serial":
                s = str(v).strip().lower()
                if s:
                    norm[k] = s
            elif k in ("iface", "target"):
                s = str(v).strip().replace("\\", "/")
                if s:
                    # 相对 scripts/interface/<name> 与全路径指向同一份 cfg 时用文件名对齐
                    norm[k] = os.path.basename(s).lower()
            elif k == "openocd":
                s = str(v).strip().replace("\\", "/").rstrip("/").lower()
                if s:
                    norm[k] = s
            elif k == "host":
                s = str(v).strip().lower() or "127.0.0.1"
                norm[k] = s
            elif k in ("port", "tcl_port"):
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    n = 0
                if n:
                    norm[k] = n
            else:
                s = str(v).strip()
                if s:
                    norm[k] = s
        return (str(mode or "").lower(), json.dumps(norm, sort_keys=True, ensure_ascii=False))

    def _check_probe_exclusive(self, inst: SourceInstance, kind: Any,
                               payload: Dict[str, Any],
                               conn_override: Optional[Dict[str, Any]] = None) -> None:
        """同一调试器（serial / TCL 端点）同时只能有 1 个采样运行。

        调试器可以被多个机型指定（各属不同绑定），但物理上只有一颗探针/一座桥：
        别的绑定已连着同一身份就拒绝，并给出明确提示。
        """
        arch = str(payload.get("arch") or (inst.profile or {}).get("arch")
                   or inst.arch or "").lower()
        conn = conn_override if conn_override is not None else (inst.connection or {})
        if kind.needs_probe:
            if arch in ("riscv", "ch32", "ch32v203", "rv32"):
                return  # WCH RISC-V 探针允许多开（各自的 sdi 会话不互斥）
            identity = str(conn.get("serial") or "").strip().lower()
            identity_of = lambda x: str((x.connection or {}).get("serial")
                                        or "").strip().lower()
            same_kind = lambda x: sources.kind_cls(x.kind).needs_probe
            what = "调试器 %s" % (identity or "（未指定序列号）")
        elif str(getattr(kind, "kind", "") or inst.kind) == "attach":
            host = str(conn.get("host") or "127.0.0.1")
            try:
                port = int(conn.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            if not port:
                return
            identity = "%s:%d" % (host, port)

            def identity_of(x):
                oc = x.connection or {}
                try:
                    op = int(oc.get("port") or 0)
                except (TypeError, ValueError):
                    op = 0
                return "%s:%d" % (str(oc.get("host") or "127.0.0.1"), op) if op else ""

            same_kind = lambda x: str(x.kind) == "attach"
            what = "TCL 端点 %s" % identity
        else:
            return
        if not identity:
            return
        for other in self.sources.values():
            if other.id == inst.id or not (other.connected or getattr(other, "recovering", False)):
                continue
            if not same_kind(other):
                continue
            used = identity_of(other)
            if used and used == identity:
                holder_machine = ((other.profile or {}).get("name")
                                  or other.profile_id or "")
                msg = ("%s 正被%s采样；同一调试器同时只能运行一个采样。"
                       "请先断开「%s」，或等它完成。"
                       % (what,
                          ("机型「%s」的绑定 " % holder_machine) if holder_machine else "",
                          other.label))
                inst.error = msg
                self.app.last_connect_error = msg
                raise RuntimeError(msg)

    def connect_source(self, source_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        with inst.lifecycle:
            return self._connect_source_locked(inst, payload)

    def _connect_source_locked(self, inst: SourceInstance, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(payload or {})
        mode = str(payload.get("mode") or inst.kind or "openocd").lower()
        kind = sources.kind_cls(mode)
        # 非强制连接且当前已在线时，忽略 payload 里的空串覆盖，避免缺失字段把
        # 既有连接参数洗空后误触发重连。
        effective_payload = dict(payload)
        if not payload.get("force") and inst.connected and inst.backend is not None:
            for k in list(effective_payload.keys()):
                if k in kind.connection.fields and effective_payload[k] in ("", None):
                    effective_payload.pop(k, None)
        # 连接参数按 kind 自己的声明收窄；校验通过后再落盘。
        new_conn = kind.connection.normalize(effective_payload, inst.connection)
        # 幂等连接：同一颗调试器 + 同一套有效参数，重复“连接”不重建会话。
        # 页面刷新/自动重连/脚本重试都可能重复调用；以前每次都会先 disconnect，
        # 制造一次采样空洞（卡片上的“丢点/重连”会白涨）。
        # 签名刻意不含机型：切机型不重连，之后页面再点一次“连接”也应保持同会话。
        signature = self._canonical_connect_sig(mode, new_conn)
        if (not payload.get("force")
                and inst.connected and inst.backend is not None
                and inst.kind == mode and inst.connect_sig == signature):
            return {"ok": True, "unchanged": True, "source": inst.status(),
                    "chip": inst.chip,
                    "sources": [s.status() for s in self.sources.values()]}
        # 先做探针互斥检查，不提前污染 inst.connection 或断开已有连接。
        self._check_probe_exclusive(inst, kind, payload, conn_override=new_conn)

        old_conn = dict(inst.connection or {})
        old_kind = inst.kind
        old_backend = inst.backend
        was_connected = bool(inst.connected and old_backend is not None)
        # 判断能否“先建新会话再原子切换”：
        # 只有“同探针 serial 的 OpenOCD 重连”必须先释放旧进程占用的 USB 探针；
        # 其余场景（attach / sim / 换另一颗探针）均先打开新后端，失败时保留旧采样不中断！
        old_serial = str(old_conn.get("serial") or "").strip().lower()
        new_serial = str(new_conn.get("serial") or "").strip().lower()
        same_usb_probe = (
            was_connected
            and mode == "openocd"
            and old_kind == "openocd"
            and (not new_serial or not old_serial or old_serial == new_serial)
        )

        inst.connection = new_conn
        # 连接时显式带的 target/iface 视为该机型下的选择（doConnect 会带机型
        # 默认值，重复写入同值无副作用；用户手填的自定义 cfgs 也能记住）。
        if inst.profile_id:
            for key in ("target", "iface"):
                if key in payload and key in new_conn and str(payload.get(key) or "").strip():
                    inst.params_by_machine.setdefault(
                        inst.profile_id, {})[key] = new_conn.get(key, "")

        if same_usb_probe or not was_connected:
            self._disconnect_instance(inst)
        inst.error = ""
        self.app.last_connect_error = ""
        try:
            src = kind(inst, payload).open()
        except Exception as exc:
            if was_connected and not same_usb_probe and inst.backend is old_backend:
                # 原子切换失败：恢复旧连接参数，保留正在运行的旧采样不中断！
                inst.connection = old_conn
                inst.error = str(exc) or "连接失败"
                self.app.last_connect_error = inst.error
                self.app.add_log("切换连接失败（已保持原采样不中断）: %s（%s）: %s"
                                 % (inst.label, inst.id, inst.error))
                raise
            # 连接失败也要落到“对应的调试器/源”上：/api/sources、/api/status
            # 的 sources[].error 会带回源卡片，不再只有一条全局 toast。
            inst.connected = False
            inst.backend = None
            inst.connect_sig = None
            inst.error = str(exc) or "连接失败"
            inst.next_due = 0.0
            self.app.last_connect_error = inst.error
            self.app.add_log("连接输入源失败: %s（%s）: %s"
                             % (inst.label, inst.id, inst.error))
            raise
        if was_connected and not same_usb_probe:
            # 新后端已就绪：原地原子替换并回收旧后端，零采样中断窗口
            with inst.lock:
                inst.backend = src
                inst.connected = True
                inst.recovering = False
                inst.kind = mode
                inst.connect_sig = signature
                inst.session = secrets.token_hex(8)
                inst.error = ""
                inst.next_due = 0.0
                if inst.id == self.primary_id:
                    self.app.source = src
            if old_backend is not None and old_backend is not src:
                try:
                    old_backend.close()
                except Exception as exc:
                    self.app.add_log("关闭旧源后端失败: %s: %s" % (inst.id, exc))
            if getattr(inst, "worker", None) is None or not inst.worker.is_alive():
                self._start_worker(inst)
            else:
                inst.worker.wake()
        else:
            with inst.lock:
                inst.backend = src
                inst.connected = True
                inst.recovering = False
                inst.kind = mode
                inst.connect_sig = signature
                inst.started_at_ms = None
                if inst.id == self.primary_id:
                    self.app.source = src
            self._start_worker(inst)
        self.app.sampler.set_source(self.aggregate)
        self.app.sampler.set_signals(self._flat_signals(), self._fusion_rate())
        if not self.app.sampler.recorder.active:
            self.app._begin_recording()
        self._broadcast_sources()
        self.app.add_log("已连接输入源: %s（%s %s）" % (
            inst.label, inst.id, "仿真" if mode == "sim" else mode))
        self._save_workspace()
        return {"ok": True, "source": inst.status(), "chip": inst.chip,
                "sources": [s.status() for s in self.sources.values()]}

    def _probe_source_chip(self, inst: SourceInstance, src: Source) -> Optional[Dict[str, Any]]:
        expected = str(((inst.catalog or {}).get("meta") or {}).get("mcu") or inst.mcu or "")
        try:
            return probe_chip(src, load_mcu_index(), expected)
        except Exception as exc:
            self.app.add_log("源 %s 芯片识别失败: %s" % (inst.id, exc))
            return {"detected": "", "expected": expected, "match": None,
                    "warning": "", "error": str(exc), "evidence": {}}

    def _openocd_session(self, inst: SourceInstance,
                         payload: Dict[str, Any]) -> Source:
        """起一个 openocd.exe 会话并连上它的 TCL 端点（sources/hid_debugger）。"""
        prof = dict(inst.profile or self.app.profile or {})
        conn = dict(inst.connection)
        conn.update(payload)
        exe = conn.get("openocd") or self.app.openocd_override
        iface = conn.get("iface") or self.app.iface_override or prof.get("interface") or ""
        target = conn.get("target") or self.app.target_override or prof.get("target") or ""
        if not target:
            target = auto_target_cfg(str(prof.get("mcu") or inst.mcu or ""))
        target = profiles.resolve_target(str(target), HERE)
        if inst.arch == "riscv":
            paths = ocd.find_wch_openocd(self.app.project, exe)
            if paths is None:
                raise RuntimeError("找不到 WCH RISC-V OpenOCD（需要 tools/openocd-wch-fast）")
            if iface:
                paths = ocd.OcdPaths(paths.exe, paths.scripts, iface, paths.target)
        else:
            paths = ocd.find_openocd(self.app.project, exe)
            if paths is None:
                raise RuntimeError("找不到可用的 OpenOCD（请把发行版放到 tools/openocd/）")
        if iface:
            if os.path.isabs(iface):
                iface_path = iface
            else:
                cand = os.path.join(paths.scripts, "interface", iface)
                iface_path = cand if os.path.isfile(cand) else iface
            paths = ocd.OcdPaths(paths.exe, paths.scripts, iface_path, target or paths.target)
        if target:
            paths = ocd.OcdPaths(paths.exe, paths.scripts, paths.iface, target)
        if not os.path.isfile(paths.exe):
            raise RuntimeError("OpenOCD 不存在: %s" % paths.exe)
        port = int(conn.get("tcl_port") or 0)
        serial = str(conn.get("serial") or "").strip() if inst.arch != "riscv" else ""
        timeout_s = float(conn.get("timeout") or 15.0)
        # 【禁止自动选择探针】机器上常同时插多颗探针（H7-TOOL + WCH-Link），
        # OpenOCD 在没指定 serial 时会连第一颗、读另一块板的内存，得到看似
        # “异常”的值（实测 0x000F156F=988527），且极难察觉。
        # 因此 ARM 调试必须明确指定 serial；RISC-V(wlinke) 由专用后端处理，
        # 不走这条 cmsis-dap 自动选择路径。
        if inst.arch != "riscv" and not serial:
            raise RuntimeError(
                "调试器未指定序列号，已禁止自动选择探针（避免连错板）。\n"
                "请在「调试器」里选择一颗具体探针的 serial 后再连接。")
        # 只试序列号的原样/大小写变体，绝不回退到空 serial。
        ifaces = [paths.iface] + _cmsis_dap_iface_alternates(paths.iface)
        serials = _serial_case_variants(serial)
        proc = None
        client = None
        last_exc: Optional[BaseException] = None
        for iface_idx, cand_iface in enumerate(ifaces):
            for serial_idx, cand_serial in enumerate(serials):
                cand_paths = ocd.OcdPaths(paths.exe, paths.scripts, cand_iface,
                                          paths.target or "")
                cand = ocd.OcdProcess(cand_paths, port=port,
                                      verbose=self.app.args.verbose,
                                      serial=cand_serial)
                try:
                    cand_client = cand.start(timeout=timeout_s,
                                             require_cpuid=(inst.arch != "riscv"))
                except Exception as exc:
                    cand.stop()
                    last_exc = exc
                    if not _is_adapter_retryable(exc):
                        raise
                    continue
                proc, client = cand, cand_client
                if iface_idx or serial_idx:
                    self.app.add_log(
                        "CMSIS-DAP 已自动切换：%s · S/N %s"
                        % (os.path.basename(cand_iface), cand_serial or "(未指定)"))
                break
            if proc is not None:
                break
        if proc is None or client is None:
            hint = ""
            try:
                devs = (usb_devices.enumerate_devices().get("supported") or [])
                want = str(serial or "").strip().lower()
                mine = [d for d in devs
                        if not want or str(d.get("serial") or "").strip().lower() == want]
                if not mine and want:
                    hint = ("未找到序列号 %s 的探针；当前枚举：%s"
                            % (serial, "; ".join(
                                "%s(%s)" % (d.get("name"), d.get("serial") or "?")
                                for d in devs[:6]) or "无"))
                elif mine:
                    names = ", ".join(
                        "%s[%s/%s]" % (d.get("name"), d.get("backend") or "?",
                                      d.get("arch") or "?") for d in mine[:4])
                    hint = "探针枚举: " + names
                    if any(str(d.get("backend") or "") == "wlinke"
                           or str(d.get("arch") or "") == "riscv" for d in mine):
                        hint += ("\n提示: WCH-Link 当前处于 RISC-V(SDI) 模式，"
                                 "调试 ARM 目标(N32G003)需要切到 DAP/CMSIS-DAP 模式")
            except Exception:
                hint = ""
            base = last_exc or RuntimeError("无法启动 OpenOCD")
            if hint:
                raise RuntimeError("%s\n%s" % (base, hint))
            raise base
        src = OpenOcdSource(proc, client)
        src.riscv = (inst.arch == "riscv")
        scan = prof.get("scan") if isinstance(prof.get("scan"), dict) else {}
        try:
            if scan.get("max_gap"):
                src.max_gap = max(0, int(scan["max_gap"]))
            if scan.get("max_words"):
                src.max_words = max(1, int(scan["max_words"]))
            if scan.get("region_cost") is not None and scan.get("word_cost") is not None:
                src.region_cost = max(0.01, float(scan["region_cost"]))
                src.word_cost = max(0.0001, float(scan["word_cost"]))
                src.calibrated = True
        except Exception:
            pass
        if src.riscv:
            client.install_halt_reader()
            try:
                client.command("riscv set_prefer_sba on")
            except Exception:
                pass
            src.try_nohalt = True
            if inst.rate > 50:
                inst.rate = 50.0
                self.app.add_log("RISC-V 源 %s 采样率已限制为 50 Hz" % inst.id)
        try:
            if src.riscv:
                src.cpuid = client.read_regions_halt([(0xE000ED00, 1)])[0]
            else:
                src.cpuid = client.read_words(0xE000ED00, 1)[0]
        except Exception:
            src.cpuid = None
        if src.riscv:
            try:
                client.command("resume")
            except Exception:
                pass
        return src

    def _attach_session(self, inst: SourceInstance,
                        payload: Dict[str, Any]) -> Source:
        """连一个外部 TCL 端点（sources/attach）：端口没开就先拉起 launch。"""
        host = str(inst.connection.get("host") or "127.0.0.1")
        port = int(inst.connection.get("port") or 6666)
        self._ensure_launch(inst, host, port)
        client = ocd.TclClient(host, port, timeout=4.0)
        try:
            client.connect()
            client.install_reader()
        except Exception:
            client.close()
            self._stop_launch(inst)
            raise
        src = AttachedSource(client, host, port)
        # 连上端口不等于能用：先做一次真实读。只实现 read_memory 的桥
        # （custom/README.md 的约定）在这里自动降级，而不是等采样时第一次报错。
        try:
            src.cpuid = client.read_words(0xE000ED00, 1)[0]
        except Exception as exc:
            try:
                client.read_memory_words(0xE000ED00, 1)
            except Exception:
                try:
                    client.close()
                except Exception:
                    pass
                self._stop_launch(inst)
                raise RuntimeError(
                    "TCL 端点 %s:%d 已连上但不回数据（ms_read / read_memory 都失败）：%s"
                    % (host, port, exc))
            client.use_ms_read = False
            src.cpuid = None
            self.app.add_log("TCL 端点不认 ms_read，改用 read_memory: %s:%s" % (host, port))
        try:
            inst.chip = self._probe_source_chip(inst, src)
        except Exception:
            inst.chip = None
        return src

    def disconnect_source(self, source_id: str, quiet: bool = False) -> Dict[str, Any]:
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            if quiet:
                return {"ok": False}
            raise RuntimeError("未知输入源: %s" % source_id)
        self._disconnect_instance(inst)
        if inst.id == self.primary_id:
            self.app.source = None
        any_connected = any(s.connected and s.backend is not None
                            and getattr(s, "enabled", True)
                            for s in self.sources.values())
        if not any_connected:
            self.app.sampler.set_source(None)
            try:
                self.app.sampler.recorder.stop()
            except Exception:
                pass
            if self.app.record_cache is not None:
                try:
                    self.app.record_cache.finish()
                except Exception:
                    pass
        if not quiet:
            self.app.add_log("已断开输入源: %s（%s）" % (inst.label, inst.id))
        self._save_workspace()
        if not quiet:
            self._broadcast_sources()
        return {"ok": True, "source": inst.status(),
                "sources": [s.status() for s in self.sources.values()]}

    def _axf_modified(self, profile_id: str, raw_axf: str) -> Dict[str, Any]:
        """比较 signals.json 记录的 AXF 与磁盘上的当前 AXF。"""
        data = profiles.load_catalog(profile_id, self.app.profiles_root) or {}
        meta = data.get("meta") or {}
        stored_mtime = int(meta.get("axf_mtime") or 0)
        stored_size = int(meta.get("axf_size") or 0)
        path = resolve_source_path(raw_axf)
        cur_mtime = cur_size = 0
        if path and os.path.isfile(path):
            try:
                cur_mtime = int(os.path.getmtime(path))
                cur_size = int(os.path.getsize(path))
            except OSError:
                pass
        modified, reason = False, ""
        if stored_mtime and cur_mtime > stored_mtime + 1:
            modified, reason = True, "mtime"
        elif stored_size and cur_size and cur_size != stored_size:
            modified, reason = True, "size"
        return {"modified": modified, "reason": reason,
                "axf_mtime": stored_mtime, "axf_size": stored_size,
                "current_mtime": cur_mtime, "current_size": cur_size,
                "exists": bool(path and os.path.isfile(path))}

    def _flash_plan(self, inst: SourceInstance, raw_axf: str, axf: str,
                    tool: str, flash_cfg: Dict[str, Any],
                    payload: Dict[str, Any]) -> Dict[str, Any]:
        """构造烧录命令。默认 Keil UV4（N32G003 的 FLM 在 Keil 里）。"""
        if tool == "keil":
            import ntpath
            uv4 = str(payload.get("uv4") or flash_cfg.get("uv4")
                      or os.environ.get("KEIL_UV4") or "").strip()
            if not uv4:
                for cand in (r"C:\Keil_v5\UV4\UV4.exe", r"C:\Keil\UV4\UV4.exe",
                             r"D:\Keil_v5\UV4\UV4.exe"):
                    if os.path.isfile(profiles.host_path(cand)):
                        uv4 = cand
                        break
            if not uv4 or not os.path.isfile(profiles.host_path(uv4)):
                raise RuntimeError("找不到 Keil UV4.exe；请在机型 profile.json 的 flash.uv4 指定")
            project = str(payload.get("project") or flash_cfg.get("project") or "").strip()
            if not project:
                mdk = ntpath.dirname(ntpath.dirname(raw_axf))
                stem = ntpath.splitext(ntpath.basename(raw_axf))[0]
                project = ntpath.join(mdk, stem + ".uvprojx")
            if not os.path.isfile(profiles.host_path(project)):
                raise RuntimeError("Keil 工程不存在: %s" % project)
            target = str(payload.get("target") or flash_cfg.get("target") or "").strip()
            if not target:
                try:
                    with open(profiles.host_path(project), "r", encoding="utf-8-sig",
                              errors="ignore") as f:
                        m = re.search(r"<TargetName>([^<]+)", f.read())
                        target = (m.group(1).strip() if m else "")
                except OSError:
                    target = ""
            log = os.path.join(HERE, "runtime", "flash-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(os.path.dirname(log), exist_ok=True)
            cmd = [uv4, "-f", project]
            if target:
                cmd += ["-t", target]
            cmd += ["-j0", "-o", log]
            return {"tool": "keil", "cmd": cmd, "log": log,
                    "project": project, "target": target, "uv4": uv4}

        if tool == "openocd":
            conn = dict(inst.connection or {})
            prof = dict(inst.profile or {})
            iface = str(payload.get("iface") or conn.get("iface")
                        or prof.get("interface") or "cmsis-dap.cfg")
            target = profiles.resolve_target(
                str(payload.get("target") or conn.get("target") or prof.get("target") or ""), HERE)
            serial = str(payload.get("serial") or conn.get("serial") or "").strip()
            paths = ocd.find_openocd(self.app.project, self.app.openocd_override)
            if paths is None:
                raise RuntimeError("找不到 OpenOCD")
            iface_path = iface if os.path.isabs(iface) else os.path.join(
                paths.scripts, "interface", iface)
            if not os.path.isfile(iface_path):
                raise RuntimeError("找不到 interface 配置: %s" % iface)
            cmd = [paths.exe, "-s", paths.scripts, "-f", iface_path, "-f", target]
            if serial:
                cmd += ["-c", "adapter serial %s" % serial]
            cmd += ["-c", 'program "%s" verify reset exit' % axf]
            return {"tool": "openocd", "cmd": cmd, "log": "",
                    "project": "", "target": target, "uv4": ""}

        raise RuntimeError("不支持的烧录工具: %s" % tool)
    def _build_plan(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        """Keil 编译命令（-b）；与烧录共用工程/Target。"""
        if plan.get("tool") != "keil":
            raise RuntimeError("只有 Keil 机型支持“编译后烧录”")
        log = os.path.join(HERE, "runtime", "build-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(os.path.dirname(log), exist_ok=True)
        cmd = [plan["uv4"], "-b", plan["project"]]
        if plan.get("target"):
            cmd += ["-t", plan["target"]]
        cmd += ["-j0", "-o", log]
        return {"tool": "keil", "log": log, "project": plan.get("project", ""),
                "target": plan.get("target", ""), "uv4": plan.get("uv4", ""),
                "cmd": cmd}

    def _build_ok(self, rc: int, log: str) -> bool:
        """Keil 编译成功判定。

        刚编译过会打印 ``Program Size: ...``；工程已是最新时 Keil 只打印
        ``".\\Objects\\x.axf" - 0 Error(s), 0 Warning(s).`` + ``Build Time Elapsed``，
        没有 Program Size。两种情况都算成功。
        """
        text = log or ""
        if rc not in (0, 1):
            return False
        if re.search(r"Target not created|ERROR L|Build target .* failed", text, re.I):
            return False
        if re.search(r"\bError:\s", text):
            return False
        m = re.search(r"(\d+)\s+Error\(s\)", text)
        if m and int(m.group(1)) > 0:
            return False
        if m and int(m.group(1)) == 0:
            return True
        if re.search(r"Program Size", text):
            return True
        return bool(re.search(r"Build Time Elapsed", text))

    def _remap_signals(self, inst: SourceInstance, ids: List[str]) -> List[str]:
        """AXF 更新后按原 id 把采样通道映射到新符号表。"""
        variables = {str(v.get("name") or v.get("id") or ""): v
                     for v in ((inst.catalog or {}).get("variables") or [])}
        out: List[Signal] = []
        for sid in ids:
            v = variables.get(str(sid))
            if not v:
                continue
            merged = dict(v)
            merged.update({"id": str(sid), "source": inst.id,
                           "key": inst.id + "::" + str(sid)})
            try:
                out.append(Signal(merged))
            except Exception:
                continue
        if out:
            inst.signals = out
        return [s.id for s in out]

    def update_flash_config(self, source_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """保存机型自己的 Keil 工程 / Target / 产物名（供烧录对话框编辑）。"""
        import ntpath
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        payload = dict(payload or {})
        prof = dict(inst.profile or {})
        flash = dict(prof.get("flash") or {})
        project = str(payload.get("project") or flash.get("project") or "").strip()
        if not project:
            derive = str((prof.get("source") or {}).get("axf") or "")
            if derive:
                project = ntpath.join(ntpath.dirname(ntpath.dirname(derive)),
                                      ntpath.splitext(ntpath.basename(derive))[0] + ".uvprojx")
        if not project or not os.path.isfile(resolve_source_path(project)):
            raise RuntimeError("Keil 工程不存在: %s" % (project or "?"))
        target = str(payload.get("target") if payload.get("target") is not None
                     else flash.get("target") or "").strip()
        artifact = str(payload.get("artifact") or flash.get("artifact") or "").strip()
        raw_axf = str(payload.get("axf") or "").strip()
        src = dict(prof.get("source") or {})
        if raw_axf:
            axf = raw_axf
            artifact = ntpath.basename(raw_axf)
        elif artifact and ("/" in artifact or "\\" in artifact):
            axf = artifact
            artifact = ntpath.basename(artifact)
        else:
            name = artifact or ntpath.splitext(ntpath.basename(project))[0]
            if not name.lower().endswith(".axf"):
                name += ".axf"
            artifact = name
            axf = ntpath.join(ntpath.dirname(project), "Objects", name)
        src["axf"] = axf
        prof["source"] = src
        flash.update({"tool": "keil", "project": project, "target": target,
                      "artifact": artifact})
        if payload.get("uv4"):
            flash["uv4"] = str(payload["uv4"]).strip()
        prof["flash"] = flash
        profiles.write_profile(prof, self.app.profiles_root)
        self._load_profile_for(inst)
        self._save_workspace()
        self.app.add_log("更新烧录配置: %s（%s）" % (inst.label, project))
        return {"ok": True, "profile": inst.profile_id, "axf": axf,
                "flash": flash, "source": src}

    def build_source(self, source_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """只编译，不烧录；可反复调用。编译结果原样返回给 UI。"""
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        payload = dict(payload or {})
        prof = dict(inst.profile or {})
        src = dict(prof.get("source") or {})
        raw_axf = str(payload.get("axf") or src.get("axf") or "").strip()
        if not raw_axf:
            raise RuntimeError("机型 %s 没有配置 AXF" % (inst.profile_id or inst.id))
        axf = resolve_source_path(raw_axf)
        pid = str(prof.get("id") or inst.profile_id or "")
        flash_cfg = dict(prof.get("flash") or {})
        tool = str(payload.get("tool") or flash_cfg.get("tool") or "keil").lower()
        plan = self._flash_plan(inst, raw_axf, axf, tool, flash_cfg, payload)
        bplan = self._build_plan(plan)
        if payload.get("dry_run"):
            return {"ok": True, "dry_run": True, "build_plan": bplan,
                    "axf": raw_axf, "profile": pid}
        if os.name != "nt" and tool == "keil":
            raise RuntimeError("Keil 编译需在 Windows 主机上运行 MotorScope")
        t0 = time.time()
        log_path = bplan.get("log") or ""
        try:
            with FLASH_LOCK:
                proc = subprocess.run(
                    bplan["cmd"], cwd=os.path.dirname(profiles.host_path(plan["project"])) or None,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace", timeout=300)
            rc = int(proc.returncode)
            log_text = proc.stdout or ""
        except subprocess.TimeoutExpired:
            rc, log_text = -1, "编译超时（300 秒）"
        except Exception as exc:
            rc, log_text = -1, "编译进程启动失败: %s" % exc
        if log_path and os.path.isfile(log_path):
            try:
                raw = open(log_path, "rb").read()
                try:
                    log_text = raw.decode("gbk", errors="replace")
                except Exception:
                    log_text = raw.decode("utf-8", errors="replace")
            except OSError:
                pass
        ok = self._build_ok(rc, log_text)
        exists = os.path.isfile(axf)
        modified = self._axf_modified(pid, raw_axf) if exists else {"modified": False}
        self.app.add_log("编译%s: %s（%.1fs）" % (
            "成功" if ok else "失败", inst.label, time.time() - t0))
        return {
            "ok": ok, "profile": pid, "axf": raw_axf,
            "returncode": rc, "seconds": round(time.time() - t0, 2),
            "axf_exists": exists, "modified": modified,
            "error": "" if ok else "编译失败",
            "log": log_text[-6000:],
        }

    def flash_source(self, source_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """烧录当前源对应的 AXF；可选重建符号表。

        默认走 Keil UV4（N32G003 的 FLM/下载算法在 Keil 工程里）；也支持
        ``flash.tool=openocd`` 的机型。烧录前会先断开该源释放 H7-TOOL。
        """
        inst = self.sources.get(str(source_id or ""))
        if inst is None:
            raise RuntimeError("未知输入源: %s" % source_id)
        payload = dict(payload or {})
        prof = dict(inst.profile or {})
        src = dict(prof.get("source") or {})
        raw_axf = str(payload.get("axf") or src.get("axf") or "").strip()
        if not raw_axf:
            raise RuntimeError("机型 %s 没有配置 AXF" % (inst.profile_id or inst.id))
        axf = resolve_source_path(raw_axf)
        pid = str(prof.get("id") or inst.profile_id or "")
        if not pid:
            raise RuntimeError("输入源没有绑定机型")
        do_build = payload.get("build") is True
        update_symbols = payload.get("update_symbols", True) is not False
        flash_cfg = dict(prof.get("flash") or {})
        tool = str(payload.get("tool") or flash_cfg.get("tool") or "keil").lower()
        info = self._axf_modified(pid, raw_axf)
        plan = self._flash_plan(inst, raw_axf, axf, tool, flash_cfg, payload)
        if payload.get("dry_run"):
            out = {"ok": True, "dry_run": True, "plan": plan, "axf": raw_axf,
                   "profile": pid, "modified": info, "build": do_build}
            if do_build:
                out["build_plan"] = self._build_plan(plan)
            return out
        if payload.get("confirm") is not True:
            raise RuntimeError("烧录需要显式 confirm=true（防误触）")
        if os.name != "nt" and tool == "keil":
            raise RuntimeError("Keil 烧录需在 Windows 主机上运行 MotorScope")
        if not do_build and not os.path.isfile(axf):
            raise RuntimeError("AXF 不存在: %s（可改选“编译后烧录”）" % raw_axf)

        t0 = time.time()
        build_text = ""
        if do_build:
            bcmd = self._build_plan(plan)
            blog = bcmd.get("log") or ""
            try:
                with FLASH_LOCK:
                    bproc = subprocess.run(
                        bcmd["cmd"], cwd=os.path.dirname(profiles.host_path(plan["project"])) or None,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, errors="replace", timeout=300)
                brc = int(bproc.returncode)
                build_text = bproc.stdout or ""
            except subprocess.TimeoutExpired:
                brc, build_text = -1, "编译超时（300 秒）"
            except Exception as exc:
                brc, build_text = -1, "编译进程启动失败: %s" % exc
            if blog and os.path.isfile(blog):
                try:
                    raw = open(blog, "rb").read()
                    try:
                        build_text = raw.decode("gbk", errors="replace")
                    except Exception:
                        build_text = raw.decode("utf-8", errors="replace")
                except OSError:
                    pass
            if not self._build_ok(brc, build_text):
                raise RuntimeError("编译失败，已中止烧录（rc=%s）：%s"
                                   % (brc, (build_text or "")[-1200:]))
            if not os.path.isfile(axf):
                raise RuntimeError("编译成功但找不到 AXF，已中止烧录: %s" % raw_axf)

        old_ids = [str(x.id) for x in list(inst.signals)]
        was_connected = bool(inst.connected or inst.recovering)
        if was_connected:
            self.disconnect_source(inst.id, quiet=True)
        cwd = (os.path.dirname(profiles.host_path(plan["project"]))
               if plan.get("project") else None)
        log_path = plan.get("log") or ""
        rc, log_text = -1, ""
        # 与 Windows 端实际流程一致：UV4 -f 最多重试 3 次（TXLink/探针偶发失败）。
        for attempt in range(1, 4):
            if log_path and os.path.isfile(log_path):
                try:
                    os.remove(log_path)
                except OSError:
                    pass
            try:
                with FLASH_LOCK:
                    proc = subprocess.run(
                        plan["cmd"], cwd=cwd or None,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, errors="replace", timeout=300)
                rc = int(proc.returncode)
                output = proc.stdout or ""
            except subprocess.TimeoutExpired:
                rc, output = -1, "烧录超时（300 秒）"
            except Exception as exc:
                rc, output = -1, "烧录进程启动失败: %s" % exc
            log_text = output
            if log_path and os.path.isfile(log_path):
                try:
                    raw = open(log_path, "rb").read()
                    # Keil 日志是 GBK；先按 GBK 解，失败再退回 UTF-8。
                    try:
                        log_text = raw.decode("gbk", errors="replace")
                    except Exception:
                        log_text = raw.decode("utf-8", errors="replace")
                except OSError:
                    pass
            if re.search(r"Verify Done|Verify OK", log_text, re.I):
                break
            if attempt < 3:
                self.app.add_log("烧录第 %d 次未通过，3 秒后重试" % attempt)
                time.sleep(3)
        ok = bool(re.search(r"Verify Done|Verify OK", log_text, re.I))
        if not ok:
            if was_connected:
                try:
                    self.connect_source(inst.id, {})
                except Exception:
                    pass
            raise RuntimeError("烧录失败（rc=%s）：%s" % (rc, (log_text or output)[-1200:]))

        updated = False
        if update_symbols:
            try:
                self.app.update_catalog_source({"profile": pid, "axf": raw_axf})
                self._load_profile_for(inst)
                restored = self._remap_signals(inst, old_ids)
                updated = True
                log_text += "\n[scope] 已更新符号表；恢复通道 %d 个" % len(restored)
            except Exception as exc:
                log_text += "\n[scope] 烧录成功，但更新符号表失败: %s" % exc

        reconnected = False
        if was_connected:
            try:
                self.connect_source(inst.id, {})
                reconnected = True
            except Exception as exc:
                log_text += "\n[scope] 烧录成功，但重新连接失败: %s" % exc
        self._save_workspace()
        self.app.add_log("烧录完成: %s（%s，%.1fs）" % (
            inst.label, "已更新符号" if updated else "未更新符号", time.time() - t0))
        return {
            "ok": True, "profile": pid, "axf": raw_axf,
            "tool": plan.get("tool"), "returncode": rc,
            "updated_symbols": updated, "reconnected": reconnected,
            "seconds": round(time.time() - t0, 2),
            "built": do_build, "build_log": build_text[-4000:] if do_build else "",
            "modified": info, "log": log_text[-6000:],
            "source": inst.status(),
        }

    def disconnect_all(self) -> Dict[str, Any]:
        for inst in list(self.sources.values()):
            self._disconnect_instance(inst)
        self.app.source = None
        self.app.sampler.set_source(None)
        try:
            self.app.sampler.recorder.stop()
        except Exception:
            pass
        if self.app.record_cache is not None:
            try:
                self.app.record_cache.finish()
            except Exception:
                pass
        self._save_workspace()
        return {"ok": True, "sources": [s.status() for s in self.sources.values()]}

    # ---- 状态 ----
    def _workspace_summary(self) -> Dict[str, Any]:
        return {
            "schema": 2, "primary": self.primary_id,
            "fusion_rate": self.fusion_rate,
            "sources": [s.status() for s in self.sources.values()],
        }

    def status(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "primary": self.primary_id,
            "fusion_rate": self.fusion_rate,
            "sources": [s.status() for s in self.sources.values()],
        }


# --------------------------------------------------------------------------
# 应用
# --------------------------------------------------------------------------
def _safe_num(v, default=0.0):
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def _clean_view_layout(layout):
    """限制 /api/view 上报的布局大小，避免异常客户端把 presence 撑爆。"""
    if not isinstance(layout, dict):
        return {}
    groups = []
    for g in (layout.get("groups") or [])[:32]:
        if not isinstance(g, dict):
            continue
        groups.append({
            "id": str(g.get("id") or "")[:64],
            "name": str(g.get("name") or "")[:48],
            "auto": bool(g.get("auto")),
            "visible": g.get("visible") is not False,
        })
    raw_rows = layout.get("rows") if isinstance(layout.get("rows"), dict) else {}
    rows = {}
    for k, v in list(raw_rows.items())[:300]:
        rows[str(k)] = str(v)[:64]
    raw_axes = layout.get("axes") if isinstance(layout.get("axes"), dict) else {}
    axes = {}
    for k, v in list(raw_axes.items())[:300]:
        axes[str(k)] = "right" if str(v) == "right" else "left"
    table = [str(x) for x in (layout.get("table") or [])][:300]
    plot = [str(x) for x in (layout.get("plot") or [])][:300]
    raw_write = layout.get("write") if isinstance(layout.get("write"), list) else []
    write = []
    for m in raw_write[:16]:
        if not isinstance(m, dict):
            continue
        write.append({
            "id": str(m.get("id") or "")[:32],
            "rowId": str(m.get("rowId") or "")[:128],
            "mode": "switch" if m.get("mode") == "switch" else "slider",
            "width": _safe_num(m.get("width")),
            "widthTouched": bool(m.get("widthTouched")),
            "min": _safe_num(m.get("min")),
            "max": _safe_num(m.get("max")),
            "step": max(1.0, _safe_num(m.get("step"), 1.0)),
            "onValue": _safe_num(m.get("onValue"), 1.0),
            "offValue": _safe_num(m.get("offValue")),
            "lockValue": _safe_num(m.get("lockValue")),
            "locked": False,
            "expanded": bool(m.get("expanded")),
            "layout": "block" if m.get("layout") == "block" else "bar",
            "addr": int(_safe_num(m.get("addr"))),
            "size": int(_safe_num(m.get("size"))),
            "signed": bool(m.get("signed")),
            "name": str(m.get("name") or "")[:96],
        })
    return {"groups": groups, "rows": rows, "table": table, "plot": plot,
            "axes": axes, "write": write}


class App:
    def __init__(self, args):
        self.args = args
        self.project = os.path.abspath(args.project or PROJECT_DEFAULT)
        self.axf = os.path.abspath(args.axf or os.path.join(self.project, "MDK", "Objects", "DR2159.axf"))
        self.header = os.path.abspath(args.header or os.path.join(self.project, "Libraries", "inc", "cw32l011.h"))
        self.signals_path = os.path.abspath(args.signals or SIGNALS_JSON)
        self.import_dir = os.path.join(HERE, "imports")
        # 分享链接：imports/ 已 gitignore，持久化到 imports/shares.json
        self.shares_path = os.path.join(self.import_dir, "shares.json")
        self.shares_lock = threading.Lock()
        self.shares = self._load_shares()
        # API 侧“表/波/写”开关（浏览器轮询/SSE 应用；服务端不直接改采样列）
        self.signal_flags: Dict[str, Dict[str, Any]] = {}
        self.signal_flags_lock = threading.Lock()
        # 波形分组 API 的 config.json 读-改-写串行化
        self.wave_groups_lock = threading.Lock()
        # 机型工程: 一个机型 = 一套符号表 + 芯片/连接参数 + 前端配置
        self.profiles_root = PROFILES_DIR
        self.profile: Optional[Dict[str, Any]] = None
        self.profile_error = ""
        self.mcu = ""
        self.hub = Hub()
        self.sampler = Sampler(self.hub, history_points=getattr(
            args, "history_points", 40000))
        self.sampler.wall_start = lambda: self.wall_start_ms()
        self.source: Optional[Source] = None
        self.catalog: Dict[str, Any] = {}
        self.catalog_error = ""
        self.catalog_lock = threading.Lock()
        self.status_lock = threading.Lock()
        # 每个 SSE 客户端上报“本端正在显示”的 id；只用于删除提示/在线状态，不影响采样
        self.presence: Dict[str, Dict[str, Any]] = {}
        self.presence_lock = threading.Lock()
        self.running = True
        self.error = ""
        self.started = time.time()
        self.openocd_override = args.openocd
        self.iface_override = args.iface
        self.target_override = args.target
        self.last_connect_error = ""
        self.chip: Optional[Dict[str, Any]] = None
        self.arch = "cw32"
        self.log: Deque[str] = deque(maxlen=300)
        # 服务端分块压缩录制缓存（旁路；实时链路/Recorder/CSV 不受影响）
        cache_dir = getattr(args, "record_cache_dir", None)
        cache_enabled = bool(cache_dir) and not bool(getattr(args, "no_record_cache", False))
        try:
            limit_mb = int(getattr(args, "record_cache_limit_mb", 4096) or 4096)
        except (TypeError, ValueError):
            limit_mb = 4096
        try:
            block_points = int(getattr(args, "record_cache_block_points", 2000) or 2000)
        except (TypeError, ValueError):
            block_points = 2000
        try:
            keep_sessions = int(getattr(args, "record_cache_keep", 24) or 24)
        except (TypeError, ValueError):
            keep_sessions = 24
        self.record_cache = RecordCache(
            cache_dir, limit_bytes=max(1, limit_mb) * 1024 * 1024,
            block_points=block_points, enabled=cache_enabled, logger=self.add_log,
            keep_sessions=keep_sessions)
        self.sampler.cache = self.record_cache
        self._init_profile(args)
        self._auto_thread: Optional[threading.Thread] = None
        self.load_catalog(auto_regen=True)
        # 多源工作区：不存在时自动从当前机型 + sampler.json 迁移。
        self.manager = SourceManager(self)
        self.manager.initialize()
        # Pipeline v5：默认只读快照；--pipeline-log 才启用事件日志。
        self.pipeline_history = None
        if getattr(args, "pipeline_log", False):
            try:
                from pipeline.history import PipelineHistory
                from pipeline import adapter as pipeline_adapter
                from pipeline import migrate as pipeline_migrate
                self.pipeline_history = PipelineHistory(os.path.join(HERE, "runtime"))
                if self.pipeline_history.seq == 0:
                    state = pipeline_adapter.from_manager(self.manager, self)
                    res = pipeline_migrate.seed_history(
                        self.pipeline_history, state, actor="migrate")
                    self.add_log("Pipeline 日志初始化: %s" % res)
                else:
                    self.add_log("Pipeline 日志已加载: seq %d" % self.pipeline_history.seq)
            except Exception as exc:
                self.pipeline_history = None
                self.add_log("Pipeline 日志启用失败: %s" % exc)
        # P3：SampleStore + Recorder（默认关闭，避免改变现有录制链路）
        self.sample_store = None
        self.recorder = None
        if getattr(args, "pipeline_store", False):
            try:
                from pipeline.store import SampleStore
                from pipeline.recorder import Recorder
                self.sample_store = SampleStore()
                self.recorder = Recorder(os.path.join(HERE, "runtime"))
                threading.Thread(target=self._recorder_loop, daemon=True,
                                 name="pipeline-recorder").start()
                self.add_log("Pipeline SampleStore/Recorder 已启用")
            except Exception as exc:
                self.sample_store = None
                self.recorder = None
                self.add_log("Pipeline SampleStore 启用失败: %s" % exc)

    def _recorder_loop(self) -> None:
        while getattr(self, "running", False):
            rec = getattr(self, "recorder", None)
            if rec is not None and rec.active:
                try:
                    rec.pump()
                except Exception as exc:
                    self.add_log("Recorder pump 失败: %s" % exc)
            time.sleep(0.05)

    # ---- 机型工程 ----
    # ---- 分享链接：保存一份前端快照，GET 时原样返回 ----
    def _load_shares(self) -> Dict[str, Any]:
        try:
            with open(self.shares_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_shares_locked(self) -> None:
        try:
            os.makedirs(self.import_dir, exist_ok=True)
            tmp = self.shares_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.shares, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.shares_path)
        except Exception as exc:
            self.add_log("保存分享失败: %s" % exc)

    def create_share(self, snapshot: Dict[str, Any]) -> str:
        if not isinstance(snapshot, dict):
            raise RuntimeError("分享内容无效")
        data = dict(snapshot)
        data["v"] = int(data.get("v") or 1)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > 1024 * 1024:
            raise RuntimeError("分享内容太大（>1MB）")
        now = time.time()
        with self.shares_lock:
            for sid, rec in list(self.shares.items()):
                if not isinstance(rec, dict) or now - float(rec.get("created") or 0) > 30 * 86400:
                    self.shares.pop(sid, None)
            sid = secrets.token_urlsafe(6)
            while sid in self.shares:
                sid = secrets.token_urlsafe(6)
            self.shares[sid] = {"created": now, "data": data}
            if len(self.shares) > 200:
                keep = sorted(self.shares.items(),
                              key=lambda kv: float((kv[1] or {}).get("created") or 0))[-200:]
                self.shares = dict(keep)
            self._save_shares_locked()
            return sid

    def get_share(self, sid: str) -> Optional[Dict[str, Any]]:
        sid = str(sid or "").strip()
        if not sid:
            return None
        with self.shares_lock:
            rec = self.shares.get(sid)
            if not isinstance(rec, dict):
                return None
            if time.time() - float(rec.get("created") or 0) > 30 * 86400:
                self.shares.pop(sid, None)
                self._save_shares_locked()
                return None
            data = rec.get("data")
            return dict(data) if isinstance(data, dict) else None

    # ---- presence: 每端本地的表/波显示集合（删除提示用） ----
    def presence_add(self):
        with self.presence_lock:
            used = {p.get("no") for p in self.presence.values()}
            no = 1
            while no in used:
                no += 1
            cid = "c%d" % no
            self.presence[cid] = {"id": cid, "no": no, "visible": [], "layout": {}, "label": "", "last": time.monotonic()}
            return cid, no

    def presence_remove(self, cid: str) -> None:
        with self.presence_lock:
            self.presence.pop(cid, None)

    def presence_update(self, cid: str, visible, layout=None, label=None) -> bool:
        with self.presence_lock:
            p = self.presence.get(cid)
            if not p:
                return False
            new = [str(x) for x in (visible or [])][:256]
            new_layout = _clean_view_layout(layout)
            new_label = str(label or "")[:32]
            changed = (new != p.get("visible") or new_layout != p.get("layout")
                       or (new_label and new_label != p.get("label")))
            p["visible"] = new
            p["layout"] = new_layout
            if new_label:
                p["label"] = new_label
            p["last"] = time.monotonic()
            return changed

    def presence_payload(self):
        now = time.monotonic()
        with self.presence_lock:
            for cid, p in list(self.presence.items()):
                if now - p.get("last", 0) > 15:
                    del self.presence[cid]
            return [
                {"id": p["id"], "no": p["no"],
                 "label": p.get("label") or "",
                 "visible": list(p.get("visible") or []),
                 "layout": p.get("layout") or {}}
                for p in sorted(self.presence.values(), key=lambda x: x["no"])
            ]

    def _apply_profile_meta(self, meta: Dict[str, Any]) -> None:
        self.profile = dict(meta or {})
        src = (meta or {}).get("source") or {}
        axf = profiles.host_path(str(src.get("axf") or ""))
        if axf:
            self.axf = axf
        self.header = profiles.host_path(str(src.get("header") or ""))
        self.arch = "riscv" if str((meta or {}).get("arch") or "").lower() == "riscv" else "cw32"
        self.mcu = str((meta or {}).get("mcu") or "")

    def _init_profile(self, args) -> None:
        try:
            profiles.ensure(self.profiles_root)
            pid = profiles.get_active(self.profiles_root)
            if not pid:
                return
            meta = profiles.read_profile(pid, self.profiles_root)
            if meta is None:
                return
            self._apply_profile_meta(meta)
            if getattr(args, "signals", ""):
                # 兼容旧用法: --signals 显式指定符号表时不动它
                self.add_log("使用 --signals 指定的符号表（机型连接参数仍生效）")
                return
            self.signals_path = profiles.signals_path(pid, self.profiles_root)
        except Exception as exc:
            self.profile_error = str(exc)

    def profile_summary(self) -> Dict[str, Any]:
        meta = self.profile or {}
        if not meta:
            return {}
        out = profiles.summary(meta, self.profiles_root)
        out["active"] = True
        return out

    def profiles_payload(self) -> Dict[str, Any]:
        """机型列表。**缓存 2s**：status_payload 每秒调用，读 12 个 profile.json
        实测 8ms；任何机型写操作后调 ``_invalidate_profiles_cache()``。"""
        now = time.monotonic()
        cache = getattr(self, "_profiles_cache", None)
        if cache is not None and now < cache[0]:
            return copy.deepcopy(cache[1])
        index = profiles.load_index(self.profiles_root)
        items = [profiles.summary(m, self.profiles_root)
                 for m in profiles.list_profiles(self.profiles_root)]
        active = str((self.profile or {}).get("id") or index.get("active") or "")
        for it in items:
            it["active"] = it["id"] == active
        out = {"schema": index.get("schema", 1), "active": active, "items": items,
               "error": self.profile_error}
        self._profiles_cache = (now + 2.0, copy.deepcopy(out))
        return out

    def _invalidate_profiles_cache(self) -> None:
        self._profiles_cache = None

    def machines_payload(self) -> Dict[str, Any]:
        """机型目录 + 每个机型绑定了哪些调试器（分层模型的联系视图）。"""
        data = self.profiles_payload()
        manager = getattr(self, "manager", None)
        sources = list(manager.sources.values()) if manager is not None else []
        for item in data.get("items") or []:
            pid = str(item.get("id") or "")
            item["bindings"] = [
                inst.status() for inst in sources
                if str(inst.profile_id or "") == pid
            ]
        data["primary"] = manager.primary_id if manager is not None else ""
        # 未绑定机型的调试器也列出来，页面可以提示“这颗调试器空闲/可绑”
        bound_ids = {str(inst.profile_id or "") for inst in sources}
        data["unbound_debuggers"] = [
            inst.status() for inst in sources
            if not str(inst.profile_id or "") or str(inst.profile_id) not in {
                str(x.get("id") or "") for x in data.get("items") or []
            }
        ]
        data["bound_machines"] = sorted(x for x in bound_ids if x)
        return data

    def profile_config_payload(self, pid: str = "") -> Dict[str, Any]:
        """GET /api/profiles/config?id=<ID>：只读某机型已保存的 config.json。"""
        pid = str(pid or (self.profile or {}).get("id") or "").strip()
        if not pid:
            raise RuntimeError("未指定机型")
        meta = profiles.read_profile(pid, self.profiles_root)
        if meta is None:
            raise RuntimeError("未知机型: %s" % pid)
        saved = profiles.read_config(pid, self.profiles_root)
        cfg = saved.get("config") if isinstance(saved.get("config"), dict) else {}
        return {"ok": True, "profile": pid, "config": cfg,
                "saved_at": str(saved.get("saved_at") or "")}

    def switch_profile(self, pid: str) -> Dict[str, Any]:
        pid = str(pid or "").strip()
        meta = profiles.read_profile(pid, self.profiles_root)
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        data = profiles.load_catalog(pid, self.profiles_root)
        if data is None:
            data = profiles.build_catalog(meta)
            profiles.save_catalog(pid, data, self.profiles_root)
            meta = profiles.apply_counts(meta, data)
            meta = profiles.write_profile(meta, self.profiles_root)
        manager = getattr(self, "manager", None)
        was_connected = False
        still_connected = False
        switched_source = ""
        bound = False
        auto_bound = False
        if manager is not None:
            # 机型绑定调试器：优先用目标机型自己的绑定；没有绑定时先挑空闲
            # 调试器，再退化为“把当前调试器绑到目标机型”（只改这一个绑定）。
            inst, auto_bound = manager.pick_source_for_machine(pid)
            if inst is not None:
                bound = True
                was_connected = bool(inst.connected)
                switched_source = inst.id
                # 先把“当前绑定”指到目标机型自己的源，再只换符号（不重连）。
                if manager.primary_id != inst.id:
                    manager.primary_id = inst.id
                manager.switch_profile(inst.id, pid, reconnect=False)
                manager._save_workspace()
                manager._sync_app_primary()
                self.catalog = inst.catalog
                self.profile = inst.profile
                self.arch = inst.arch
                self.mcu = inst.mcu
                self.signals_path = profiles.signals_path(pid, self.profiles_root)
                self.chip = inst.chip
                still_connected = bool(inst.connected and inst.backend is not None)
            else:
                # 目标机型没有可用绑定：只切“机型视图”，不碰任何调试器。
                was_connected = any(
                    s.connected and s.backend is not None
                    for s in manager.sources.values())
                self._apply_profile_meta(meta)
                self.signals_path = profiles.signals_path(pid, self.profiles_root)
                with self.catalog_lock:
                    self.catalog = data
                self.chip = None
                still_connected = was_connected
                switched_source = manager.primary_id
        else:
            # 旧单源路径没有绑定层：目标 cfg 可能变了，仍按老行为断开。
            was_connected = self.source is not None
            self.disconnect()
            self.chip = None
            self.catalog_error = ""
            self._apply_profile_meta(meta)
            self.signals_path = profiles.signals_path(pid, self.profiles_root)
            with self.catalog_lock:
                self.catalog = data
            self.restore_sampler_for_profile()
        profiles.set_active(pid, self.profiles_root)
        self._invalidate_profiles_cache()
        saved = profiles.read_config(pid, self.profiles_root)
        self.add_log("切换机型: %s（%d 变量 / %d 外设）%s"
                     % (pid, len(data.get("variables") or []),
                        len(data.get("peripherals") or []),
                        "，保持调试器连接" if still_connected else
                        ("，该机型未绑定调试器" if manager is not None and not bound
                         else "")))
        return {
            "ok": True,
            "profile": profiles.summary(meta, self.profiles_root),
            "profiles": self.profiles_payload(),
            "catalog": data,
            "config": saved.get("config") if isinstance(saved.get("config"), dict) else {},
            "config_saved_at": str(saved.get("saved_at") or ""),
            "was_connected": was_connected,
            # 页面据此提示“已切换，采样未中断”或“该机型未绑定调试器”。
            "still_connected": still_connected,
            "bound": bound,
            "auto_bound": auto_bound,
            "source": switched_source,
        }

    def _filter_machine_config(self, cfg: Dict[str, Any], pid: str) -> Dict[str, Any]:
        """从机型 config 中剔除不属于该机型的源通道，并迁移旧 default:: 前缀。

        config.json 是“机型工程”，而屏幕是“多源工作区”。两者混用时，N32G003
        当前源旁边挂着 SPEED 源，自动保存会把 speed::motor.rpm 一并写进
        profiles/N32G003/config.json，下次切机型就会凭空多出一路 [SPEED] rpm。
        这里按 source -> profile 归属过滤；default / 无 source 的旧存档放行。

        旧单源存档用 ``default::lcd.page`` 这种 key（当时没有多源 id）。现在
        工作区里的源叫 speed / n32g003 / ...，不迁移就会在“已选择”里多出一组
        “源已移除 · [default] lcd.page”，和图例里的 [SPEED] lcd.page 重复。
        能唯一确定“绑定该机型的源”时，把 default 前缀改写成该源 id。
        """
        manager = getattr(self, "manager", None)
        sources = dict(getattr(manager, "sources", {}) or {}) if manager is not None else {}
        if not sources:
            return cfg
        rows = cfg.get("rows") if isinstance(cfg.get("rows"), list) else cfg.get("signals")
        if not isinstance(rows, list):
            return cfg

        def profile_of(inst: Any) -> str:
            return str(getattr(inst, "profile_id", "")
                       or (getattr(inst, "profile", {}) or {}).get("id") or "")

        def source_of(row: Any) -> str:
            if not isinstance(row, dict):
                return ""
            sid = str(row.get("source") or "")
            if sid:
                return sid
            key = str(row.get("key") or row.get("id") or "")
            return key.split("::", 1)[0] if "::" in key else ""

        # 只有不存在真的叫 default 的源时，才把 legacy default 映射到绑定机型的源。
        default_sid = ""
        if "default" not in sources:
            default_sid = next((sid for sid, inst in sources.items()
                                if profile_of(inst) == pid), "")
            if not default_sid and pid in sources:
                default_sid = pid

        def remap_value(value: Any) -> Any:
            text = str(value or "")
            if default_sid and text.startswith("default::"):
                return default_sid + text[len("default"):]
            return value

        def normalize_row(row: Any) -> Tuple[Any, bool]:
            if not isinstance(row, dict) or not default_sid:
                return row, False
            if source_of(row) not in ("", "default"):
                return row, False
            out = None
            for field in ("key", "id"):
                old = row.get(field)
                new = remap_value(old)
                if new != old:
                    if out is None:
                        out = dict(row)
                    out[field] = new
            if str(row.get("source") or "") == "default":
                if out is None:
                    out = dict(row)
                out["source"] = default_sid
            elif not row.get("source"):
                has_new_prefix = any(
                    str(val or "").startswith(default_sid + "::")
                    for val in ((out or row).get("key"), (out or row).get("id")))
                if has_new_prefix:
                    if out is None:
                        out = dict(row)
                    out["source"] = default_sid
            return (out, True) if out is not None else (row, False)

        normalized_rows = []
        migrated = 0
        for row in rows:
            new_row, changed = normalize_row(row)
            normalized_rows.append(new_row)
            if changed:
                migrated += 1

        def belongs(row: Any) -> bool:
            sid = source_of(row)
            if not sid or sid == "default":
                return True
            inst = sources.get(sid)
            if inst is None:
                return False
            prof = profile_of(inst)
            return (prof == pid) if prof else (sid == pid)

        kept = [row for row in normalized_rows if belongs(row)]
        dropped = len(normalized_rows) - len(kept)
        if not dropped and not migrated:
            return cfg
        out = dict(cfg)
        out["rows" if isinstance(cfg.get("rows"), list) else "signals"] = kept
        if isinstance(cfg.get("virtuals"), list):
            def remap_virtual(v: Any) -> Any:
                if not isinstance(v, dict) or not default_sid:
                    return v
                ids = v.get("sourceIds")
                if not isinstance(ids, list):
                    return v
                new_ids = [remap_value(x) for x in ids]
                if new_ids == ids:
                    return v
                vv = dict(v)
                vv["sourceIds"] = new_ids
                return vv

            gone = {
                str(row.get("key") or row.get("id") or "")
                for row in normalized_rows if isinstance(row, dict)
            } - {
                str(row.get("key") or row.get("id") or "")
                for row in kept if isinstance(row, dict)
            }
            out["virtuals"] = [
                v for v in (remap_virtual(x) for x in cfg["virtuals"])
                if not isinstance(v, dict)
                or not (set(map(str, v.get("sourceIds") or [])) & gone)
            ]
        log = getattr(self, "add_log", None)
        if callable(log):
            log("机型配置归一化: %s 丢弃跨源 %d 行 / 迁移 default 前缀 %d 行"
                % (pid, dropped, migrated))
        return out

    def save_profile_config(self, payload: Dict[str, Any],
                            manual: bool = False) -> Dict[str, Any]:
        meta = self.profile or {}
        pid = str(meta.get("id") or "")
        if not pid:
            raise RuntimeError("当前没有激活的机型")
        cfg = payload.get("config")
        if not isinstance(cfg, dict):
            cfg = {k: v for k, v in payload.items() if k not in ("config",)}
        cfg = App._filter_machine_config(self, cfg, pid)
        saved = profiles.save_config(pid, cfg, self.profiles_root)
        # 把这套配置绑到当前录制会话：历史会话靠它还原“当时录的固定波形”
        rc = getattr(self, "record_cache", None)
        if rc is not None:
            try:
                rc.set_config(cfg, pid)
            except Exception as exc:
                self.add_log("缓存绑定配置失败: %s" % exc)
        if manual:
            self.add_log("已保存工程配置: %s（%s）" % (pid, saved.get("saved_at")))
        return {"ok": True, "profile": pid, "saved_at": saved.get("saved_at"),
                "bytes": len(json.dumps(cfg, ensure_ascii=False))}

    def build_profile(self, pid: str) -> Dict[str, Any]:
        pid = str(pid or (self.profile or {}).get("id") or "").strip()
        if not pid:
            raise RuntimeError("未指定机型")
        self._invalidate_profiles_cache()
        res = profiles.rebuild(pid, self.profiles_root)
        if pid == str((self.profile or {}).get("id") or ""):
            self._apply_profile_meta(res["profile"])
            with self.catalog_lock:
                self.catalog = res["catalog"]
            self.restore_sampler_for_profile()
        self.add_log("已重建机型符号: %s（%d 变量 / %d 外设）"
                     % (pid, res["counts"].get("variables", 0),
                        res["counts"].get("peripherals", 0)))
        return {"ok": True, "profile": profiles.summary(res["profile"], self.profiles_root),
                "profiles": self.profiles_payload(),
                "catalog": res["catalog"] if pid == (self.profile or {}).get("id") else None,
                "counts": res["counts"]}

    def create_profile(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """复制当前（或指定）机型，作为「新建机型」的快捷入口。"""
        name = str(payload.get("name") or "").strip()
        if not name:
            raise RuntimeError("请填写新机型名称")
        base = str(payload.get("base") or (self.profile or {}).get("id") or "").strip()
        if base and profiles.read_profile(base, self.profiles_root) is None:
            raise RuntimeError("源机型不存在: %s" % base)
        meta = profiles.create_profile(name, self.profiles_root, base=base)
        pid = str(meta.get("id") or "")
        try:
            res = self.switch_profile(pid)
        except Exception:
            try:
                profiles.delete_profile(pid, self.profiles_root)
            except Exception:
                pass
            raise
        res.update({"ok": True, "created": True})
        cat = res.get("catalog") or {}
        res["counts"] = {
            "variables": len(cat.get("variables") or []),
            "peripherals": len(cat.get("peripherals") or []),
        }
        self.add_log("已新建机型（复制 %s）: %s" % (base or "—", pid))
        return res

    # ---- 日志 ----
    def add_log(self, line: str) -> None:
        line = line.rstrip()
        if not line:
            return
        self.log.append(line)
        if self.args.verbose:
            print("[scope] " + line, flush=True)

    # ---- 目录 ----
    def _apply_annotations(self, data: Dict[str, Any]) -> int:
        """把 <ID>/annotations.json（或 signals.json 同级 annotations.json）合并进目录。

        desc 是人工/源码注释，不属于 gen_signals 生成物；单独文件保证
        “导入 AXF / 从 AXF 重新生成”不会把它覆盖。
        """
        try:
            if self.profile:
                pid = str(self.profile.get("id") or "")
                if pid:
                    return profiles.apply_annotations(
                        data, profiles.load_annotations(pid, self.profiles_root))
            ann_path = os.path.join(os.path.dirname(self.signals_path), "annotations.json")
            if os.path.isfile(ann_path):
                with open(ann_path, "r", encoding="utf-8") as f:
                    ann = json.load(f)
                return profiles.apply_annotations(data, ann if isinstance(ann, dict) else {})
        except Exception as exc:
            self.add_log("合并变量注释失败: %s" % exc)
        return 0

    def _demo_catalog_path(self) -> str:
        """仿真演示符号表路径（profiles/demo/<机型>.signals.json）。

        没有任何真实符号表时用它兜底，让新用户连仿真就能看到曲线。
        地址是假的，不能用于实机。"""
        pid = str((self.profile or {}).get("id") or "")
        if not pid:
            return ""
        path = os.path.join(self.profiles_root, "demo", "%s.signals.json" % pid)
        return path if os.path.isfile(path) else ""

    def load_catalog(self, auto_regen: bool = True) -> None:
        with self.catalog_lock:
            data = None
            try:
                if os.path.isfile(self.signals_path):
                    with open(self.signals_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
            except Exception as exc:
                self.catalog_error = "读取 signals.json 失败: %s" % exc
            # 只有在 signals.json 完全缺失时才自动生成。不能因为 AXF 比 JSON 新
            # 就在启动时静默重建：板子里跑的可能是旧固件，地址会整体错位。
            # 固件更新后用“导入 AXF”或“从当前 AXF 重新生成”显式操作。
            need = data is None
            if need and auto_regen and os.path.isfile(self.axf):
                try:
                    data = self.regenerate_catalog()
                except Exception as exc:
                    self.catalog_error = "自动生成信号表失败: %s" % exc
                    self.add_log(self.catalog_error)
            if data is None:
                # 该机型还没有真实符号表（新 clone / 没导入过 AXF）。
                # 回退到 profiles/demo/ 的仿真演示表，保证连仿真就能看到曲线；
                # 日志里明确标注，避免被误当成真实固件符号。
                demo = self._demo_catalog_path()
                if demo:
                    try:
                        with open(demo, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        self.add_log("未找到机型符号表，已使用仿真演示符号表: %s"
                                     % os.path.basename(demo))
                    except Exception as exc:
                        self.add_log("读取演示符号表失败: %s" % exc)
            if data is None:
                data = {"meta": {}, "variables": [], "peripherals": [],
                        "defaults": [], "stall": {}}
            self._apply_annotations(data)
            self.catalog = data
            self.add_log("信号表: %d 个变量 / %d 个外设 (%s)"
                         % (len(data.get("variables", [])), len(data.get("peripherals", [])),
                            data.get("meta", {}).get("generated_at", "?")))

    def regenerate_catalog(self) -> Dict[str, Any]:
        try:
            import gen_signals  # 同目录, 依赖 pyelftools
        except Exception as exc:
            raise RuntimeError("需要 pyelftools 才能从 AXF 生成信号表: %s" % exc)
        if self.profile:
            # 机型工程: 头文件 / SVD / RAM 范围 / 默认信号都从 profile.json 来
            data = profiles.build_catalog(self.profile)
            self.profile = profiles.apply_counts(self.profile, data)
            profiles.write_profile(self.profile, self.profiles_root)
        else:
            header = self.header if os.path.isfile(self.header) else ""
            map_path = os.path.join(os.path.dirname(self.axf), "DR2159.map")
            data = gen_signals.build(self.axf, header,
                                     map_path if os.path.isfile(map_path) else None)
        self._apply_annotations(data)
        os.makedirs(os.path.dirname(self.signals_path) or ".", exist_ok=True)
        tmp = self.signals_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, self.signals_path)
        self.add_log("已从 AXF 重建信号表 (%s)" % data.get("meta", {}).get("generated_at"))
        return data

    # ---- 导入 / 机型 ----
    def _write_catalog_file(self, data: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self.signals_path) or ".", exist_ok=True)
        tmp = self.signals_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, self.signals_path)

    def _save_import_file(self, data: bytes, name: str, default: str) -> str:
        """把上传文件落到 imports/（不改原工程目录），返回宿主可读路径。

        **同一份内容只存一次**：按 sha256 查 imports/ 里已有的同名文件，内容一致就
        复用。否则每次“新增信号”都把同一份 AXF 再存一遍（时间戳前缀不同），
        下游就会以为这是新固件，再建出一个 ``xxx-2`` 机型。
        """
        import hashlib
        os.makedirs(self.import_dir, exist_ok=True)
        base = os.path.basename(name or default)
        base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base)[:96] or default
        digest = hashlib.sha256(data).hexdigest()
        try:
            for existing in os.listdir(self.import_dir):
                if not existing.endswith("_" + base):
                    continue
                full = os.path.join(self.import_dir, existing)
                if not os.path.isfile(full) or os.path.getsize(full) != len(data):
                    continue
                try:
                    with open(full, "rb") as f:
                        if hashlib.sha256(f.read()).hexdigest() == digest:
                            return full
                except OSError:
                    continue
        except OSError:
            pass
        stamp = time.strftime("%Y%m%d_%H%M%S") + "_%d" % (time.time_ns() % 1000000)
        path = os.path.join(self.import_dir, stamp + "_" + base)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def _find_profile_by_axf_bytes(self, data: bytes) -> Optional[Dict[str, Any]]:
        """按内容找已指向这份 AXF 的机型（不需要先落盘）。"""
        if not data:
            return None
        import hashlib
        digest = hashlib.sha256(data).hexdigest()
        for meta in profiles.list_profiles(self.profiles_root):
            cand = profiles.host_path(str((meta.get("source") or {}).get("axf") or ""))
            try:
                if cand and os.path.isfile(cand) and os.path.getsize(cand) == len(data):
                    with open(cand, "rb") as f:
                        if hashlib.sha256(f.read()).hexdigest() == digest:
                            return meta
            except OSError:
                continue
        return None

    def _find_profile_by_axf(self, axf_path: str) -> Optional[Dict[str, Any]]:
        """已经有机型指向这份 AXF 时返回它（用于“新增信号”去重）。"""
        want = os.path.normcase(os.path.abspath(profiles.host_path(str(axf_path or ""))))
        for meta in profiles.list_profiles(self.profiles_root):
            src = meta.get("source") or {}
            cand = profiles.host_path(str(src.get("axf") or ""))
            if cand and os.path.normcase(os.path.abspath(cand)) == want:
                return meta
        return None

    def _parse_register_table(self, data: bytes,
                              name: str) -> Tuple[List[Dict[str, Any]], str, str]:
        """解析 .svd / .json 寄存器表，返回 (外设, 来源, 保存路径)."""
        if not data:
            raise RuntimeError("寄存器表文件为空")
        if len(data) > 32 * 1024 * 1024:
            raise RuntimeError("寄存器表文件超过 32MB")
        ext = os.path.splitext(name or "")[1].lower()
        if ext == ".svd":
            path = self._save_import_file(data, name, "table.svd")
            periphs = _svd_peripherals(path)
            source = "svd"
        elif ext == ".json":
            try:
                obj = json.loads(data.decode("utf-8-sig"))
            except Exception as exc:
                raise RuntimeError("JSON 解析失败: %s" % exc)
            periphs = obj.get("peripherals") if isinstance(obj, dict) else obj
            if not isinstance(periphs, list):
                raise RuntimeError("JSON 里没有 peripherals 数组")
            path = self._save_import_file(data, name, "table.json")
            source = "json"
        else:
            raise RuntimeError("寄存器表只支持 .svd / .json")
        if not periphs:
            raise RuntimeError("未解析到外设寄存器，请重新导入 SVD")
        return periphs, source, path

    def _apply_template_peripherals(self, data: Dict[str, Any],
                                    meta: Dict[str, Any]) -> str:
        """AXF/SVD 都没带外设时，按型号补一份内置寄存器模板。"""
        mid = find_mcu_template(str(meta.get("mcu") or ""))
        if not mid:
            return ""
        path = os.path.join(MCU_DIR, mid + ".json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                tpl = json.load(f)
        except Exception:
            return ""
        periphs = tpl.get("peripherals") if isinstance(tpl, dict) else None
        if not isinstance(periphs, list) or not periphs:
            return ""
        data["peripherals"] = periphs
        m = data.setdefault("meta", {})
        m["peripheral_count"] = len(periphs)
        m["register_table"] = mid
        m["register_source"] = "template"
        return mid

    def _catalog_warning(self, data: Dict[str, Any]) -> str:
        if data.get("peripherals"):
            return ""
        return "未解析到外设寄存器；请一起导入 SVD，或稍后单独导入寄存器表"

    def import_catalog(self, axf_bytes: Optional[bytes], axf_name: str,
                       header_bytes: Optional[bytes] = None,
                       header_name: str = "",
                       import_mode: str = "header",
                       table_bytes: Optional[bytes] = None,
                       table_name: str = "",
                       target: str = "update",
                       profile_name: str = "",
                       mcu: str = "",
                       activate: bool = True) -> Dict[str, Any]:
        """导入 AXF/ELF（可选头文件）与寄存器表，可新建机型或更新当前机型.

        target="new"    用上传的 AXF + SVD 建一个新机型并切换过去；
        target="update" 写回当前机型：AXF 重建变量，SVD/JSON 替换寄存器表，
                        并把来源写进 profile.source，重启/重建后仍然生效。
        只传寄存器表（不传 AXF）时只替换当前机型的寄存器表。
        """
        target = "new" if str(target or "").strip().lower() == "new" else "update"
        if target == "new" and not axf_bytes:
            raise RuntimeError("新建机型需要 AXF/ELF（变量与地址来源）")
        if not axf_bytes and not table_bytes:
            raise RuntimeError("请选择 AXF/ELF 或寄存器表")
        gen_signals = None
        if axf_bytes:
            if len(axf_bytes) > 32 * 1024 * 1024:
                raise RuntimeError("AXF 太大（>32MB）")
            if not axf_bytes.startswith(b"\x7fELF"):
                raise RuntimeError("不是 ELF/AXF 文件（缺少 \x7fELF 头）")
            try:
                import gen_signals  # noqa: F811  (延迟导入，只有解析 AXF 才需要)
            except Exception as exc:
                raise RuntimeError("需要 pyelftools 才能解析 AXF: %s" % exc)
        axf_path = self._save_import_file(axf_bytes, axf_name, "import.axf") if axf_bytes else ""
        header_path = self._save_import_file(header_bytes, header_name, "import.h") if header_bytes else ""
        periphs: Optional[List[Dict[str, Any]]] = None
        table_source = ""
        table_path = ""
        if table_bytes:
            periphs, table_source, table_path = self._parse_register_table(table_bytes, table_name)

        # ---------------------------------------------------------------- 新建机型
        if target == "new":
            # 同一份 AXF 已经是某个机型的来源：不建重复机型，改为更新那个机型。
            # “复制机型”请走 profiles/create（base=...），那是显式要一份副本。
            existing = self._find_profile_by_axf_bytes(axf_bytes or b"")
            # 同一份 AXF 永远复用（要副本请用“复制当前机型”/profiles/create），
            # 否则每次编译后重新导入都会堆出 xxx-2/-3 重复机型。
            if existing is not None:
                pid0 = str(existing.get("id") or "")
                self.add_log("AXF 已属于机型 %s，复用它而不是新建重复机型" % pid0)
                meta0 = dict(existing)
                saved0 = profiles.read_config(pid0, self.profiles_root)
                res0 = {
                    "ok": True, "created": False, "reused_profile": True,
                    "profile": profiles.summary(meta0, self.profiles_root),
                    "profiles": self.profiles_payload(),
                    "catalog": profiles.load_catalog(pid0, self.profiles_root) or {},
                    "config": saved0.get("config") if isinstance(saved0.get("config"), dict) else {},
                    "config_saved_at": str(saved0.get("saved_at") or ""),
                    "was_connected": False,
                    "counts": dict(meta0.get("counts") or {}),
                }
                if activate:
                    res0.update(self.switch_profile(pid0))
                    res0["created"] = False
                return res0
            info = gen_signals.inspect_elf(axf_path)  # type: ignore[union-attr]
            svd_path = table_path if table_source == "svd" else ""
            svd_meta = gen_signals.svd_info(svd_path) if svd_path else {}  # type: ignore[union-attr]
            mcu_name = str(mcu or "").strip() or str(svd_meta.get("name") or "").strip()
            if not mcu_name and header_path:
                mcu_name = gen_signals.infer_mcu(  # type: ignore[union-attr]
                    str(info.get("machine") or ""), header_path)
            raw_name = (os.path.splitext(os.path.basename(table_name or axf_name or ""))[0])
            raw_name = re.sub(r"^\d{8}_\d{6}(?:_\d+)?_", "", raw_name).strip()
            name = str(profile_name or "").strip() or mcu_name or raw_name or "机型"
            src = {
                "axf": axf_path,
                "header": header_path,
                "svd": svd_path,
                "map": "",
                "table": table_path if table_source == "json" else "",
            }
            seed = {
                "name": name,
                "mcu": mcu_name or name,
                "arch": str(info.get("arch") or "cw32"),
                "core": str(info.get("core") or ""),
                "ram": info.get("ram") or [],
                "target": auto_target_cfg(mcu_name or name),
                "source": src,
                "defaults": [],
                "stall": {},
                "note": "从 %s 导入" % os.path.basename(table_name or axf_name or "AXF"),
            }
            meta = profiles.create_profile(name, self.profiles_root, meta=seed)
            pid = str(meta.get("id") or "")
            try:
                data = profiles.build_catalog(meta, self.profiles_root)
                if not data.get("peripherals"):
                    self._apply_template_peripherals(data, meta)
                profiles.save_catalog(pid, data, self.profiles_root)
                meta = profiles.apply_counts(meta, data)
                meta = profiles.write_profile(meta, self.profiles_root)
            except Exception:
                # 导入失败不要把半成品机型留在列表里
                try:
                    profiles.delete_profile(pid, self.profiles_root)
                except Exception:
                    pass
                raise
            warning = self._catalog_warning(data)
            if activate:
                try:
                    res = self.switch_profile(pid)
                except Exception:
                    try:
                        profiles.delete_profile(pid, self.profiles_root)
                    except Exception:
                        pass
                    raise
            else:
                res = {
                    "ok": True,
                    "profile": profiles.summary(meta, self.profiles_root),
                    "profiles": self.profiles_payload(),
                    "catalog": data,
                    "config": {},
                    "config_saved_at": "",
                    "was_connected": False,
                }
            res.update({
                "ok": True,
                "created": True,
                "counts": {
                    "variables": len(data.get("variables") or []),
                    "peripherals": len(data.get("peripherals") or []),
                },
                "profile": profiles.summary(meta, self.profiles_root),
                "profiles": self.profiles_payload(),
                "warning": warning,
                "source": {k: os.path.basename(str(v or "")) for k, v in src.items() if v},
            })
            self.add_log("已新建机型: %s（%d 变量 / %d 外设）" % (
                pid, len(data.get("variables") or []),
                len(data.get("peripherals") or [])))
            return res

        # ---------------------------------------------------------------- 更新当前机型
        prof = dict(self.profile or {})
        if not prof:
            raise RuntimeError("当前没有激活的机型；请选择『新建机型』")
        pid = str(prof.get("id") or "")
        src = dict(prof.get("source") or {})
        base_mcu = str(prof.get("mcu") or "")
        info = gen_signals.inspect_elf(axf_path) if (axf_path and gen_signals) else {}
        new_mcu = _svd_device_name(table_path) if table_source == "svd" else ""

        if header_path:
            src["header"] = header_path
            src["svd"] = ""
            src["table"] = ""
        if table_bytes:
            if table_source == "svd":
                src["svd"] = table_path
                src["header"] = ""
                src["table"] = ""
            else:
                src["table"] = table_path
                src["header"] = ""
                src["svd"] = ""
        if axf_path:
            src["axf"] = axf_path
        prof["source"] = src

        # 换芯片时清掉旧机型的默认信号/堵转判定，避免指向不存在的变量。
        # 只有同时导入 AXF 时才动型号：只换寄存器表不应改变当前固件的变量/型号。
        if axf_path and info:
            if new_mcu and new_mcu.upper() != base_mcu.upper():
                prof["mcu"] = new_mcu
                prof["defaults"] = []
                prof["stall"] = {}
            arch = str(info.get("arch") or "")
            if arch:
                prof["arch"] = arch
                if info.get("core"):
                    prof["core"] = str(info.get("core") or "")
            if info.get("ram"):
                prof["ram"] = info["ram"]

        # 只导入寄存器表：不动变量/地址，只替换外设并记住来源
        if not axf_path:
            with self.catalog_lock:
                self.catalog["peripherals"] = periphs or []
                cm = self.catalog.setdefault("meta", {})
                cm["peripheral_count"] = len(periphs or [])
                cm["register_table"] = os.path.basename(table_name or "")
                cm["register_source"] = table_source
                self._write_catalog_file(self.catalog)
            prof = profiles.apply_counts(prof, self.catalog)
            prof = profiles.write_profile(prof, self.profiles_root)
            self.profile = prof
            self._apply_profile_meta(prof)
            warning = ""
            if new_mcu and base_mcu and new_mcu.upper() != base_mcu.upper():
                warning = ("SVD 型号 %s 与当前机型 %s 不一致；已只替换寄存器表，"
                           "变量仍来自当前 AXF。若要换芯片，请用『新建机型』。"
                           % (new_mcu, base_mcu))
                self.add_log(warning)
            self.add_log("寄存器表已导入: %s (%d 外设, 来源 %s)" % (
                os.path.basename(table_name or ""), len(periphs or []), table_source))
            return {
                "ok": True,
                "created": False,
                "catalog": self.catalog,
                "counts": {
                    "peripherals": len(self.catalog.get("peripherals") or []),
                    "variables": len(self.catalog.get("variables") or []),
                },
                "profile": profiles.summary(prof, self.profiles_root),
                "profiles": self.profiles_payload(),
                "source": table_source,
                "warning": warning,
                "mode": import_mode,
            }

        # AXF 重建变量；新 SVD/头文件/JSON 表都已写进 profile.source
        data = profiles.build_catalog(prof, self.profiles_root)
        if not data.get("peripherals"):
            tpl = self._apply_template_peripherals(data, prof)
            old = self.catalog.get("peripherals") or []
            if not tpl and old:
                data["peripherals"] = list(old)
                cm = data.setdefault("meta", {})
                cm["peripheral_count"] = len(old)
                oldm = self.catalog.get("meta") or {}
                if oldm.get("register_table"):
                    cm["register_table"] = oldm["register_table"]
                    cm["register_source"] = oldm.get("register_source", "")
        self._apply_annotations(data)
        profiles.save_catalog(pid, data, self.profiles_root)
        prof = profiles.apply_counts(prof, data)
        prof = profiles.write_profile(prof, self.profiles_root)
        self.profile = prof
        self._apply_profile_meta(prof)
        self.signals_path = profiles.signals_path(pid, self.profiles_root)
        with self.catalog_lock:
            self.catalog = data
        profiles.set_active(pid, self.profiles_root)
        warning = self._catalog_warning(data)
        if warning:
            self.add_log(warning)
        self.add_log("已导入 AXF: %s (%d 变量 / %d 外设)" % (
            os.path.basename(axf_name or "axf"),
            len(data.get("variables") or []),
            len(data.get("peripherals") or [])))
        return {
            "ok": True,
            "created": False,
            "catalog": data,
            "counts": {
                "variables": len(data.get("variables") or []),
                "peripherals": len(data.get("peripherals") or []),
            },
            "profile": profiles.summary(prof, self.profiles_root),
            "profiles": self.profiles_payload(),
            "header_used": os.path.basename(header_path) if header_path else "",
            "template_used": "",
            "mode": import_mode,
            "warning": warning,
        }

    def import_register_table(self, data: bytes, name: str) -> Dict[str, Any]:
        """兼容旧接口：只更新外设寄存器表，并把来源写回 profile。"""
        periphs, source, path = self._parse_register_table(data, name)
        with self.catalog_lock:
            self.catalog["peripherals"] = periphs
            meta = self.catalog.setdefault("meta", {})
            meta["peripheral_count"] = len(periphs)
            meta["register_table"] = os.path.basename(name or "")
            meta["register_source"] = source
            self._write_catalog_file(self.catalog)
        if self.profile:
            try:
                prof = dict(self.profile)
                src = dict(prof.get("source") or {})
                if source == "svd":
                    src["svd"] = path
                    src["header"] = ""
                    src["table"] = ""
                else:
                    src["table"] = path
                    src["header"] = ""
                    src["svd"] = ""
                prof["source"] = src
                prof = profiles.apply_counts(prof, self.catalog)
                self.profile = profiles.write_profile(prof, self.profiles_root)
                self._apply_profile_meta(self.profile)
            except Exception:
                pass
        self.add_log("寄存器表已导入: %s (%d 外设, 来源 %s)" % (
            os.path.basename(name or ""), len(periphs), source))
        return {"ok": True, "catalog": self.catalog,
                "counts": {"peripherals": len(periphs),
                           "variables": len(self.catalog.get("variables") or [])},
                "profile": self.profile_summary(),
                "profiles": self.profiles_payload(),
                "source": source}

    def catalog_source_info(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """查询当前/指定机型的源文件路径与存在性（更新 AXF 前先看这里）。"""
        payload = payload or {}
        pid = str(payload.get("profile") or (self.profile or {}).get("id") or "").strip()
        meta = profiles.read_profile(pid, self.profiles_root) if pid else None
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        src = meta.get("source") or {}
        source: Dict[str, str] = {}
        exists: Dict[str, bool] = {}
        for key in ("axf", "header", "svd", "table", "map"):
            raw = str(src.get(key) or "")
            path = resolve_source_path(raw) if raw else ""
            source[key] = path
            exists[key] = bool(path and os.path.isfile(path))
        catalog_meta = self.catalog.get("meta") or {}
        stored_mtime = catalog_meta.get("axf_mtime")
        stored_size = catalog_meta.get("axf_size")
        current_mtime = 0
        current_size = 0
        if exists.get("axf"):
            try:
                current_mtime = int(os.path.getmtime(source["axf"]))
                current_size = int(os.path.getsize(source["axf"]))
            except OSError:
                current_mtime = 0
                current_size = 0
        modified = False
        reason = ""
        try:
            if exists.get("axf") and stored_mtime:
                if current_mtime > int(stored_mtime) + 1:
                    modified, reason = True, "mtime"
                elif stored_size and current_size != int(stored_size):
                    modified, reason = True, "size"
        except (TypeError, ValueError):
            modified, reason = False, ""
        return {
            "ok": True,
            "profile": profiles.summary(meta, self.profiles_root),
            "source": source,
            "exists": exists,
            "counts": dict(meta.get("counts") or {}),
            "updated_at": str(meta.get("updated_at") or ""),
            "axf_mtime": int(stored_mtime) if stored_mtime else 0,
            "axf_size": int(stored_size) if stored_size else 0,
            "current_mtime": current_mtime,
            "current_size": current_size,
            "modified": bool(modified),
            "modified_reason": reason,
        }

    def update_machine_params(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """只改机型属性（arch / target / interface / mcu），不重建符号、不重连。

        target 属于机型：改完以后所有绑定该机型的调试器自动用新 cfg
        （下次连接生效；已连接的会话保持到用户点“重连”）。
        """
        payload = dict(payload or {})
        pid = str(payload.get("profile") or (self.profile or {}).get("id") or "").strip()
        if not pid:
            raise RuntimeError("未指定机型")
        meta = profiles.read_profile(pid, self.profiles_root)
        if meta is None:
            raise RuntimeError("未知机型: %s" % pid)
        changed: Dict[str, Any] = {}
        for key in ("arch", "target", "interface", "mcu"):
            if key not in payload:
                continue
            value = str(payload.get(key) or "").strip()
            if key == "arch":
                value = "riscv" if value.lower() == "riscv" else "cw32"
            if key == "target" and value:
                value = profiles.resolve_target(value, HERE)
            if str(meta.get(key) or "") != value:
                meta[key] = value
                changed[key] = value
        if not changed:
            return {"ok": True, "unchanged": True, "profile": profiles.summary(meta, self.profiles_root),
                    "sources": [s.status() for s in self.manager.sources.values()]}
        profiles.write_profile(meta, self.profiles_root)
        manager = getattr(self, "manager", None)
        touched: List[str] = []
        if manager is not None:
            for inst in manager.sources.values():
                if str(inst.profile_id or "") != pid:
                    continue
                # 已有会话继续用旧 cfg；只更新“下次连接”的参数，不重连。
                for key in ("target", "iface", "arch"):
                    src_key = {"iface": "interface"}.get(key, key)
                    if src_key in changed:
                        inst.connection[key] = changed[src_key]
                        inst.params_by_machine.setdefault(pid, {})[key] = changed[src_key]
                inst.arch = "riscv" if str(meta.get("arch") or "").lower() == "riscv" else "cw32"
                inst.profile = dict(meta)
                if inst.connect_sig is not None:
                    inst.connect_sig = None   # 下次 connect 用新参数，不被幂等命中
                touched.append(inst.id)
            manager._save_workspace()
            manager._broadcast_sources()
        self.add_log("机型调试参数已更新: %s %s（绑定 %s 下次连接生效）"
                     % (pid, ", ".join("%s=%s" % kv for kv in changed.items()),
                        ", ".join(touched) or "无"))
        return {"ok": True, "changed": changed, "rebound_sources": touched,
                "profile": profiles.summary(meta, self.profiles_root),
                "profiles": self.profiles_payload(),
                "sources": [s.status() for s in self.manager.sources.values()]}

    def prune_source_refs(self, source_id: str = "") -> int:
        """清掉机型 config/sampler 里指向“已删除/不存在”源的通道行。

        删除源只删 workspace 里的绑定；profiles/<机型>/config.json 和
        sampler.json 里仍留着 `source: "tcl"` 的行，页面每次启动都会还原成
        “源已移除 · N 路”的幽灵条目。这里按当前有效源集合裁剪。
        """
        sid = str(source_id or "")
        valid = {str(x) for x in self.manager.sources}
        valid.update({"", "default", "__virtual__"})
        # 每个源当前符号表里的通道名：用来清掉“源还在、名字已不属于该机型”的行
        # （历史 _default_signals 兜底写进来的测试固件通道）。
        valid_names: Dict[str, set] = {}
        for _sid, _inst in self.manager.sources.items():
            names = set()
            for v in ((_inst.catalog or {}).get("variables") or []):
                n = str(v.get("name") or v.get("id") or "")
                if n:
                    names.add(n)
            for p in ((_inst.catalog or {}).get("peripherals") or []):
                for r in (p.get("regs") or []):
                    ln = "%s.%s" % (p.get("name") or "", r.get("name") or "")
                    names.add(ln)
                    for b in (r.get("bits") or []):
                        names.add("%s.%s" % (ln, b.get("name") or ""))
            if names:
                valid_names[str(_sid)] = names
        removed = 0

        def keep(row: Dict[str, Any]) -> bool:
            if not isinstance(row, dict):
                return False
            src = str(row.get("source") or "")
            if not src:
                # 老存档只有 id/key 里的 "源::通道" 前缀
                raw = str(row.get("key") or row.get("id") or "")
                src = raw.split("::", 1)[0] if "::" in raw else ""
            if src in valid:
                names = valid_names.get(src)
                if names:
                    local = str(row.get("name") or row.get("localId") or "")
                    if local and local not in names:
                        return False   # 不属于该源当前符号表
                return True
            if sid and src != sid:
                return True          # 定向删除时，别的引用不动
            return False

        try:
            metas = profiles.list_profiles(self.profiles_root)
        except Exception:
            metas = []
        for meta in metas:
            pid = str(meta.get("id") or "")
            if not pid:
                continue
            try:
                cfg_wrap = profiles.read_config(pid, self.profiles_root)
                cfg = cfg_wrap.get("config") if isinstance(cfg_wrap, dict) else None
                if isinstance(cfg, dict):
                    changed = False
                    for key in ("rows", "signals"):
                        rows = cfg.get(key)
                        if not isinstance(rows, list) or not rows:
                            continue
                        kept = [r for r in rows if keep(r)]
                        if len(kept) != len(rows):
                            cfg[key] = kept
                            removed += len(rows) - len(kept)
                            changed = True
                    if changed:
                        profiles.save_config(pid, cfg, self.profiles_root)
            except Exception as exc:
                self.add_log("清理机型 %s 的失效源引用失败: %s" % (pid, exc))
            # sampler.json 同样可能残留
            try:
                path = self._sampler_state_path(pid)
                if os.path.isfile(path):
                    with open(path, "r", encoding="utf-8-sig") as f:
                        state = json.load(f)
                    sigs = state.get("signals") if isinstance(state, dict) else None
                    if isinstance(sigs, list) and sigs:
                        kept = [r for r in sigs if keep(r)]
                        if len(kept) != len(sigs):
                            state["signals"] = kept
                            removed += len(sigs) - len(kept)
                            with open(path, "w", encoding="utf-8") as f:
                                json.dump(state, f, ensure_ascii=False,
                                          separators=(",", ":"))
            except Exception:
                pass
        if removed:
            self._invalidate_profiles_cache()
            self.add_log("清理失效源引用: %d 行" % removed)
        return removed


        """只替换机型的寄存器表（SVD/JSON），AXF 变量与地址保持不变。

        原子操作：先写 profile，重建符号表；重建失败就回滚原 profile，
        避免出现“点一下寄存器表，整页变量都没了”。
        """
        payload = dict(payload or {})
        pid = str(payload.get("profile") or (self.profile or {}).get("id") or "").strip()
        path = str(payload.get("path") or "").strip()
        if not pid:
            raise RuntimeError("当前没有激活机型，请用 profile 指定")
        if not path or not os.path.isfile(path):
            raise RuntimeError("寄存器表文件不存在: %s" % (path or "?"))
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".svd", ".json"):
            raise RuntimeError("只支持 .svd 或 .json 寄存器表")
        old_meta = profiles.read_profile(pid, self.profiles_root)
        if old_meta is None:
            raise RuntimeError("未知机型: %s" % pid)
        meta = dict(old_meta)
        src = dict(meta.get("source") or {})
        if ext == ".svd":
            src["svd"] = path
            src["table"] = ""
        else:
            src["table"] = path
            src["svd"] = ""
        meta["source"] = src
        profiles.write_profile(meta, self.profiles_root)
        self._invalidate_profiles_cache()
        try:
            res = self.build_profile(pid)
        except Exception as exc:
            # 回滚：原配置和原符号表都还在
            profiles.write_profile(old_meta, self.profiles_root)
            self._invalidate_profiles_cache()
            raise RuntimeError("寄存器表未能应用（已保留原配置）: %s" % exc)
        # 非激活机型：同步它的绑定源目录
        if pid != str((self.profile or {}).get("id") or ""):
            for inst in self.manager.sources.values():
                if str(inst.profile_id or "") == pid:
                    try:
                        self.manager._load_profile_for(inst)
                    except Exception:
                        pass
            self.manager._apply_signals(
                self.manager._flat_signals(), self.manager._fusion_rate(), persist=True)
            self.manager._broadcast_sources()
        return {"ok": True,
                "profile": profiles.summary(
                    profiles.read_profile(pid, self.profiles_root), self.profiles_root),
                "profiles": self.profiles_payload(),
                "catalog": res.get("catalog"),
                "counts": res.get("counts")}

    def preview_catalog(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """导入 AXF 前预览：变量数、现有通道的地址变化/丢失。

        直接覆盖 AXF 很危险：新固件变量顺序一变，`motor.rpm` 可能从
        0x...144 挪到 0x...140，页面继续读旧地址就会得到 876968 这种怪值。
        这里先对比，前端确认后再真正应用。
        """
        payload = dict(payload or {})
        pid = str(payload.get("profile") or (self.profile or {}).get("id") or "").strip()
        axf = resolve_source_path(str(payload.get("axf") or "").strip())
        if not axf or not os.path.isfile(axf):
            raise RuntimeError("AXF 文件不存在: %s" % (axf or "?"))
        meta = profiles.read_profile(pid, self.profiles_root) if pid else None
        if meta is None:
            raise RuntimeError("未知机型: %s" % (pid or "?"))
        header = str((meta.get("source") or {}).get("header") or "")
        try:
            import gen_signals
            cat = gen_signals.build(axf, header)
        except Exception as exc:
            raise RuntimeError("解析 AXF 失败: %s" % exc)
        variables = {str(v.get("name") or ""): v for v in (cat.get("variables") or [])}
        moved: List[Dict[str, Any]] = []
        missing: List[str] = []
        try:
            cfg = (profiles.read_config(pid, self.profiles_root).get("config") or {})
        except Exception:
            cfg = {}
        for row in (cfg.get("rows") or cfg.get("signals") or []):
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or row.get("localId") or "")
            if not name:
                continue
            var = variables.get(name)
            if var is None:
                missing.append(name)
                continue
            try:
                old_addr = int(row.get("addr"))
                new_addr = int(var.get("addr"))
            except (TypeError, ValueError):
                continue
            if old_addr != new_addr:
                moved.append({"name": name, "from": old_addr, "to": new_addr})
        return {"ok": True,
                "counts": {"variables": len(variables),
                           "peripherals": len(cat.get("peripherals") or [])},
                "moved": moved[:40], "missing": missing[:40],
                "mcu": str((cat.get("meta") or {}).get("mcu") or "")}

    def apply_register_table(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """只替换机型的寄存器表（SVD/JSON），AXF 变量与地址保持不变。

        原子操作：先写 profile，重建符号表；重建失败就回滚原 profile，
        避免出现“点一下寄存器表，整页变量都没了”。
        """
        payload = dict(payload or {})
        pid = str(payload.get("profile") or (self.profile or {}).get("id") or "").strip()
        path = str(payload.get("path") or "").strip()
        if not pid:
            raise RuntimeError("当前没有激活机型，请用 profile 指定")
        if not path or not os.path.isfile(path):
            raise RuntimeError("寄存器表文件不存在: %s" % (path or "?"))
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".svd", ".json"):
            raise RuntimeError("只支持 .svd 或 .json 寄存器表")
        old_meta = profiles.read_profile(pid, self.profiles_root)
        if old_meta is None:
            raise RuntimeError("未知机型: %s" % pid)
        meta = dict(old_meta)
        src = dict(meta.get("source") or {})
        if ext == ".svd":
            src["svd"] = path
            src["table"] = ""
        else:
            src["table"] = path
            src["svd"] = ""
        meta["source"] = src
        profiles.write_profile(meta, self.profiles_root)
        self._invalidate_profiles_cache()
        try:
            res = self.build_profile(pid)
        except Exception as exc:
            profiles.write_profile(old_meta, self.profiles_root)
            self._invalidate_profiles_cache()
            raise RuntimeError("寄存器表未能应用（已保留原配置）: %s" % exc)
        if pid != str((self.profile or {}).get("id") or ""):
            for inst in self.manager.sources.values():
                if str(inst.profile_id or "") == pid:
                    try:
                        self.manager._load_profile_for(inst)
                    except Exception:
                        pass
            self.manager._apply_signals(
                self.manager._flat_signals(), self.manager._fusion_rate(), persist=True)
            self.manager._broadcast_sources()
        return {"ok": True,
                "profile": profiles.summary(
                    profiles.read_profile(pid, self.profiles_root), self.profiles_root),
                "profiles": self.profiles_payload(),
                "catalog": res.get("catalog"),
                "counts": res.get("counts")}

    def update_catalog_source(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """按本机文件路径更新机型的 AXF/SVD/头文件并立即重建符号表。

        与 ``POST /api/catalog/import``（multipart 上传）互补：这个接口只收路径，
        适合构建脚本直接指向刚编译出来的 AXF，不把文件再复制一份到 imports/。
        """
        payload = dict(payload or {})
        pid = str(payload.get("profile") or (self.profile or {}).get("id") or "").strip()
        if not pid:
            raise RuntimeError("当前没有激活机型，请用 profile 指定")
        old_meta = profiles.read_profile(pid, self.profiles_root)
        if old_meta is None:
            raise RuntimeError("未知机型: %s" % pid)
        old_signal_ids = [str(s.id) for s in list(self.sampler.signals)]
        old_signal_objs = list(self.sampler.signals)
        meta = dict(old_meta)
        src = dict(meta.get("source") or {})
        changed: Dict[str, str] = {}
        for key in ("axf", "header", "svd", "table", "map"):
            if key not in payload:
                continue
            raw = str(payload.get(key) or "").strip()
            if not raw:
                continue
            path = resolve_source_path(raw)
            if not os.path.isfile(path):
                raise RuntimeError("%s 文件不存在: %s" % (key, path))
            src[key] = path
            changed[key] = path
        if not changed:
            raise RuntimeError("请提供要更新的文件路径：axf / svd / header / table / map")
        # 寄存器表来源互斥：新来源覆盖旧来源
        if "svd" in changed:
            src["header"] = ""
            src["table"] = ""
        elif "header" in changed:
            src["svd"] = ""
            src["table"] = ""
        elif "table" in changed:
            src["svd"] = ""
            src["header"] = ""
        meta["source"] = src

        # 可选显式字段
        for key in ("mcu", "arch", "core", "note", "interface"):
            if key in payload and payload[key] not in (None, ""):
                meta[key] = payload[key]
        if payload.get("target_cfg"):
            meta["target"] = str(payload["target_cfg"])
        ram = payload.get("ram")
        if isinstance(ram, str):
            parts = re.split(r"[,\s]+", ram.strip())
            if len(parts) == 2:
                try:
                    ram = [int(parts[0], 0), int(parts[1], 0)]
                except ValueError:
                    ram = None
        if isinstance(ram, (list, tuple)) and len(ram) == 2:
            meta["ram"] = [int(ram[0]), int(ram[1])]

        # AXF 变了：自动跟随实际 RAM 段/架构，避免新固件变量被旧范围截掉
        if "axf" in changed:
            try:
                import gen_signals
                info = gen_signals.inspect_elf(changed["axf"])
                if "ram" not in payload and info.get("ram"):
                    meta["ram"] = info["ram"]
                if "arch" not in payload and info.get("arch"):
                    meta["arch"] = info["arch"]
                if "core" not in payload and info.get("core"):
                    meta["core"] = info["core"]
            except Exception as exc:
                self.add_log("读取 AXF 架构/RAM 失败（继续用旧值）: %s" % exc)

        # SVD 变了且没显式指定 mcu：按 SVD 顶层 <name> 更新型号
        if "svd" in changed and "mcu" not in payload:
            name = _svd_device_name(changed["svd"])
            old_mcu = str(meta.get("mcu") or "")
            if name and name.upper() != old_mcu.upper():
                meta["mcu"] = name
                meta["defaults"] = []
                meta["stall"] = {}

        meta = profiles.write_profile(meta, self.profiles_root)
        is_active = pid == str((self.profile or {}).get("id") or "")
        try:
            if is_active:
                res = self.build_profile(pid)
            else:
                res = profiles.rebuild(pid, self.profiles_root)
        except Exception:
            # 重建失败（坏 AXF/SVD）时回滚 profile.json，避免机型指向不可用文件
            try:
                profiles.write_profile(old_meta, self.profiles_root)
            except Exception:
                pass
            raise

        summary = (res["profile"] if is_active
                   else profiles.summary(res["profile"], self.profiles_root))
        profiles_payload = self.profiles_payload()
        manager = getattr(self, "manager", None)
        restored_ids: List[str] = []
        rebound_ids: List[str] = []
        if manager is not None:
            # 换了 AXF/SVD 不只是“当前页面的符号表”变了：所有绑定该机型的调试器
            # 都要按名字重映射采样集（地址换新），但一个连接都不重建。
            for inst in list(manager.sources.values()):
                if str(inst.profile_id or "") != pid:
                    continue
                manager._assign_profile(inst, pid)
                # API-only 场景（例如截图脚本）可能直接给 sampler 设了通道，
                # 这些通道不在源实例的 signals 里；更新后按名字一并救回来。
                if old_signal_objs and inst.id == manager.primary_id:
                    rescued = manager._remap_signals_by_name(inst, old_signal_objs)
                    if rescued:
                        inst.signals = rescued
                restored_ids.extend(str(s.id) for s in inst.signals)
                rebound_ids.append(inst.id)
            manager._apply_signals(manager._flat_signals(),
                                   manager._fusion_rate(), persist=True)
            manager._broadcast_sources()
        elif is_active and old_signal_ids:
            # 兼容没有多源管理器的旧路径：按 id 把原来的采样通道映射到新符号表
            restored: List[Signal] = []
            for sid in old_signal_ids:
                sig = self._find_signal(sid)
                if sig is not None:
                    restored.append(sig)
            if restored:
                try:
                    self.sampler.set_signals(restored, self.sampler.rate)
                    self.save_sampler_config(self.sampler.signals, self.sampler.rate)
                    restored_ids = [str(s.id) for s in restored]
                except Exception as exc:
                    self.add_log("更新后恢复采样通道失败: %s" % exc)
        if is_active and res.get("catalog"):
            try:
                self.hub.publish({"type": "catalog", "catalog": res["catalog"],
                                  "profile": summary, "profiles": profiles_payload})
            except Exception:
                pass
        self.add_log("已更新机型源文件: %s（%d 变量 / %d 外设）" % (
            pid, res["counts"].get("variables", 0), res["counts"].get("peripherals", 0)))
        src_info = self.catalog_source_info({"profile": pid})
        return {
            "ok": True,
            "created": False,
            "profile": summary,
            "profiles": profiles_payload,
            "catalog": res.get("catalog"),
            "counts": res["counts"],
            "changed": dict(changed),
            "restored_signals": restored_ids,
            "rebound_sources": rebound_ids,
            "source": src_info["source"],
            "exists": src_info["exists"],
        }

    # ---- 截图（给智能体/脚本看的 PNG） ----
    def wall_start_ms(self) -> Optional[float]:
        """t_ms 对应的墙钟起点（毫秒 epoch）；用于截图里的绝对时间。"""
        try:
            return time.time() * 1000.0 - (time.monotonic() - self.sampler.epoch) * 1000.0
        except Exception:
            return None

    def _screenshot_available(self) -> Dict[str, Any]:
        """优先用录制缓存（能覆盖整段会话），否则退到内存 history。"""
        cache_ok = bool(self.record_cache is not None and getattr(self.record_cache, "enabled", False))
        if cache_ok:
            try:
                self.record_cache.flush(timeout=0.8)
            except Exception:
                pass
            try:
                info = self.record_cache.info()
            except Exception:
                info = {}
            if (info.get("enabled") and info.get("count")
                    and info.get("signals") and info.get("start") is not None
                    and info.get("end") is not None):
                return {"source": "cache", "oldest": float(info["start"]),
                        "latest": float(info["end"]), "count": int(info["count"]),
                        "signals": list(info.get("signals") or [])}
        hist = self.sampler.history_window(None, None)
        rows = hist.get("samples") or []
        if rows:
            return {"source": "history", "oldest": float(rows[0][0]),
                    "latest": float(rows[-1][0]), "count": len(rows),
                    "signals": list(hist.get("signals") or [])}
        return {"source": "none", "oldest": None, "latest": None,
                "count": 0, "signals": list(hist.get("signals") or [])}

    def screenshot_data(self, start: Optional[float] = None,
                        end: Optional[float] = None,
                        seconds: Optional[float] = None,
                        all_time: bool = False,
                        signal_ids: Optional[List[str]] = None,
                        max_channels: int = 12,
                        max_points: int = 20000) -> Dict[str, Any]:
        """按时间窗/信号选择取出截图所需样本（t_ms 语义与 /api/history 一致）。"""
        avail = self._screenshot_available()
        if avail["oldest"] is None or avail["latest"] is None:
            raise RuntimeError("还没有采样数据；先连接并开始采样")
        earliest, latest = float(avail["oldest"]), float(avail["latest"])
        if all_time or (start is None and end is None and seconds is None):
            t0, t1 = earliest, latest
        elif seconds is not None:
            t1 = latest
            t0 = max(earliest, latest - max(0.001, float(seconds)) * 1000.0)
        else:
            t0 = earliest if start is None else float(start)
            t1 = latest if end is None else float(end)
            if t1 < t0:
                t0, t1 = t1, t0
        clamped = (t0 < earliest or t1 > latest)
        t0 = max(t0, earliest)
        t1 = min(t1, latest)
        if t1 <= t0:
            raise RuntimeError("时间范围无数据；可用范围 %.3f..%.3f ms" % (earliest, latest))

        max_points = max(1000, min(60000, int(max_points or 20000)))
        samples: List[List[Any]] = []
        signals: List[Dict[str, Any]] = list(avail.get("signals") or [])
        source = str(avail.get("source") or "history")
        if source == "cache" and self.record_cache is not None:
            try:
                win = self.record_cache.window(t0, t1, max_points)
            except Exception as exc:
                self.add_log("读录制缓存窗口失败: %s" % exc)
                win = {}
            if win.get("samples"):
                samples = list(win["samples"])
                signals = list(win.get("signals") or signals)
                source = "cache"
        if not samples:
            hist = self.sampler.history_window(t0, t1)
            samples = list(hist.get("samples") or [])
            signals = list(hist.get("signals") or signals)
            source = "history" if samples else source
        if not samples:
            raise RuntimeError("该时间范围没有样本；可用范围 %.3f..%.3f ms" % (earliest, latest))

        all_sigs = list(signals)
        ids = [str(s.get("id") or s.get("name") or "") for s in all_sigs]
        missing: List[str] = []
        if signal_ids:
            wanted = [str(x).strip() for x in signal_ids if str(x).strip()]
            idxs: List[int] = []
            for w in wanted:
                if w in ids:
                    idxs.append(ids.index(w))
                else:
                    missing.append(w)
            if not idxs:
                raise RuntimeError("指定的信号都不在采样列中；可用: %s" % ", ".join(ids[:24]))
        else:
            n = max(1, min(24, int(max_channels or 12)))
            idxs = list(range(min(len(all_sigs), n)))
        sel_signals = [all_sigs[i] for i in idxs]
        sel_samples: List[List[Any]] = []
        for row in samples:
            vals = row[1] if len(row) > 1 else []
            if not isinstance(vals, (list, tuple)):
                continue
            sel_samples.append([row[0], [vals[i] if i < len(vals) else None for i in idxs]])
        if not sel_samples:
            raise RuntimeError("该时间范围没有样本")
        return {
            "signals": sel_signals,
            "samples": sel_samples,
            "start": float(sel_samples[0][0]),
            "end": float(sel_samples[-1][0]),
            "oldest": earliest,
            "latest": latest,
            "source": source,
            "sample_count": len(sel_samples),
            "available_signals": ids,
            "missing_signals": missing,
            "truncated": bool(not signal_ids and len(all_sigs) > len(idxs)),
            "clamped": bool(clamped),
            "requested": {"start": start, "end": end, "seconds": seconds},
            "max_points": max_points,
        }

    def screenshot_info(self) -> Dict[str, Any]:
        avail = self._screenshot_available()
        oldest, latest = avail.get("oldest"), avail.get("latest")
        sigs = []
        for s in avail.get("signals") or []:
            sigs.append({
                "id": str(s.get("id") or s.get("name") or ""),
                "name": str(s.get("name") or s.get("id") or ""),
                "unit": str(s.get("unit") or ""),
                "scale": float(s.get("scale") or 1.0),
                "offset": float(s.get("offset") or 0.0),
                "step": bool(s.get("step")),
                "color": str(s.get("color") or ""),
                "axis": str(s.get("axis") or ""),
            })
        return {
            "ok": True,
            "available": bool(sigs and oldest is not None),
            "source": avail.get("source"),
            "oldest": oldest,
            "latest": latest,
            "duration_ms": (float(latest) - float(oldest))
                           if (oldest is not None and latest is not None) else None,
            "sample_count": int(avail.get("count") or 0),
            "sample_rate": float(self.sampler.rate or 0.0),
            "signals": sigs,
            "profile": self.profile_summary(),
            "defaults": {"width": 1200, "theme": "dark", "max_channels": 12},
            "render": {
                "style": "web-panes",
                "time_axes": ["bottom-abs", "left-rel-0"],
                "grid": {"x_major": 10, "x_minor": 5, "y_minor": 4},
            },
            "examples": [
                "/api/screenshot?all=1",
                "/api/screenshot?seconds=10",
                "/api/screenshot?start=1000&end=5000&signals=motor.over.current",
                "/api/screenshot?format=json&all=1",
            ],
        }

    def reset_recording(self) -> Dict[str, Any]:
        self.sampler.recorder.reset()
        self.add_log("录制已手动重置")
        return {"ok": True, "record": self.sampler.recorder.info()}

    def _sampler_state_path(self, pid: str) -> str:
        return os.path.join(os.path.dirname(profiles.config_path(pid, self.profiles_root)),
                            "sampler.json")

    def save_sampler_config(self, signals: Sequence[Signal], rate: float) -> None:
        """把服务端当前采样集落盘，重启/无浏览器时继续按同一组通道采样。

        浏览器只是控制器；真正决定“记录哪些通道”的是这里保存的 sampler.json。
        """
        pid = str((self.profile or {}).get("id") or "")
        if not pid:
            return
        path = self._sampler_state_path(pid)
        payload = {
            "saved_at": time.time(),
            "rate": float(rate or 0),
            "signals": [s.to_dict() for s in signals],
        }
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
                f.write("\n")
            os.replace(tmp, path)
        except Exception as exc:
            self.add_log("保存采样集失败: %s" % exc)

    def _signals_from_saved(self, items: Sequence[Any]) -> List[Signal]:
        """把保存的 signal dict 还原成 Signal；变量按当前符号表 id 重新取地址。

        固件重编译后地址会变，但 id 不变；寄存器/位域直接用保存的地址。
        """
        variables = {
            str(v.get("name") or v.get("id") or ""): v
            for v in self.catalog.get("variables", []) or []
            if v.get("name") or v.get("id")
        }
        out: List[Signal] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            try:
                sig = Signal(item)
            except Exception:
                continue
            if not sig.id:
                continue
            cur = variables.get(sig.id)
            if cur:
                merged = dict(cur)
                merged.update({
                    "id": sig.id, "name": sig.name,
                    "scale": sig.scale, "offset": sig.offset,
                    "unit": sig.unit, "color": sig.color,
                    "step": sig.step, "axis": sig.axis,
                })
                try:
                    sig = Signal(merged)
                except Exception:
                    pass
            out.append(sig)
        return out

    def saved_sampler_config(self) -> Optional[Dict[str, Any]]:
        """读取服务端采样集：sampler.json 优先，其次浏览器保存的 config.rows。"""
        pid = str((self.profile or {}).get("id") or "")
        if not pid:
            return None
        path = self._sampler_state_path(pid)
        had_sampler = os.path.isfile(path)
        sampler_rate = float(self.args.rate or 100.0)
        if had_sampler:
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
            except Exception:
                data = None
            if isinstance(data, dict) and isinstance(data.get("signals"), list):
                sampler_rate = float(data.get("rate") or sampler_rate)
                sigs = self._signals_from_saved(data.get("signals") or [])
                if sigs:
                    return {"signals": sigs, "rate": sampler_rate}
                # 空 sampler.json 不直接吞掉：继续看浏览器保存的 config.rows，
                # 避免一次空保存把已有通道全部“吃掉”；两者都空则保留空。
        # 兼容：浏览器把“表/波/支撑”行写在 profiles/<id>/config.json
        try:
            saved = profiles.read_config(pid, self.profiles_root)
        except Exception:
            saved = {}
        cfg = saved.get("config") if isinstance(saved, dict) else None
        if not isinstance(cfg, dict):
            cfg = {}
        rows = cfg.get("rows") or []
        if not isinstance(rows, list) or not rows:
            return {"signals": [], "rate": sampler_rate} if had_sampler else None
        source_ids = set()
        for v in cfg.get("virtuals") or []:
            for sid in (v.get("sourceIds") or []) if isinstance(v, dict) else []:
                source_ids.add(str(sid))
        picked = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("id") or row.get("name") or "")
            if not sid or not int(row.get("addr") or 0):
                continue
            if not (row.get("table") or row.get("plot") or row.get("support") or
                    str(row.get("configRole") or "") == "support" or sid in source_ids):
                continue
            picked.append(row)
        if not picked:
            return {"signals": [], "rate": sampler_rate} if had_sampler else None
        return {
            "signals": self._signals_from_saved(picked),
            "rate": float(cfg.get("rate") or sampler_rate),
        }

    def restore_sampler_for_profile(self) -> None:
        """按当前机型恢复 primary 源的采样集，不覆盖其它源。"""
        manager = getattr(self, "manager", None)
        if manager is not None:
            try:
                inst = manager.primary()
                if inst is None:
                    return
                inst.profile = dict(self.profile or {})
                inst.catalog = self.catalog or {}
                inst.arch = self.arch
                inst.mcu = self.mcu
                cfg = self.saved_sampler_config() or self.default_config()
                raw = [x.to_dict() if isinstance(x, Signal) else x
                       for x in (cfg.get("signals") or [])]
                inst.signals = manager._signals_with_source(raw, inst)
                manager._apply_signals(manager._flat_signals(),
                                       manager._fusion_rate(), persist=True)
                manager._sync_app_primary()
                return
            except Exception as exc:
                self.add_log("恢复 primary 采样集失败: %s" % exc)
                return
        try:
            cfg = self.saved_sampler_config() or self.default_config()
            sigs = cfg["signals"]
            if sigs and not isinstance(sigs[0], Signal):
                sigs = [Signal(x) for x in sigs]
            self.sampler.set_signals(sigs, cfg["rate"])
            self.save_sampler_config(self.sampler.signals, self.sampler.rate)
        except Exception as exc:
            self.add_log("恢复采样集失败: %s" % exc)

    def default_config(self) -> Dict[str, Any]:
        variables = {v["name"]: v for v in self.catalog.get("variables", [])}
        defaults = list(self.catalog.get("defaults") or [])
        if not defaults:
            defaults = [v["name"] for v in self.catalog.get("variables", [])[:4]]
        signals = []
        for i, name in enumerate(defaults[:8]):
            v = variables.get(name)
            if not v:
                continue
            d = dict(v)
            d.update({
                "id": name, "color": PALETTE[i % len(PALETTE)],
                "scale": 1.0, "offset": 0.0,
                "unit": default_unit(name),
                "step": any(k in name for k in ("threshold", "state", "level", "conts")),
                "visible": True,
                "axis": default_axis(name),
            })
            signals.append(d)
        return {"signals": signals, "rate": self.args.rate}

    # ---- 状态 ----
    def lan_payload(self) -> Dict[str, Any]:
        ips = getattr(self, "lan_ips", None)
        if ips is None:
            ips = lan_ipv4_addresses()
        return {
            "ips": [str(ip) for ip in (ips or [])],
            "port": int(getattr(self, "lan_port", 0) or 0),
        }

    def signal_flags_snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self.signal_flags_lock:
            return {str(k): dict(v) for k, v in self.signal_flags.items()}

    def _find_signal(self, sid: str) -> Optional[Signal]:
        sid = str(sid or "")
        if not sid:
            return None
        manager = getattr(self, "manager", None)
        if manager is not None:
            sig = manager.find_signal(sid)
            if sig is not None:
                return sig
        try:
            for s in list(self.sampler.signals):
                if str(s.key) == sid or str(s.id) == sid:
                    return s
        except Exception:
            pass
        for item in self.catalog.get("variables", []) or []:
            if str(item.get("id") or item.get("name") or "") == sid:
                try:
                    return Signal(item)
                except Exception:
                    return None
        return None

    def pipeline_payload(self) -> Dict[str, Any]:
        """GET /api/pipeline：只读的 Pipeline 文档 + Runtime 摘要。"""
        return pipeline_api.pipeline_payload(self)

    def sync_pipeline_from_runtime(self, actor: str = "legacy") -> None:
        """把旧 UI/旧 API 的写路径同步成 Pipeline 事件（--pipeline-log 时）。"""
        hist = getattr(self, "pipeline_history", None)
        if hist is None:
            return
        try:
            from pipeline import adapter as pipeline_adapter
            from pipeline import migrate as pipeline_migrate
            state = pipeline_adapter.from_manager(self.manager, self)
            events = pipeline_migrate.diff_events(hist.state, state)
            if events:
                hist.append(events, actor=actor)
                self.add_log("Pipeline 同步: %d 个事件 -> seq %d" % (len(events), hist.seq))
        except Exception as exc:
            self.add_log("Pipeline 同步失败: %s" % exc)

    def pipeline_history_payload(self, since: int = 0,
                                 limit: int = 200) -> Dict[str, Any]:
        return pipeline_api.pipeline_history_payload(self, since=since, limit=limit)

    def samples_payload(self, device: str = "", since: int = 0,
                        limit: int = 1000) -> Dict[str, Any]:
        store = getattr(self, "sample_store", None)
        if store is None:
            raise RuntimeError("SampleStore 未启用（启动加 --pipeline-store）")
        if device:
            blocks, overrun = store.read_since(device, int(since), int(limit))
            return {"ok": True, "device": device,
                    "blocks": [b.to_dict() for b in blocks],
                    "overrun": bool(overrun), "stats": store.stats()}
        out: Dict[str, Any] = {}
        for sid in (getattr(self.manager, "sources", {}) or {}):
            blocks, overrun = store.read_since(sid, int(since), int(limit))
            out[sid] = {"blocks": [b.to_dict() for b in blocks],
                        "overrun": bool(overrun)}
        return {"ok": True, "devices": out, "stats": store.stats()}

    def recordings_payload(self) -> Dict[str, Any]:
        rec = getattr(self, "recorder", None)
        if rec is None:
            raise RuntimeError("Recorder 未启用（启动加 --pipeline-store）")
        current = rec.current
        return {"ok": True, "active": bool(rec.active),
                "current": current.to_dict() if current else None,
                "items": [r.to_dict() for r in rec.list()],
                "stats": rec.stats()}

    def recording_start(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        rec = getattr(self, "recorder", None)
        store = getattr(self, "sample_store", None)
        if rec is None or store is None:
            raise RuntimeError("Recorder 未启用（启动加 --pipeline-store）")
        devices = list((getattr(self.manager, "sources", {}) or {}).keys())
        signals = []
        for inst in (getattr(self.manager, "sources", {}) or {}).values():
            for sig in getattr(inst, "signals", None) or []:
                signals.append(sig.to_dict())
        seq = int(getattr(getattr(self, "pipeline_history", None), "seq", 0) or 0)
        meta = {"pipeline_seq": seq, "runtime_seq": seq,
                "devices": devices, "signals": signals, "filters": []}
        meta.update({k: v for k, v in (payload or {}).items()
                     if k in ("label", "note")})
        r = rec.start(store, meta)
        return {"ok": True, "recording": r.to_dict()}

    def recording_stop(self) -> Dict[str, Any]:
        rec = getattr(self, "recorder", None)
        if rec is None:
            raise RuntimeError("Recorder 未启用（启动加 --pipeline-store）")
        r = rec.stop()
        return {"ok": True, "recording": r.to_dict() if r else None}

    def recording_load(self, recording_id: str) -> Dict[str, Any]:
        rec = getattr(self, "recorder", None)
        if rec is None:
            raise RuntimeError("Recorder 未启用（启动加 --pipeline-store）")
        r, blocks = rec.load(recording_id)
        return {"ok": True, "recording": r.to_dict(),
                "blocks": {dev: [b.to_dict() for b in items]
                           for dev, items in blocks.items()}}

    def config_payload(self) -> Dict[str, Any]:
        """只读配置：扁平 signals + 每源状态，兼容旧 signals/rate。"""
        with self.sampler._lock:
            sigs = [s.to_dict() for s in self.sampler.signals]
            rate = self.sampler.rate
            generation = self.sampler.generation
        manager = getattr(self, "manager", None)
        return {
            "ok": True,
            "signals": sigs,
            "rate": rate,
            "generation": generation,
            "signal_flags": self.signal_flags_snapshot(),
            "fusion_rate": rate,
            "primary": manager.primary_id if manager else "",
            "sources": ([s.status() for s in manager.sources.values()]
                        if manager else []),
        }

    # ---- 波形分组（API） -------------------------------------------
    def _wave_groups_state(self) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        pid = str((self.profile or {}).get("id") or "")
        if not pid:
            raise RuntimeError("当前没有激活的机型")
        saved = profiles.read_config(pid, self.profiles_root)
        cfg = saved.get("config") if isinstance(saved.get("config"), dict) else {}
        return pid, copy.deepcopy(cfg), saved

    def wave_groups_payload(self) -> Dict[str, Any]:
        """GET /api/wave/groups：分组 + 已选择波形（plot/table 行）。"""
        with self.wave_groups_lock:
            pid, cfg, saved = self._wave_groups_state()
            out = wave_groups.snapshot(cfg)
            out.update({"ok": True, "profile": pid,
                        "saved_at": str(saved.get("saved_at") or "")})
            return out

    def _wave_groups_apply(self, action, payload: Dict[str, Any]) -> Dict[str, Any]:
        """读 config -> 改分组 -> 存回 config.json -> SSE 通知所有页面。"""
        with self.wave_groups_lock:
            pid, cfg, _saved = self._wave_groups_state()
            result = action(cfg, payload if isinstance(payload, dict) else {})
            saved = profiles.save_config(pid, cfg, self.profiles_root)
            rows: Dict[str, str] = {}
            colors: Dict[str, str] = {}
            for row in cfg.get("rows") or []:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("id") or "")
                if not rid:
                    continue
                rows[rid] = str(row.get("groupId") or wave_groups.DEFAULT_ID)
                if row.get("color"):
                    colors[rid] = str(row["color"])
            self.hub.publish({
                "type": "wave_groups",
                "profile": pid,
                "groups": result.get("groups") or [],
                "rows": rows,
                "colors": colors,
                "saved_at": saved.get("saved_at"),
            })
            result.update({"ok": True, "profile": pid,
                           "saved_at": saved.get("saved_at")})
            return result

    def wave_group_create(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._wave_groups_apply(wave_groups.create, payload)

    def wave_group_rename(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._wave_groups_apply(wave_groups.rename, payload)

    def wave_group_add(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._wave_groups_apply(wave_groups.add, payload)

    def wave_group_delete(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._wave_groups_apply(wave_groups.delete, payload)

    def set_signal_flags(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """更新 API 侧表/波/写/颜色；read=true 只做一次读取，不落开关。

        请求：{"id":"x","table":true,"plot":false,"write":false,"color":"#22d3ee",
               "read":true,"clear":false}
        或批量：{"flags":{"id1":{"table":true}, "id2":{"clear":true}}}
        color 接受 #RGB / #RRGGBB（可省略 #）；read 只读一次，不落开关。
        """
        raw_batch = payload.get("flags") if isinstance(payload.get("flags"), dict) else None
        specs: Dict[str, Dict[str, Any]] = {}
        if raw_batch is not None:
            for sid, spec in raw_batch.items():
                if isinstance(spec, dict):
                    specs[str(sid)] = dict(spec)
        else:
            sid = str(payload.get("id") or "")
            if not sid:
                return {"ok": False, "error": "缺少 id"}
            specs[sid] = {
                "table": payload.get("table"), "plot": payload.get("plot"),
                "write": payload.get("write"), "color": payload.get("color"),
                "read": payload.get("read"), "clear": payload.get("clear"),
            }
        updated = []
        read_result = None
        with self.signal_flags_lock:
            current = {k: dict(v) for k, v in self.signal_flags.items()}
            for sid, spec in specs.items():
                if spec.get("clear"):
                    current.pop(sid, None)
                    updated.append(sid)
                    continue
                sig = self._find_signal(sid)
                if sig is None:
                    return {"ok": False, "error": "未知信号 id: %s" % sid}
                entry = current.get(sid, {})
                touched = False
                color = None
                if "color" in spec and spec.get("color") is not None:
                    raw_color = str(spec.get("color")).strip()
                    if raw_color and not raw_color.startswith("#"):
                        raw_color = "#" + raw_color
                    if not re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", raw_color):
                        return {"ok": False, "error": "颜色格式应为 #RGB 或 #RRGGBB"}
                    entry["color"] = raw_color
                    color = raw_color
                    touched = True
                for key in ("table", "plot", "write"):
                    if key in spec and spec.get(key) is not None:
                        entry[key] = bool(spec[key])
                        touched = True
                if touched:
                    current[sid] = entry
                    updated.append(sid)
                if color:
                    # 已采样的 Signal 立即同步颜色（/api/config 与 status 立刻可见）
                    try:
                        with self.sampler._lock:
                            for active in self.sampler.signals:
                                if str(active.id) == sid:
                                    active.color = color
                    except Exception:
                        pass
                    for item in self.catalog.get("variables", []) or []:
                        if str(item.get("id") or item.get("name") or "") == sid:
                            item["color"] = color
                if spec.get("read"):
                    try:
                        bit = [sig.shift, sig.width] if sig.width else None
                        read_result = self.read_value({
                            "addr": sig.addr, "size": sig.size,
                            "signed": bool(sig.signed), "bit": bit,
                            "source": sig.source,
                        })
                        read_result = dict(read_result)
                        read_result["id"] = sid
                    except Exception as exc:
                        read_result = {"ok": False, "id": sid, "error": str(exc)}
            self.signal_flags = current
            flags = {k: dict(v) for k, v in current.items()}
        try:
            self.hub.publish({"type": "flags", "flags": flags})
        except Exception:
            pass
        out: Dict[str, Any] = {"ok": True, "updated": updated, "flags": flags}
        if read_result is not None:
            out["read"] = read_result
        return out

    def annotate_probes(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """给 USB 探针列表补上 used_by/in_use：哪颗探针正被哪个输入源占用。"""
        if not isinstance(data, dict):
            return data
        manager = getattr(self, "manager", None)
        if manager is None:
            return data
        by_serial: Dict[str, List[str]] = {}
        for src in manager.sources.values():
            if not src.connected or src.kind != "openocd":
                continue
            serial = str((src.connection or {}).get("serial") or "").strip().lower()
            if serial:
                by_serial.setdefault(serial, []).append(str(src.id))
        for bucket in ("supported", "others"):
            for item in data.get(bucket) or []:
                if not isinstance(item, dict):
                    continue
                users = by_serial.get(str(item.get("serial") or "").strip().lower(), [])
                item["used_by"] = list(users)
                item["in_use"] = bool(users)
        return data

    def time_payload(self, t_ms: Optional[float] = None,
                     wall_ms: Optional[float] = None) -> Dict[str, Any]:
        """时间轴换算：页面显示的 t=xxx 就是 /api/history 的 t_ms。"""
        base = self.wall_start_ms()
        sampler = self.sampler
        last_t = sampler.last_t
        out: Dict[str, Any] = {
            "ok": True,
            "unit": "ms",
            "axis": "t_ms = 服务启动以来的毫秒；页面提示里的 t= 就是它",
            "formula": "wall_ms = wall_start_ms + t_ms",
            "run_id": sampler.epoch,
            "wall_start_ms": base,
            "server_wall_ms": time.time() * 1000.0,
            "last_t_ms": last_t,
            "last_wall_ms": ((base + last_t) if (base is not None and last_t) else None),
            "retention": sampler.retention_info(),
        }
        if t_ms is not None:
            out["t_ms"] = float(t_ms)
            out["wall_ms"] = (base + float(t_ms)) if base is not None else None
        if wall_ms is not None:
            out["wall_ms"] = float(wall_ms)
            out["t_ms"] = (float(wall_ms) - base) if base is not None else None
        return out

    def _sources_status(self) -> List[Dict[str, Any]]:
        """逐源状态；单个源的后端自检出错只降级为“未连接”，不拖垮整个响应。"""
        out: List[Dict[str, Any]] = []
        for inst in (self.manager.sources.values()
                     if getattr(self, "manager", None) else []):
            try:
                out.append(inst.status())
            except Exception as exc:
                out.append({"id": inst.id, "label": inst.label, "connected": False,
                            "error": "%s: %s" % (type(exc).__name__, exc)})
        return out

    def status_snapshot(self) -> Dict[str, Any]:
        """SSE 用的状态快照：由后台线程周期性生成，读侧零成本。

        ``status_payload()`` 要读机型目录、探端口、拼 config，实测 19.6ms；
        SSE 每秒对**每个客户端**调一次，多客户端时直接把 SSE 线程 CPU 吃满，
        样本批次被挤到 1 秒才发一次（页面表现为卡顿/丢包）。这里返回最近
        一份快照，只在没有快照时同步算一次兜底。
        """
        snap = getattr(self, "_status_snapshot", None)
        if snap is not None:
            return snap
        snap = self.status_payload()
        self._status_snapshot = snap
        return snap

    def _status_snapshot_loop(self) -> None:
        """后台刷新状态快照（默认 1s）。异常只记日志，不中断循环。"""
        while getattr(self, "running", False):
            try:
                self._status_snapshot = self.status_payload()
                self._status_snapshot_at = time.monotonic()
            except Exception as exc:
                try:
                    self.add_log("状态快照刷新失败: %s" % exc)
                except Exception:
                    pass
            time.sleep(0.8)

    def status_payload(self) -> Dict[str, Any]:
        src = self.source
        try:
            info = src.info() if src else {"kind": "none", "connected": False}
        except Exception as exc:
            # 某个后端自身出错不能让 /api/status 与 SSE 一起 500：页面会整块
            # 失去状态更新，看起来就像“连不上/掉线”。
            info = {"kind": getattr(src, "kind", "?"), "connected": False,
                    "error": "%s: %s" % (type(exc).__name__, exc)}
        meta = self.catalog.get("meta", {})
        return {
            "version": VERSION,
            "source": info,
            "arch": self.arch,
            "mcu": self.mcu,
            "chip": self.chip,
            "profile": self.profile_summary(),
            "profiles": self.profiles_payload(),
            "sampler": self.sampler.status(),
            "record": self.sampler.recorder.info(),
            "catalog": {
                "meta": meta,
                "counts": {"variables": len(self.catalog.get("variables", [])),
                           "peripherals": len(self.catalog.get("peripherals", []))},
                "error": self.catalog_error,
                "axf": self.axf,
                "axf_exists": os.path.isfile(self.axf),
                "signals_json": self.signals_path,
            },
            "config": {"signals": [s.to_dict() for s in self.sampler.signals],
                       "rate": self.sampler.rate,
                       "signal_flags": self.signal_flags_snapshot(),
                       "primary": (self.manager.primary_id if getattr(self, "manager", None) else ""),
                       "sources": self._sources_status()},
            "sources": self._sources_status(),
            "primary": (self.manager.primary_id if getattr(self, "manager", None) else ""),
            "fusion_rate": self.sampler.rate,
            # t_ms 是相对 sampler.epoch 的毫秒；加这个可还原墙钟时间
            "wall_start_ms": self.wall_start_ms(),
            "signal_flags": self.signal_flags_snapshot(),
            "lan": self.lan_payload(),
            "error": self.error,
            "connect_error": self.last_connect_error,
            "openocd_found": self._openocd_info(),
            "uptime": round(time.time() - self.started, 1),
        }

    def _openocd_info(self) -> Dict[str, Any]:
        """OpenOCD 路径信息。**缓存 10s**：status_payload 每秒被每个 SSE 客户端
        调用，find_openocd 会扫文件系统（实测 8ms），不缓存会白烧 CPU。"""
        now = time.monotonic()
        cache = getattr(self, "_ocd_info_cache", None)
        if cache is not None and now < cache[0]:
            return dict(cache[1])
        paths = ocd.find_openocd(self.project, self.openocd_override)
        if paths is None:
            info = {"found": False}
        else:
            info = {"found": True, "exe": paths.exe, "iface": paths.iface,
                    "target": paths.target, "scripts": paths.scripts}
        self._ocd_info_cache = (now + 10.0, dict(info))
        return info

    def openocd_configs(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """列出可选 interface/target cfg，供前端按源选择 OpenOCD 配置。"""
        payload = dict(payload or {})
        root = str(payload.get("openocd") or payload.get("root") or "").strip()
        arch = str(payload.get("arch") or self.arch or "cw32").lower()
        paths = None
        if arch in ("riscv", "ch32", "ch32v203", "rv32"):
            paths = ocd.find_wch_openocd(self.project, root or self.openocd_override)
        if paths is None:
            paths = ocd.find_openocd(self.project, root or self.openocd_override)
        if paths is None:
            return {"ok": False, "error": "找不到 OpenOCD；请填写 OpenOCD 根目录",
                    "roots": [], "interfaces": [], "targets": []}

        def list_cfg(folder: str) -> List[Dict[str, str]]:
            out: List[Dict[str, str]] = []
            if folder and os.path.isdir(folder):
                for name in sorted(os.listdir(folder)):
                    if not name.lower().endswith(".cfg"):
                        continue
                    out.append({"name": name, "path": os.path.abspath(os.path.join(folder, name))})
            return out

        scripts = paths.scripts or ""
        iface_dirs = [os.path.join(scripts, "interface"),
                      os.path.join(scripts, "interfaces")]
        target_dirs = [os.path.join(scripts, "target")]
        for base in (self.project, os.path.dirname(self.project), HERE):
            iface_dirs.append(os.path.join(base, "tools", "openocd-cfg", "interface"))
            iface_dirs.append(os.path.join(base, "tools", "openocd-cfg", "interfaces"))
            target_dirs.append(os.path.join(base, "tools", "openocd-cfg", "target"))
            target_dirs.append(os.path.join(base, "profiles", "targets"))
        interfaces: List[Dict[str, str]] = []
        seen_i = set()
        for folder in iface_dirs:
            for item in list_cfg(folder):
                key = os.path.basename(item["path"]).lower()
                if key in seen_i:
                    continue
                seen_i.add(key)
                interfaces.append(item)
        targets: List[Dict[str, str]] = []
        seen_t = set()
        for folder in target_dirs:
            for item in list_cfg(folder):
                key = os.path.basename(item["path"]).lower()
                if key in seen_t:
                    continue
                seen_t.add(key)
                targets.append(item)
        # 默认/当前配置也要出现在列表里（可能是 bin/*.cfg）
        for path, bucket, seen in ((paths.iface, interfaces, seen_i),
                                   (paths.target, targets, seen_t)):
            if path and os.path.isfile(path):
                name = os.path.basename(path)
                if name.lower() not in seen:
                    bucket.insert(0, {"name": name, "path": os.path.abspath(path)})
                    seen.add(name.lower())
        return {
            "ok": True, "exe": paths.exe, "scripts": scripts,
            "default_iface": os.path.abspath(paths.iface) if paths.iface else "",
            "default_target": os.path.abspath(paths.target) if paths.target else "",
            "interfaces": interfaces, "targets": targets,
        }

    def log_tail(self, n: int = 120) -> List[str]:
        out = list(self.log)[-n:]
        if self.source is not None and getattr(self.source, "proc", None) is not None:
            out += self.source.proc.log_tail(80)
        return out

    # ---- 芯片识别 ----
    def _probe_chip(self, src: Optional[Source] = None) -> Optional[Dict[str, Any]]:
        src = src if src is not None else self.source
        if src is None:
            self.chip = None
            return None
        expected = str((self.catalog.get("meta") or {}).get("mcu") or "")
        try:
            info = probe_chip(src, load_mcu_index(), expected)
        except Exception as exc:
            info = {"detected": "", "expected": expected, "match": None,
                    "warning": "", "error": str(exc), "evidence": {}}
        self.chip = info
        if info:
            if info.get("warning"):
                self.add_log(info["warning"])
            elif info.get("detected"):
                suffix = "" if info.get("exact") else "（仅识别到系列）"
                self.add_log("芯片识别: %s%s" % (info["detected"], suffix))
        return info

    def probe_chip_now(self) -> Dict[str, Any]:
        if self.source is None:
            return {"ok": False, "error": "未连接"}
        info = self._probe_chip()
        return {"ok": True, "chip": info}

    def scan_chip_id(self, payload: Optional[Dict[str, Any]] = None,
                     auto_connect: bool = False) -> Dict[str, Any]:
        """扫描目标芯片 ID（识别型号），可选自动连接/扫描后断开。

        * 已连接：直接读 CPUID/签名区，返回 chip 详情，不改变连接状态；
        * 未连接且 auto_connect=true：用 payload 里的连接参数（或当前机型）
          临时连接 → 扫描 → 默认断开；``keep_connected=true`` 可保留连接。
        """
        payload = dict(payload or {})
        was_connected = self.source is not None
        auto = False
        auto_sid = ""
        if not was_connected and auto_connect:
            keys = ("mode", "iface", "serial", "openocd", "arch", "target",
                    "host", "port", "tcl_port", "timeout")
            conn_payload = {k: payload[k] for k in keys if k in payload}
            conn_payload.setdefault("mode", "openocd")
            try:
                _conn_res = self.connect(conn_payload)
                auto_sid = str(((_conn_res or {}).get("source") or {}).get("id") or "")
            except Exception as exc:
                return {
                    "ok": False, "connected": False, "autoconnect": True,
                    "error": "自动连接失败: %s" % exc,
                    "profile": self.profile_summary(),
                }
            auto = True
            if self.source is None:
                return {
                    "ok": False, "connected": False, "autoconnect": True,
                    "error": "自动连接后信号源仍不可用",
                    "profile": self.profile_summary(),
                }
        if self.source is None:
            return {
                "ok": False, "connected": False, "autoconnect": auto,
                "error": "未连接",
                "hint": "先 POST /api/control/connect；或 POST /api/scan/id 带 connect:true 自动连接",
                "profile": self.profile_summary(),
            }
        chip = None
        error = ""
        try:
            chip = self._probe_chip()
        except Exception as exc:
            error = str(exc)
        finally:
            if auto and not bool(payload.get("keep_connected")):
                if auto_sid and getattr(self, "manager", None) is not None:
                    self.manager.disconnect_source(auto_sid, quiet=True)
                else:
                    self.disconnect()
        if error:
            return {
                "ok": False, "connected": self.source is not None,
                "autoconnect": auto, "error": error,
                "profile": self.profile_summary(),
            }
        return {
            "ok": True,
            "connected": self.source is not None,
            "autoconnect": auto,
            "kept_connected": bool(auto and self.source is not None),
            "was_connected": was_connected,
            "chip": chip,
            "profile": self.profile_summary(),
        }

    # ---- 连接 ----
    def disconnect(self) -> None:
        if getattr(self, "manager", None) is not None:
            self.manager.disconnect_all()
            return
        src, self.source = self.source, None
        self.chip = None
        self.sampler.set_source(None)
        self.sampler.recorder.stop()
        if self.record_cache is not None:
            try:
                self.record_cache.finish()
            except Exception as exc:
                self.add_log("结束录制缓存会话失败: %s" % exc)
        if src is not None:
            try:
                src.close()
            except Exception as exc:
                self.add_log("关闭源失败: %s" % exc)
            self.add_log("已断开")

    def _begin_recording(self) -> None:
        try:
            self.sampler.recorder.start(self.sampler.signals)
            self.add_log("自动录制已开始 (%d 路)" % len(self.sampler.signals))
        except Exception as exc:
            self.add_log("自动录制启动失败: %s" % exc)

    def connect(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(payload or {})
        manager = getattr(self, "manager", None)
        if manager is None:
            raise RuntimeError("多源管理器未初始化")
        sid = str(payload.get("source") or payload.get("id") or manager.primary_id or "")
        if not sid:
            raise RuntimeError("没有可连接的输入源")
        return manager.connect_source(sid, payload)

    def auto_connect(self) -> None:
        try:
            self.connect({"mode": "openocd", "timeout": 15})
        except Exception as exc:
            self.add_log("自动连接失败: %s" % exc)

    # ---- 配置 ----
    def apply_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        manager = getattr(self, "manager", None)
        if manager is None:
            raise RuntimeError("多源管理器未初始化")
        res = manager.apply_config(payload)
        if res.get("unchanged"):
            return res
        self.sync_pipeline_from_runtime()
        if self.sampler.recorder.active:
            try:
                self.sampler.recorder.set_signals(self.sampler.signals)
            except Exception:
                pass
        self.add_log("采样配置: %d 路, %.0f Hz（%d 源）" % (
            len(res.get("signals") or []), res.get("fusion_rate") or 0,
            len(res.get("sources") or [])))
        return res

    def read_value(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """一次性读取任意地址/位域（“读”按钮用），不加入采样。"""
        sid = str(payload.get("source") or "")
        src = None
        manager = getattr(self, "manager", None)
        if sid and manager is not None:
            inst = manager.get(sid)
            if inst is not None and inst.backend is not None:
                src = inst.backend
            elif sid == manager.primary_id and self.source is not None:
                src = self.source
        else:
            src = self.source
        if src is None:
            raise RuntimeError("未连接，不能读取")
        try:
            addr = int(payload.get("addr"))
            size = int(payload.get("size") or 4)
        except (TypeError, ValueError):
            raise RuntimeError("addr/size 无效")
        if size not in (1, 2, 4):
            raise RuntimeError("只支持 1/2/4 字节读取")
        signed = bool(payload.get("signed"))
        bit = payload.get("bit")
        is_float = bool(payload.get("float")) or (
            str(payload.get("type") or "").strip().lower() in ("float", "float32", "_float"))
        if is_float:
            if size != 4:
                raise RuntimeError("浮点读取只支持 4 字节 float32")
            if isinstance(bit, (list, tuple)) and len(bit) >= 2:
                raise RuntimeError("浮点变量不支持位域读取")
            if addr % 4:
                raise RuntimeError("浮点变量地址必须 4 字节对齐")
            try:
                word = int(src.read_word(addr)) & 0xFFFFFFFF
            except Exception as exc:
                raise RuntimeError("读取 0x%08x 失败: %s" % (addr, exc))
            value = struct.unpack("<f", struct.pack("<I", word))[0]
            if not math.isfinite(value):
                value = None
            return {"ok": True, "addr": addr, "size": size, "value": value,
                    "word": word, "float": True}
        span_addr = addr & ~0x3
        try:
            word = int(src.read_word(span_addr)) & 0xFFFFFFFF
        except Exception as exc:
            raise RuntimeError("读取 0x%08x 失败: %s" % (span_addr, exc))
        if isinstance(bit, (list, tuple)) and len(bit) >= 2:
            shift, width = int(bit[0]), int(bit[1])
            if width <= 0 or shift < 0 or shift + width > 32:
                raise RuntimeError("位域范围无效")
            value = (word >> shift) & ((1 << width) - 1)
            if signed and width < 32 and (value & (1 << (width - 1))):
                value -= 1 << width
        else:
            off = (addr & 0x3) * 8
            width = size * 8
            value = (word >> off) & ((1 << width) - 1)
            if signed and width < 32 and (value & (1 << (width - 1))):
                value -= 1 << width
        return {"ok": True, "addr": addr, "size": size, "value": value, "word": word}

    def reset_target(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """SWD 复位：ARM 用 AIRCR.SYSRESETREQ，RISC-V 用 OpenOCD reset。

        不 halt 常驻：复位后目标从复位向量重新运行；采样线程会自动恢复读取。
        ``payload.source`` 指定源；缺省用当前主源（兼容旧调用）。
        """
        payload = dict(payload or {})
        sid = str(payload.get("source") or "")
        src = None
        manager = getattr(self, "manager", None)
        if sid and manager is not None:
            inst = manager.get(sid)
            if inst is not None and inst.backend is not None:
                src = inst.backend
        if src is None:
            src = self.source
        if src is None:
            raise RuntimeError("未连接，不能复位")
        client = getattr(src, "client", None)
        if client is None:
            raise RuntimeError("当前信号源不支持复位（仿真源没有调试器）")
        if getattr(src, "riscv", False) or str(getattr(self, "arch", "")) == "riscv":
            try:
                client.command("reset run", timeout=10.0)
                self.add_log("已复位目标 (RISC-V reset run)")
                return {"ok": True, "method": "reset run"}
            except Exception as exc:
                try:
                    client.command("reset halt", timeout=5.0)
                    client.command("resume", timeout=5.0)
                    self.add_log("已复位目标 (RISC-V reset halt + resume)")
                    return {"ok": True, "method": "reset halt + resume",
                            "warning": str(exc)}
                except Exception as exc2:
                    raise RuntimeError("RISC-V 复位失败: %s / %s" % (exc, exc2))
        # Cortex-M: 直接写 AIRCR.SYSRESETREQ，不依赖 srst 是否接线
        err = ""
        try:
            client.write_mem(0xE000ED0C, 4, 0x05FA0004)
            time.sleep(0.15)
            self.add_log("已复位目标 (AIRCR SYSRESETREQ)")
            return {"ok": True, "method": "SYSRESETREQ"}
        except Exception as exc:
            err = str(exc)
        try:
            client.command("reset run", timeout=10.0)
            self.add_log("已复位目标 (OpenOCD reset run)")
            return {"ok": True, "method": "reset run", "warning": err}
        except Exception as exc:
            # mww 可能因为目标立刻复位而返回错误；能重新读 CPUID 就认为已复位
            time.sleep(0.25)
            try:
                client.read_words(0xE000ED00, 1)
                self.add_log("已复位目标 (SYSRESETREQ, 写回读报错但目标已响应)")
                return {"ok": True, "method": "SYSRESETREQ", "warning": err}
            except Exception:
                raise RuntimeError("复位失败: %s / %s" % (err, exc))

    def _mcu_info_path(self, model: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(model or ""))[:64]
        return os.path.join(WEB_DIR, "mcu", (safe or "unknown") + ".info.json")

    def load_reginfo(self, model: str = "") -> Dict[str, Any]:
        model = str(model or self.mcu or (self.catalog.get("meta") or {}).get("mcu") or "")
        path = self._mcu_info_path(model)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return {"schema": 1, "model": model, "entries": []}
        if not isinstance(data, dict):
            return {"schema": 1, "model": model, "entries": []}
        data.setdefault("model", model)
        if not isinstance(data.get("entries"), list):
            data["entries"] = []
        return data

    def import_reginfo(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """独立导入寄存器描述（与寄存器模板互不影响）。"""
        model = str(payload.get("model") or self.mcu or
                    (self.catalog.get("meta") or {}).get("mcu") or "").strip()
        if not model:
            raise RuntimeError("未指定型号，无法保存寄存器信息")
        raw = payload.get("entries")
        if not isinstance(raw, list) or not raw:
            raise RuntimeError("缺少 entries 数组（或为空）")
        keep = ("key", "kind", "periph", "reg", "bit", "addr", "offset",
                "shift", "width", "page", "access", "reset", "static", "full",
                "states", "values")
        entries: List[Dict[str, Any]] = []
        seen = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            out: Dict[str, Any] = {}
            for k in keep:
                if k not in item:
                    continue
                v = item[k]
                if k in ("addr", "offset", "shift", "width", "page"):
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        continue
                elif k in ("static", "full", "access", "reset", "kind",
                           "periph", "reg", "bit", "key"):
                    v = str(v or "")
                elif k in ("states", "values"):
                    if not isinstance(v, dict):
                        continue
                    v = {str(a): str(b)[:200] for a, b in v.items()}
                out[k] = v
            if not out.get("kind"):
                out["kind"] = "bit" if out.get("bit") else "reg"
            if out.get("static"):
                out["static"] = out["static"][:200]
            if out.get("full"):
                out["full"] = out["full"][:2000]
            entries.append(out)
        if not entries:
            raise RuntimeError("没有有效的 entries")
        data = {
            "schema": 1,
            "model": model,
            "source": str(payload.get("source") or "LKS32MC07x User Manual"),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "entries": entries,
        }
        path = self._mcu_info_path(model)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        nreg = sum(1 for e in entries if e.get("kind") != "bit")
        # 和当前型号模板做一次 key 对账，方便发现导错型号/旧版本
        unmatched = 0
        try:
            tpl_path = os.path.join(WEB_DIR, "mcu",
                                    re.sub(r"[^A-Za-z0-9_.-]+", "_", model)[:64] + ".json")
            with open(tpl_path, "r", encoding="utf-8") as f:
                tpl = json.load(f)
            keys = set()
            for p in tpl.get("peripherals") or []:
                pn = str(p.get("name") or "")
                for r in p.get("regs") or []:
                    rk = pn + "." + str(r.get("name") or "")
                    keys.add(rk)
                    for b in r.get("bits") or []:
                        keys.add(rk + "." + str(b.get("name") or ""))
            unmatched = sum(1 for e in entries if e.get("key") not in keys)
        except Exception:
            pass
        self.add_log("寄存器信息已导入: %s (%d 条, %d 寄存器描述, %d 条与模板不匹配)" % (
            model, len(entries), nreg, unmatched))
        return {"ok": True, "model": model, "counts": {
            "entries": len(entries), "registers": nreg,
            "bits": len(entries) - nreg, "unmatched": unmatched}, "path": path}

    def write_value(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        # 浏览器带上它解锁时看到的会话；SSE 尚未报告重连也不能跨会话写入。
        manager = getattr(self, "manager", None)
        sid = str(payload.get("source") or "")
        inst = manager.get(sid or manager.primary_id) if manager is not None else None
        if inst is None:
            if payload.get("session") is not None:
                raise RuntimeError("输入源会话已变更，请重新解锁")
            return self._write_value(payload)
        with inst.lifecycle:
            if (inst.recovering or inst.error
                    or (payload.get("session") is not None and payload["session"] != inst.session)):
                raise RuntimeError("输入源采集异常或会话已变更，请重新解锁")
            return self._write_value(payload)

    def _write_value(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(payload.get("source") or "")
        src = None
        manager = getattr(self, "manager", None)
        if sid and manager is not None:
            inst = manager.get(sid)
            if inst is not None and inst.backend is not None:
                src = inst.backend
            elif sid == manager.primary_id and self.source is not None:
                src = self.source
        else:
            src = self.source
        if src is None:
            raise RuntimeError("未连接，不能写入")
        if payload.get("float") or (
                str(payload.get("type") or "").strip().lower() in ("float", "float32", "_float")):
            raise RuntimeError("浮点变量暂不支持写入（只支持显示/导出，避免按整数位写坏 float32）")
        try:
            addr = int(payload.get("addr"))
            size = int(payload.get("size") or 2)
            value = int(payload.get("value"))
        except (TypeError, ValueError):
            raise RuntimeError("addr/size/value 无效")
        if size not in (1, 2, 4):
            raise RuntimeError("只支持 1/2/4 字节写入")
        if addr % size != 0:
            raise RuntimeError("地址未按写入宽度对齐")
        bit = payload.get("bit")
        is_bitfield = isinstance(bit, (list, tuple)) and len(bit) >= 2
        if is_bitfield:
            shift, width = int(bit[0]), int(bit[1])
            if width <= 0 or width > 32 or shift < 0 or shift + width > 32:
                raise RuntimeError("位域范围无效")
            span_addr, span_size = addr & ~0x3, 4
        else:
            span_addr, span_size = addr, size
        span_end = span_addr + span_size
        if not ((0x20000000 <= span_addr and span_end <= 0x20002000) or
                (0x40000000 <= span_addr and span_end <= 0x50000000)):
            raise RuntimeError("只允许写 RAM / 外设寄存器（0x2000_0000 或 0x4000_0000）")
        if is_bitfield:
            value &= (1 << width) - 1
            word_addr = span_addr
            base = src.read_word(word_addr)
            mask = ((1 << width) - 1) << shift
            base = (base & ~mask) | ((value & ((1 << width) - 1)) << shift)
            src.write(word_addr, 4, base)
            readback = src.read_word(word_addr)
            actual = (readback >> shift) & ((1 << width) - 1)
        else:
            mask = (1 << (size * 8)) - 1
            value &= mask
            src.write(addr, size, value)
            readback = src.read_word(addr)
            actual = (readback >> ((addr & 0x3) * 8)) & mask
        verified = int(actual) == int(value)
        self.add_log("写入 0x%08x = 0x%x (回读 0x%x%s)"
                     % (addr, value, actual, "" if verified else ", 不一致"))
        return {"ok": True, "addr": addr, "size": size, "value": value,
                "readback": actual, "verified": verified}

    def record(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        active = bool(payload.get("active"))
        if active:
            self.sampler.recorder.start(self.sampler.signals)
            self.add_log("开始录制")
        else:
            self.sampler.recorder.stop()
            self.add_log("停止录制")
        return {"ok": True, "record": self.sampler.recorder.info()}

    def shutdown(self) -> None:
        self.running = False
        self.sampler.stop()
        try:
            self.disconnect()
        except Exception:
            pass
        # 服务退出时，把它自己拉起的自定义源服务（CH906A 桥等）一并停掉
        try:
            mgr = getattr(self, "manager", None)
            if mgr is not None:
                for inst in list(getattr(mgr, "sources", {}).values()):
                    mgr._stop_launch(inst)
        except Exception:
            pass
        if self.record_cache is not None:
            try:
                self.record_cache.close()
            except Exception:
                pass


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "MotorScope/" + VERSION
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args) -> None:
        if getattr(self.app, "args", None) and self.app.args.verbose:
            sys.stderr.write("[http] " + (fmt % args) + "\n")

    # ---- helpers ----
    def _json(self, obj: Any, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, data: bytes, ctype: str, status: int = 200,
               extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _screenshot(self) -> None:
        qs = parse_qs(urlparse(self.path).query)

        def one(name: str, default: str = "") -> str:
            vals = qs.get(name) or []
            return vals[0] if vals else default

        def num(name: str) -> Optional[float]:
            try:
                return float(one(name))
            except (TypeError, ValueError):
                return None

        def intq(name: str, default: int) -> int:
            try:
                return int(float(one(name, str(default))))
            except (TypeError, ValueError):
                return default

        def flag(name: str, default: bool = False) -> bool:
            val = one(name, "").lower()
            if val in ("1", "true", "yes", "on"):
                return True
            if val in ("0", "false", "no", "off"):
                return False
            return default

        signal_ids: List[str] = []
        for key in ("signals", "sig"):
            for raw in qs.get(key) or []:
                signal_ids += [x.strip() for x in raw.split(",") if x.strip()]
        width = intq("width", 1200)
        height = intq("height", 0) or None
        max_channels = max(1, min(24, intq("max", 12)))
        max_points = intq("max_points", 20000)
        theme = one("theme", "dark").lower()
        title = one("title", "")[:80]
        fmt = one("format", "png").lower()
        try:
            data = self.app.screenshot_data(
                start=num("start"), end=num("end"), seconds=num("seconds"),
                all_time=flag("all", False),
                signal_ids=signal_ids or None,
                max_channels=max_channels, max_points=max_points,
            )
        except Exception as exc:
            payload: Dict[str, Any] = {"ok": False, "error": str(exc)}
            try:
                payload["info"] = self.app.screenshot_info()
            except Exception:
                pass
            return self._json(payload, 400)
        prof = self.app.profile_summary() or {}
        try:
            shot = screenshot.render(
                data["signals"], data["samples"],
                width=width, height=height, theme=theme, title=title,
                profile=str(prof.get("id") or ""), mcu=str(prof.get("mcu") or ""),
                wall_start_ms=self.app.wall_start_ms(),
                max_channels=len(data["signals"]),
                sample_rate=float(self.app.sampler.rate or 0.0),
                generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
        except Exception as exc:
            return self._json({"ok": False, "error": "渲染失败: %s" % exc}, 500)

        meta: Dict[str, Any] = {k: v for k, v in shot.items() if k != "png"}
        meta.update({
            "ok": True,
            "source": data["source"],
            "requested": data["requested"],
            "available": {"oldest": data["oldest"], "latest": data["latest"]},
            "available_signals": data["available_signals"],
            "missing_signals": data["missing_signals"],
            "truncated": data["truncated"],
            "clamped": data["clamped"],
        })
        if fmt in ("json", "meta"):
            meta["mime"] = "image/png"
            meta["image_base64"] = base64.b64encode(shot["png"]).decode("ascii")
            return self._json(meta)

        sigs = ",".join(str(s.get("id") or "") for s in data["signals"])
        sigs = sigs.encode("ascii", "replace").decode("ascii")
        extra = {
            "Content-Disposition": 'inline; filename="motorscope-%s.png"'
                                   % time.strftime("%Y%m%d-%H%M%S"),
            "X-MotorScope-Source": str(data["source"]),
            "X-MotorScope-Samples": str(shot["sample_count"]),
            "X-MotorScope-Start-Ms": "%.3f" % shot["range"]["start_ms"],
            "X-MotorScope-End-Ms": "%.3f" % shot["range"]["end_ms"],
            "X-MotorScope-Signals": sigs[:1000],
        }
        return self._bytes(shot["png"], "image/png", extra=extra)

    def _screenshot_info(self) -> None:
        return self._json(self.app.screenshot_info())

    def _import_catalog(self) -> None:
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 32 * 1024 * 1024:
            return self._json({"ok": False, "error": "文件为空或超过 32MB"}, 400)
        body = self.rfile.read(length)
        files = parse_multipart(body, ctype)

        def field(name: str, default: str = "") -> str:
            item = files.get(name)
            if not item or not item[1]:
                return default
            return item[1].decode("utf-8", "replace").strip()

        axf = files.get("axf")
        table = files.get("table") or files.get("svd")
        header = files.get("header")
        if not (axf and axf[1]) and not (table and table[1]):
            return self._json({"ok": False, "error": "请选择 AXF/ELF 或寄存器表"}, 400)
        target = field("target", "update").lower()
        if target not in ("new", "update"):
            target = "update"
        mode = field("expect", "header")
        if mode not in ("vars", "header"):
            mode = "header"
        try:
            res = self.app.import_catalog(
                axf[1] if axf and axf[1] else None,
                axf[0] if axf else "",
                header[1] if header and header[1] else None,
                header[0] if header else "",
                import_mode=mode,
                table_bytes=table[1] if table and table[1] else None,
                table_name=table[0] if table else "",
                target=target,
                profile_name=field("name"),
                mcu=field("mcu"),
            )
            return self._json(res)
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)}, 500)

    @staticmethod
    def _import_connection(kind: str, field, prof: Dict[str, Any]) -> Dict[str, Any]:
        """按 multipart 表单字段拼连接参数（attach/openocd 通用）。"""
        conn: Dict[str, Any] = {}
        if kind == "attach":
            try:
                port = int(field("port", "6666") or 6666)
            except (TypeError, ValueError):
                port = 6666
            conn = {"host": field("host", "127.0.0.1") or "127.0.0.1", "port": port}
        elif kind == "openocd":
            for key in ("serial", "openocd", "target", "iface", "tcl_port"):
                val = field(key)
                if val:
                    conn[key] = val
            conn["arch"] = str((prof or {}).get("arch") or "cw32")
        return conn

    def _import_source(self) -> None:
        """新建一个输入源：AXF (+SVD/JSON) 非激活导入 profile，再绑定成源。

        表单带 ``profile`` 时语义变为**覆盖该机型的 AXF/SVD**（不新建机型）。
        """
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 64 * 1024 * 1024:
            return self._json({"ok": False, "error": "文件为空或超过 64MB"}, 400)
        files = parse_multipart(self.rfile.read(length), ctype)

        def field(name: str, default: str = "") -> str:
            item = files.get(name)
            if not item or not item[1]:
                return default
            return item[1].decode("utf-8", "replace").strip()

        axf = files.get("axf")
        table = files.get("table") or files.get("svd")
        if not axf or not axf[1]:
            return self._json({"ok": False, "error": "新增信号源需要 AXF/ELF"}, 400)
        name = field("name")[:64]
        mcu = field("mcu")[:64]
        target_profile = field("profile")[:64]
        kind = field("kind", "openocd").lower()
        if kind not in SOURCE_KINDS:
            kind = "openocd"
        try:
            rate = max(0.1, min(300.0, float(field("rate", "100") or 100)))
        except (TypeError, ValueError):
            rate = 100.0
        # 指定了机型 = **覆盖该机型的 AXF/SVD**（用户点“更新 AXF”的语义），
        # 不是新建机型。这样同一份/新编译的固件都能真正写回目标机型。
        if target_profile:
            try:
                if profiles.read_profile(target_profile, self.app.profiles_root) is None:
                    raise RuntimeError("未知机型: %s" % target_profile)
                axf_path = self.app._save_import_file(axf[1], axf[0], "import.axf")
                payload = {"profile": target_profile, "axf": axf_path}
                if table and table[1]:
                    tpath = self.app._save_import_file(table[1], table[0], "table.svd")
                    ext = os.path.splitext(str(table[0] or ""))[1].lower()
                    payload["table" if ext == ".json" else "svd"] = tpath
                res = self.app.update_catalog_source(payload)
                prof = res.get("profile") or profiles.summary(
                    profiles.read_profile(target_profile, self.app.profiles_root),
                    self.app.profiles_root)
                added = self.app.manager.add_source({
                    "label": name or str(prof.get("name") or target_profile),
                    "kind": kind, "profile": target_profile, "rate": rate,
                    "connection": self._import_connection(kind, field, prof),
                })
                out = dict(res)
                out.update({
                    "ok": True, "created": False, "updated_profile": True,
                    "source": added.get("source"),
                    "sources": added.get("sources"),
                })
                return self._json(out)
            except Exception as exc:
                return self._json({"ok": False, "error": "覆盖 AXF 失败: %s" % exc}, 500)
        try:
            # 同一份 AXF 已经是某个机型的来源时，不再建“xxx-2”重复机型，
            # 直接复用那个机型（机型资料、通道选择、调试参数都还在）。
            existing = self.app._find_profile_by_axf_bytes(axf[1])
            if existing is not None:
                pid = str(existing.get("id") or "")
                prof = profiles.summary(existing, self.app.profiles_root)
                res = {
                    "ok": True, "created": False, "reused_profile": True,
                    "profile": prof, "profiles": self.app.profiles_payload(),
                    "catalog": profiles.load_catalog(pid, self.app.profiles_root) or {},
                    "config": {}, "config_saved_at": "", "was_connected": False,
                    "counts": dict(existing.get("counts") or {}),
                }
            else:
                res = self.app.import_catalog(
                    axf[1], axf[0],
                    table_bytes=table[1] if table and table[1] else None,
                    table_name=table[0] if table else "",
                    target="new",
                    profile_name=name,
                    mcu=mcu,
                    activate=False,
                )
                prof = res.get("profile") or {}
                pid = str(prof.get("id") or "")
            if not pid:
                raise RuntimeError("导入 profile 失败")
            conn = self._import_connection(kind, field, prof)
            added = self.app.manager.add_source({
                "label": name or str(prof.get("name") or pid),
                "kind": kind, "profile": pid, "rate": rate, "connection": conn,
            })
            out = dict(res)
            out.update({
                "ok": True,
                "source": added.get("source"),
                "sources": added.get("sources"),
            })
            return self._json(out)
        except Exception as exc:
            return self._json({"ok": False, "error": "新增信号源失败: %s" % exc}, 500)

    def _import_registers(self) -> None:
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 32 * 1024 * 1024:
            return self._json({"ok": False, "error": "文件为空或超过 32MB"}, 400)
        files = parse_multipart(self.rfile.read(length), ctype)
        table = files.get("table")
        if not table or not table[1]:
            return self._json({"ok": False, "error": "缺少寄存器表文件"}, 400)
        try:
            return self._json(self.app.import_register_table(table[1], table[0] or "table"))
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)}, 500)

    # ---- routes ----
    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/status":
                return self._json(self.app.status_payload())
            if path == "/api/openocd/configs":
                qs = parse_qs(urlparse(self.path).query)
                return self._json(self.app.openocd_configs({
                    "openocd": (qs.get("root") or [""])[0],
                    "arch": (qs.get("arch") or [""])[0],
                }))
            if path == "/api/sources/kinds":
                # 源类型注册表：前端按这份描述渲染连接方式与字段，不再硬编码
                return self._json({"ok": True, "kinds": sources.describe_all()})
            if path == "/api/sources":
                manager = getattr(self.app, "manager", None)
                return self._json(manager.status() if manager else {"ok": False, "sources": []})
            if path.startswith("/api/sources/"):
                parts = path.strip("/").split("/")
                if len(parts) >= 3:
                    inst = self.app.manager.get(parts[2]) if getattr(self.app, "manager", None) else None
                    if inst is None:
                        return self._json({"ok": False, "error": "未知输入源"}, 404)
                    if len(parts) == 4 and parts[3] == "catalog":
                        return self._json(inst.catalog or {})
                    if len(parts) == 3:
                        return self._json({"ok": True, "source": inst.status()})
            if path in ("/api/screenshot/info", "/api/shot/info"):
                return self._screenshot_info()
            if path in ("/api/screenshot", "/api/screenshot.png", "/api/shot"):
                return self._screenshot()
            if path in ("/api/usb-devices", "/api/scan/debuggers"):
                # 枚举当前连接的 USB 设备，标注 MotorScope 支持的调试探针。
                # 纯枚举，不打开/占用任何设备；?all=1 附带返回未识别的设备。
                qs = parse_qs(urlparse(self.path).query)
                include_all = (qs.get("all") or [""])[0].lower() in ("1", "true", "yes")
                try:
                    return self._json(self.app.annotate_probes(
                        usb_devices.enumerate_devices(include_all=include_all)))
                except Exception as exc:  # 枚举失败也不能让整个接口 500 掉 UI
                    return self._json({"ok": False, "available": False,
                                       "count": 0, "supported": [],
                                       "error": str(exc)})
            if path in ("/api/hid-devices", "/api/scan/hid"):
                # HID 列表：H7-TOOL/CMSIS-DAP v1 等 HID 调试接口也在这里。
                try:
                    return self._json(usb_devices.enumerate_hid())
                except Exception as exc:
                    return self._json({"ok": False, "available": False,
                                       "count": 0, "devices": [],
                                       "error": str(exc)})
            if path == "/api/scan/id":
                # 只读扫描：已连接时读芯片 ID；未连接返回 ok:false，不自动连接。
                return self._json(self.app.scan_chip_id({}, auto_connect=False))
            if path == "/api/catalog":
                qs = parse_qs(urlparse(self.path).query)
                sid = (qs.get("source") or [""])[0]
                if sid:
                    inst = self.app.manager.get(sid) if getattr(self.app, "manager", None) else None
                    if inst is None:
                        return self._json({"ok": False, "error": "未知输入源"}, 404)
                    return self._json(inst.catalog or {})
                return self._json(self.app.catalog)
            if path == "/api/catalog/source":
                # 查询机型源文件路径/存在性；?profile=<ID> 可查非当前机型
                qs = parse_qs(urlparse(self.path).query)
                return self._json(self.app.catalog_source_info({
                    "profile": (qs.get("profile") or [""])[0],
                }))
            if path == "/api/profiles":
                return self._json(self.app.profiles_payload())
            if path == "/api/machines":
                # 机型目录 + 绑定关系（机型 ↔ 调试器），不改变任何状态
                return self._json(self.app.machines_payload())
            if path == "/api/debuggers":
                return self._json(self.app.manager.debuggers_payload())
            if path == "/api/mcus":
                return self._json(self.app.manager.mcus_payload())
            if path == "/api/profiles/config":
                qs = parse_qs(urlparse(self.path).query)
                try:
                    return self._json(self.app.profile_config_payload(
                        (qs.get("id") or [""])[0]))
                except (RuntimeError, ValueError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/reginfo":
                qs = parse_qs(urlparse(self.path).query)
                model = (qs.get("model") or [""])[0]
                return self._json(self.app.load_reginfo(model))
            if path == "/api/pipeline":
                return self._json(self.app.pipeline_payload())
            if path == "/api/samples/blocks":
                qs = parse_qs(urlparse(self.path).query)
                try:
                    since = int((qs.get("since") or ["0"])[0] or 0)
                    limit = int((qs.get("limit") or ["1000"])[0] or 1000)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "since/limit 必须是整数"}, 400)
                try:
                    return self._json(self.app.samples_payload(
                        (qs.get("device") or [""])[0], since, limit))
                except RuntimeError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/recordings":
                try:
                    return self._json(self.app.recordings_payload())
                except RuntimeError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path.startswith("/api/recordings/"):
                rid = path[len("/api/recordings/"):].strip("/")
                if rid:
                    try:
                        return self._json(self.app.recording_load(rid))
                    except (RuntimeError, KeyError, ValueError) as exc:
                        return self._json({"ok": False, "error": str(exc)}, 404)
            if path == "/api/pipeline/history":
                qs = parse_qs(urlparse(self.path).query)
                try:
                    since = int((qs.get("since") or ["0"])[0] or 0)
                    limit = int((qs.get("limit") or ["200"])[0] or 200)
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "since/limit 必须是整数"}, 400)
                return self._json(self.app.pipeline_history_payload(since, limit))
            if path == "/api/config":
                return self._json(self.app.config_payload())
            if path == "/api/wave/groups":
                # 波形分组：分组列表 + 当前已选择波形（plot/table）及其 groupId/颜色。
                try:
                    return self._json(self.app.wave_groups_payload())
                except (RuntimeError, ValueError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/docs":
                # 每次请求重新读取 API.md，改文档不需要重启；?format=md 返回原文。
                qs = parse_qs(urlparse(self.path).query)
                fmt = (qs.get("format") or [""])[0].lower()
                try:
                    markdown_text = api_docs.read_doc()
                except OSError as exc:
                    return self._json(
                        {"ok": False, "error": "无法读取 API.md: %s" % exc}, 500)
                if fmt == "md":
                    return self._bytes(markdown_text.encode("utf-8"),
                                       "text/markdown; charset=utf-8")
                page = api_docs.render_page(markdown_text, version=VERSION)
                return self._bytes(page.encode("utf-8"),
                                   "text/html; charset=utf-8",
                                   extra={"X-Content-Type-Options": "nosniff"})
            if path == "/api/signal-flags":
                return self._json({"ok": True,
                                   "flags": self.app.signal_flags_snapshot()})
            if path == "/api/history/next":
                qs = parse_qs(urlparse(self.path).query)
                after = None
                if qs.get("after"):
                    try:
                        after = float(qs["after"][0])
                    except ValueError:
                        after = None
                try:
                    limit = int((qs.get("limit") or ["1000"])[0])
                except ValueError:
                    limit = 1000
                try:
                    timeout = float((qs.get("timeout") or ["20"])[0])
                except ValueError:
                    timeout = 20.0
                return self._json(self.app.sampler.history_after(after, limit, timeout))
            if path == "/api/time":
                # 页面上的 t=xxx 就是 /api/history 的 t_ms；这里给出与墙钟的双向换算
                qs = parse_qs(urlparse(self.path).query)
                def _tnum(name):
                    raw = (qs.get(name) or [""])[0]
                    try:
                        return float(raw) if raw != "" else None
                    except (TypeError, ValueError):
                        return None
                t_in = _tnum("t")
                if t_in is None:
                    t_in = _tnum("t_ms")
                wall_in = _tnum("wall")
                if wall_in is None:
                    wall_in = _tnum("wall_ms")
                return self._json(self.app.time_payload(t_in, wall_in))
            if path == "/api/history":
                qs = parse_qs(urlparse(self.path).query)

                def _hnum(*names):
                    for name in names:
                        raw = (qs.get(name) or [""])[0]
                        if raw == "":
                            continue
                        try:
                            return float(raw)
                        except (TypeError, ValueError):
                            continue
                    return None

                # ---- 统一窗口读取（推荐）--------------------------------
                # start/end        运行时间轴 t_ms（相对本次启动）
                # wall_start/end   现实时间轴（epoch 毫秒）
                # max_points       仅抽稀上限，不缩窗口（limit 也接受）
                window = any(qs.get(k) for k in
                             ("start", "end", "from", "to",
                              "wall_start", "wall_end", "wall_from", "wall_to"))
                if window:
                    t0 = _hnum("start", "from")
                    t1 = _hnum("end", "to")
                    w0 = _hnum("wall_start", "wall_from")
                    w1 = _hnum("wall_end", "wall_to")
                    base = self.app.wall_start_ms()
                    if (w0 is not None or w1 is not None):
                        if base is None:
                            return self._json(
                                {"ok": False, "error": "服务端暂无可用的墙钟起点"}, 400)
                        if w0 is not None:
                            t0 = w0 - base
                        if w1 is not None:
                            t1 = w1 - base
                    raw_max = _hnum("max_points", "limit")
                    try:
                        budget = int(raw_max) if raw_max else HISTORY_POINTS
                    except (TypeError, ValueError):
                        budget = HISTORY_POINTS
                    res = self.app.sampler.history_between(t0, t1, budget)
                    res["wall_start_ms"] = base
                    res["requested"] = {
                        "start": t0, "end": t1,
                        "wall_start": (base + t0) if (base is not None and t0 is not None) else None,
                        "wall_end": (base + t1) if (base is not None and t1 is not None) else None,
                    }
                    return self._json(res)

                if "before" in qs or "limit" in qs:
                    before = None
                    if qs.get("before"):
                        try:
                            before = float(qs["before"][0])
                        except ValueError:
                            before = None
                    try:
                        limit = int((qs.get("limit") or ["1000"])[0])
                    except ValueError:
                        limit = 1000
                    return self._json(self.app.sampler.history_before(before, limit))
                try:
                    seconds = float((qs.get("seconds") or ["60"])[0])
                except ValueError:
                    seconds = 60.0
                raw_max = _hnum("max_points")
                try:
                    budget = int(raw_max) if raw_max else HISTORY_POINTS
                except (TypeError, ValueError):
                    budget = HISTORY_POINTS
                base = self.app.wall_start_ms()
                latest = self.app.sampler.last_t
                res = self.app.sampler.history_between(
                    latest - max(1.0, seconds) * 1000.0, latest, budget)
                res["wall_start_ms"] = base
                res["last_t"] = latest
                res["requested"] = {"seconds": seconds}
                return self._json(res)
            if path == "/api/record-cache":
                qs = parse_qs(urlparse(self.path).query)
                sid = (qs.get("session") or [""])[0]
                return self._json(self.app.record_cache.info(sid or None))
            if path == "/api/record-cache/sessions":
                return self._json(self.app.record_cache.sessions())
            if path == "/api/record-cache/overview":
                qs = parse_qs(urlparse(self.path).query)
                try:
                    max_points = int((qs.get("max_points") or ["2000"])[0])
                except (TypeError, ValueError):
                    max_points = 2000
                return self._json(self.app.record_cache.overview(
                    max_points, (qs.get("session") or [""])[0] or None))
            if path == "/api/record-cache/window":
                qs = parse_qs(urlparse(self.path).query)
                def _num(name):
                    try:
                        return float((qs.get(name) or [""])[0])
                    except (TypeError, ValueError):
                        return None
                try:
                    max_points = int((qs.get("max_points") or ["20000"])[0])
                except (TypeError, ValueError):
                    max_points = 20000
                return self._json(self.app.record_cache.window(
                    _num("start"), _num("end"), max_points,
                    (qs.get("session") or [""])[0] or None))
            if path == "/api/log":
                return self._json({"log": self.app.log_tail(200)})
            if path == "/api/record.csv":
                qs = parse_qs(urlparse(self.path).query)
                only = [x for x in (qs.get("ids") or [""])[0].split(",") if x]
                csv_text = self.app.sampler.recorder.csv(only or None)
                return self._bytes(csv_text.encode("utf-8-sig"), "text/csv; charset=utf-8",
                                   extra={"Content-Disposition": 'attachment; filename="motorscope.csv"'})
            if path == "/api/stream":
                return self._stream()
            if path.startswith("/api/share/"):
                sid = path[len("/api/share/"):].strip("/")
                data = self.app.get_share(sid)
                if data is None:
                    return self._json({"ok": False, "error": "分享不存在或已过期"}, 404)
                out = {"ok": True}
                out.update(data)
                return self._json(out)
            if path.startswith("/api/"):
                return self._json({"ok": False, "error": "unknown api"}, 404)
            return self._static(path)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            traceback.print_exc()
            try:
                return self._json({"ok": False, "error": str(exc)}, 500)
            except Exception:
                return

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/sources/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    return self._json(self.app.manager.remove_source(parts[2]))
            if path.startswith("/api/mcus/"):
                mid = unquote(path[len("/api/mcus/"):].strip("/"))
                if mid:
                    try:
                        return self._json(self.app.manager.remove_mcu(mid))
                    except RuntimeError as exc:
                        return self._json({"ok": False, "error": str(exc)}, 400)
            if path.startswith("/api/debuggers/"):
                did = unquote(path[len("/api/debuggers/"):].strip("/"))
                if did:
                    try:
                        return self._json(self.app.manager.remove_debugger(did))
                    except RuntimeError as exc:
                        return self._json({"ok": False, "error": str(exc)}, 400)
            return self._json({"ok": False, "error": "unknown api"}, 404)
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)}, 500)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        payload = {} if path in ("/api/catalog/import", "/api/catalog/registers",
                                 "/api/sources/import",
                                 "/api/mcus/upload",
                                 "/api/catalog/table/upload") else self._read_json()
        try:
            if path == "/api/catalog/import":
                return self._import_catalog()
            if path == "/api/catalog/registers":
                return self._import_registers()
            if path == "/api/record/reset":
                return self._json(self.app.reset_recording())
            if path == "/api/sources/import":
                return self._import_source()
            if path == "/api/sources":
                return self._json(self.app.manager.add_source(payload))
            if path == "/api/sources/active":
                # 设“当前源”：机型/符号表/配置落盘都跟着它，重启后按它恢复
                return self._json(self.app.manager.set_primary(
                    payload.get("id") or payload.get("source") or ""))
            if path.startswith("/api/sources/"):
                parts = path.strip("/").split("/")
                if len(parts) >= 3:
                    sid = parts[2]
                    action = parts[3] if len(parts) >= 4 else ""
                    if not action:
                        return self._json(self.app.manager.update_source(sid, payload))
                    if action == "active":
                        return self._json(self.app.manager.set_primary(sid))
                    if action == "connect":
                        return self._json(self.app.manager.connect_source(sid, payload))
                    if action == "disconnect":
                        return self._json(self.app.manager.disconnect_source(sid))
                    if action == "params":
                        # 只改调试参数（探针/端点/launch/速率），不动机型符号
                        return self._json(self.app.manager.apply_debug_params(sid, payload))
                    if action == "service":
                        # 手动启动/停止桥服务（CH906A 等 launch 配置）
                        return self._json(self.app.manager.service_control(sid, payload))
                    if action == "config":
                        payload = dict(payload or {})
                        payload.setdefault("sources", [{"id": sid, "rate": payload.get("rate")}])
                        payload["signals"] = payload.get("signals") or []
                        for item in payload["signals"]:
                            if isinstance(item, dict):
                                item.setdefault("source", sid)
                        return self._json(self.app.apply_config(payload))
                    if action == "profile":
                        return self._json(self.app.manager.switch_profile(
                            sid, payload.get("profile") or payload.get("id") or ""))
                    sub = parts[4] if len(parts) >= 5 else ""
                    if action == "flash" and sub == "config":
                        return self._json(self.app.manager.update_flash_config(sid, payload))
                    if action == "build":
                        return self._json(self.app.manager.build_source(sid, payload))
                    if action == "flash" and not sub:
                        return self._json(self.app.manager.flash_source(sid, payload))
                    return self._json({"ok": False, "error": "unknown source action"}, 404)
            if path in ("/api/connect", "/api/control/connect"):
                return self._json(self.app.connect(payload))
            if path in ("/api/disconnect", "/api/control/disconnect"):
                self.app.disconnect()
                return self._json({"ok": True, "status": self.app.status_payload()})
            if path == "/api/scan/id":
                # POST 是动作：默认允许临时连接后再扫描（扫描完默认断开）。
                return self._json(self.app.scan_chip_id(
                    payload, auto_connect=bool(payload.get("connect", True))))
            if path == "/api/share":
                try:
                    sid = self.app.create_share(payload)
                    return self._json({"ok": True, "id": sid})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/view":
                cid = str(payload.get("clientId") or "")
                if not cid:
                    return self._json({"ok": False, "error": "no clientId"}, 400)
                before = self.app.presence_payload()
                changed = self.app.presence_update(cid, payload.get("visible") or [], payload.get("layout") or {}, payload.get("label") or "")
                after = self.app.presence_payload()
                if changed or after != before:
                    self.app.hub.publish({"type": "presence", "presence": after})
                return self._json({"ok": True})
            if path == "/api/signal-flags":
                res = self.app.set_signal_flags(payload)
                return self._json(res, 200 if res.get("ok") else 400)
            if path.startswith("/api/wave/groups"):
                handlers = {
                    "/api/wave/groups": self.app.wave_group_create,
                    "/api/wave/groups/create": self.app.wave_group_create,
                    "/api/wave/groups/rename": self.app.wave_group_rename,
                    "/api/wave/groups/add": self.app.wave_group_add,
                    "/api/wave/groups/delete": self.app.wave_group_delete,
                }
                fn = handlers.get(path)
                if fn is None:
                    return self._json({"ok": False, "error": "unknown wave group action"}, 404)
                try:
                    return self._json(fn(payload))
                except (RuntimeError, ValueError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/recordings/start":
                try:
                    return self._json(self.app.recording_start(payload))
                except (RuntimeError, ValueError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/recordings/stop":
                try:
                    return self._json(self.app.recording_stop())
                except (RuntimeError, ValueError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/pipeline/append":
                if getattr(self.app, "pipeline_history", None) is None:
                    return self._json({"ok": False, "error": "Pipeline 写入口未启用（启动加 --pipeline-log）"}, 403)
                try:
                    return self._json(pipeline_api.pipeline_append_payload(self.app, payload))
                except PipelineConflict as exc:
                    return self._json({"ok": False, "code": exc.code,
                                       "conflict": exc.conflict, "error": str(exc)}, 409)
                except (ValueError, KeyError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 422)
            if path == "/api/pipeline/undo":
                if getattr(self.app, "pipeline_history", None) is None:
                    return self._json({"ok": False, "error": "Pipeline 写入口未启用（启动加 --pipeline-log）"}, 403)
                try:
                    return self._json(pipeline_api.pipeline_undo_payload(self.app, payload))
                except PipelineConflict as exc:
                    return self._json({"ok": False, "code": exc.code,
                                       "conflict": exc.conflict, "error": str(exc)}, 409)
                except (ValueError, KeyError) as exc:
                    return self._json({"ok": False, "error": str(exc)}, 422)
            if path == "/api/config":
                res = self.app.apply_config(payload)
                if res.get("unchanged"):
                    return self._json(res)
                sigs = res.get("signals") or []
                roles = {}
                for x in payload.get("signals") or []:
                    if isinstance(x, dict):
                        roles[str(x.get("key") or x.get("id") or "")] = str(x.get("role") or "signal")
                for s in sigs:
                    s["role"] = roles.get(str(s.get("key") or s.get("id") or ""), "signal")
                self.app.hub.publish({"type": "config",
                                      "config": {"signals": sigs,
                                                 "rate": res.get("fusion_rate") or res.get("rate"),
                                                 "sources": res.get("sources") or [],
                                                 "signal_flags": self.app.signal_flags_snapshot()}})
                return self._json(res)
            if path == "/api/profiles/switch":
                return self._json(self.app.switch_profile(payload.get("id")))
            if path == "/api/profiles/params":
                # 只改机型属性（arch / target / interface / mcu），不重建符号、不重连
                return self._json(self.app.update_machine_params(payload))
            if path == "/api/catalog/table/upload":
                ctype = self.headers.get("Content-Type", "")
                if "multipart/form-data" not in ctype:
                    return self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 32 * 1024 * 1024:
                    return self._json({"ok": False, "error": "文件为空或超过 32MB"}, 400)
                files = parse_multipart(self.rfile.read(length), ctype)
                item = files.get("file") or files.get("table") or files.get("svd")
                if not item or not item[1]:
                    return self._json({"ok": False, "error": "请选择 SVD/JSON 文件"}, 400)
                try:
                    saved = self.app._save_import_file(item[1], item[0], "registers.svd")
                    return self._json({"ok": True, "path": saved,
                                       "name": os.path.basename(saved)})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 500)
            if path == "/api/catalog/preview":
                try:
                    return self._json(self.app.preview_catalog(payload))
                except RuntimeError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/catalog/table":
                try:
                    return self._json(self.app.apply_register_table(payload))
                except RuntimeError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path == "/api/mcus/upload":
                ctype = self.headers.get("Content-Type", "")
                if "multipart/form-data" not in ctype:
                    return self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 32 * 1024 * 1024:
                    return self._json({"ok": False, "error": "文件为空或超过 32MB"}, 400)
                files = parse_multipart(self.rfile.read(length), ctype)
                item = files.get("file") or files.get("svd") or files.get("table")
                if not item or not item[1]:
                    return self._json({"ok": False, "error": "请选择 SVD/JSON 文件"}, 400)
                try:
                    saved = self.app._save_import_file(
                        item[1], item[0], "registers.svd")
                    return self._json({"ok": True, "path": saved,
                                       "name": os.path.basename(saved)})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 500)
            if path == "/api/mcus":
                try:
                    return self._json(self.app.manager.save_mcu(payload))
                except RuntimeError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path.startswith("/api/mcus/"):
                parts = path.strip("/").split("/")
                if len(parts) >= 4 and parts[3] == "apply":
                    try:
                        body = payload or {}
                        return self._json(self.app.manager.apply_mcu(
                            str(body.get("profile") or ""), unquote(parts[2])))
                    except RuntimeError as exc:
                        return self._json({"ok": False, "error": str(exc)}, 400)
                return self._json({"ok": False, "error": "unknown mcu action"}, 404)
            if path == "/api/debuggers":
                try:
                    return self._json(self.app.manager.save_debugger(payload))
                except RuntimeError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if path.startswith("/api/debuggers/"):
                parts = path.strip("/").split("/")
                if len(parts) >= 4 and parts[3] == "test":
                    try:
                        return self._json(self.app.manager.test_debugger(
                            unquote(parts[2])))
                    except RuntimeError as exc:
                        return self._json({"ok": False, "error": str(exc)}, 400)
                if len(parts) >= 4 and parts[3] in ("delete", "remove"):
                    try:
                        return self._json(self.app.manager.remove_debugger(
                            unquote(parts[2])))
                    except RuntimeError as exc:
                        return self._json({"ok": False, "error": str(exc)}, 400)
                return self._json({"ok": False, "error": "unknown debugger action"}, 404)
            if path.startswith("/api/machines/"):
                parts = path.strip("/").split("/")
                # /api/machines/<id>/<action>
                if len(parts) >= 4:
                    pid = parts[2]
                    action = parts[3]
                    if action == "bind":
                        if payload.get("debugger"):
                            return self._json(self.app.manager.bind_machine_to_debugger(
                                pid, str(payload.get("debugger"))))
                        return self._json(self.app.manager.bind_machine(pid, payload))
                    if action == "unbind":
                        return self._json(self.app.manager.unbind_machine(
                            pid, payload.get("source") or payload.get("id") or ""))
                    if action in ("symbols", "axf"):
                        body = dict(payload or {})
                        body["profile"] = pid
                        return self._json(self.app.update_catalog_source(body))
                    return self._json({"ok": False, "error": "unknown machine action"}, 404)
                return self._json({"ok": False, "error": "unknown machine api"}, 404)
            if path == "/api/profiles/create":
                return self._json(self.app.create_profile(payload))
            if path == "/api/profiles/config":
                return self._json(self.app.save_profile_config(
                    payload, manual=bool(payload.get("manual"))))
            if path == "/api/profiles/build":
                return self._json(self.app.build_profile(payload.get("id")))
            if path == "/api/chip/probe":
                return self._json(self.app.probe_chip_now())
            if path == "/api/read":
                return self._json(self.app.read_value(payload))
            if path in ("/api/reset", "/api/control/reset"):
                return self._json(self.app.reset_target(payload))
            if path == "/api/reginfo/import":
                return self._json(self.app.import_reginfo(payload))
            if path == "/api/write":
                return self._json(self.app.write_value(payload))
            if path == "/api/record":
                return self._json(self.app.record(payload))
            if path == "/api/record-cache/save":
                res = self.app.record_cache.save_session(payload.get("session") or None)
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/record-cache/open":
                # 打开某个历史会话（uid）回看；session 为空 = 回到实时会话
                res = self.app.record_cache.open_session(payload.get("session") or None)
                return self._json(res, 200 if res.get("ok") else 400)
            if path in ("/api/catalog/axf", "/api/catalog/source/update"):
                # 按本机路径更新 AXF/SVD/头文件并立即重建符号表（不复制文件）
                return self._json(self.app.update_catalog_source(payload))
            if path == "/api/catalog/reload":
                if any(payload.get(k) for k in ("axf", "svd", "header", "table", "map")):
                    # 兼容：带源文件路径时等价于 /api/catalog/axf
                    return self._json(self.app.update_catalog_source(payload))
                try:
                    with self.app.catalog_lock:
                        data = self.app.regenerate_catalog()
                        self.app.catalog = data
                    return self._json({"ok": True, "catalog": self.app.catalog})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 500)
            if path == "/api/probe":
                # 只做一次握手/读 CPUID, 不切换源
                client = ocd.TclClient(str(payload.get("host") or "127.0.0.1"),
                                       int(payload.get("port") or 6666), timeout=3.0)
                try:
                    client.connect()
                    client.install_reader()
                    cpuid = client.read_words(0xE000ED00, 1)[0]
                finally:
                    client.close()
                return self._json({"ok": True, "cpuid": cpuid})
            return self._json({"ok": False, "error": "unknown api"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.app.last_connect_error = str(exc)
            return self._json({"ok": False, "error": str(exc)}, 500)

    # ---- SSE ----
    def _stream(self) -> None:
        app = self.app
        q = app.hub.subscribe()
        cid, cno = app.presence_add()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 1000\n\n")
            self._sse_send({"type": "hello",
                            "status": app.status_payload(),
                            "clients": app.hub.count(),
                            "clientId": cid,
                            "clientNo": cno,
                            "presence": app.presence_payload(),
                            "config": {"signals": [s.to_dict() for s in app.sampler.signals],
                                       "rate": app.sampler.rate,
                                       "signal_flags": app.signal_flags_snapshot()}})
            self.wfile.flush()
            app.hub.publish({"type": "presence", "presence": app.presence_payload()})
            last_status = time.monotonic()
            last_ping = time.monotonic()
            while app.running:
                try:
                    first = q.get(timeout=1.0)
                except queue.Empty:
                    now = time.monotonic()
                    if now - last_status >= 1.0:
                        self._sse_send({"type": "status", "status": app.status_snapshot()})
                        last_status = now
                    if now - last_ping >= 15.0:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = now
                    continue
                batch = [first]
                deadline = time.monotonic() + 0.045
                while len(batch) < 400:
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        break
                    try:
                        batch.append(q.get(timeout=remain))
                    except queue.Empty:
                        break
                samples: List[Any] = []
                others: List[Dict[str, Any]] = []
                for item in batch:
                    if item.get("type") == "s":
                        samples.extend(item.get("b") or [])
                    else:
                        others.append(item)
                for item in others:
                    self._sse_send(item)
                if samples:
                    self._sse_send({"type": "s", "b": samples})
                now = time.monotonic()
                if now - last_status >= 1.0:
                    self._sse_send({"type": "status", "status": app.status_snapshot()})
                    last_status = now
                if now - last_ping >= 15.0:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = now
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            app.hub.unsubscribe(q)
            app.presence_remove(cid)
            app.hub.publish({"type": "presence", "presence": app.presence_payload()})

    def _sse_send(self, obj: Dict[str, Any]) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.wfile.write(b"data: " + data + b"\n\n")
        self.wfile.flush()

    # ---- static ----
    def _static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        rel = unquote(path.lstrip("/"))
        full = os.path.abspath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.abspath(WEB_DIR) + os.sep):
            return self._json({"ok": False, "error": "forbidden"}, 403)
        if not os.path.isfile(full):
            return self._json({"ok": False, "error": "not found"}, 404)
        ctype = _mime(full)
        with open(full, "rb") as f:
            data = f.read()
        self._bytes(data, ctype)


def _mime(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return {
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".woff2": "font/woff2",
    }.get(ext, "application/octet-stream")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
def parse_args(argv: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description="MotorScope - OpenOCD motor current scope")
    ap.add_argument("--port", type=int, default=8765, help="HTTP 端口 (默认 8765)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="本地 HTTP 绑定地址（默认 127.0.0.1；0.0.0.0 会同时把本地端口开到局域网）")
    ap.add_argument("--lan-port", type=int, default=0,
                    help="可选：额外的局域网固定出口端口（默认 0=关闭；80 需要管理员/portproxy）")
    ap.add_argument("--project", default="", help="DR2159_Project 目录")
    ap.add_argument("--axf", default="", help="AXF 路径")
    ap.add_argument("--header", default="", help="cw32l011.h 路径")
    ap.add_argument("--signals", default="", help="signals.json 路径")
    ap.add_argument("--openocd", default="", help="OpenOCD 根目录")
    ap.add_argument("--iface", default="", help="接口 cfg")
    ap.add_argument("--target", default="", help="目标 cfg")
    ap.add_argument("--attach", default="", help="附加到已有 tcl_port, 如 127.0.0.1:6666")
    ap.add_argument("--auto", action="store_true", help="启动后自动连接 OpenOCD")
    ap.add_argument("--sim", action="store_true",
                    help="启用仿真能力；默认仍保持未连接（不自动开始采样）")
    ap.add_argument("--sim-connect", action="store_true",
                    help="启动后自动连接仿真源（演示用；普通启动不要加）")
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    ap.add_argument("--rate", type=float, default=100.0, help="默认采样率 Hz")
    ap.add_argument("--history-points", type=int, default=40000,
                    help="内存历史环形缓冲点数（默认 40000；200 Hz 下约 200 秒，"
                         "更早的数据看录制缓存）")
    ap.add_argument("--record-cache-dir", default=os.path.join(HERE, ".record-cache"),
                    help="服务端分块压缩录制缓存目录（默认 ./.record-cache）")
    ap.add_argument("--record-cache-limit-mb", type=int, default=4096,
                    help="缓存总容量上限 MB（默认 4096；超限循环覆盖）")
    ap.add_argument("--record-cache-block-points", type=int, default=2000,
                    help="单个数据块最大点数（默认 2000）")
    ap.add_argument("--record-cache-keep", type=int, default=24,
                    help="保留最近多少个历史录制会话（默认 24；已固定的会话不计数）")
    ap.add_argument("--no-record-cache", action="store_true", help="关闭服务端录制缓存")
    ap.add_argument("--pipeline-log", action="store_true",
                    help="启用 Pipeline v5 事件日志（默认只读快照；会写 runtime/pipeline.log.jsonl）")
    ap.add_argument("--pipeline-store", action="store_true",
                    help="启用 Pipeline v5 SampleStore/Recorder（默认关闭；录制写 runtime/.recordings）")
    ap.add_argument("--verbose", action="store_true", help="打印 OpenOCD / HTTP 日志")
    return ap.parse_args(argv)


def _lan_rank(ip: str) -> Tuple[int, str]:
    """局域网地址排序：默认路由/常见家用网段优先，虚拟网卡（172.x）靠后."""
    if ip.startswith("192.168."):
        return (0, ip)
    if ip.startswith("10."):
        return (1, ip)
    if ip.startswith("172."):
        try:
            second = int(ip.split(".")[1])
        except (ValueError, IndexError):
            second = 0
        if 16 <= second <= 31:
            return (2, ip)
    return (3, ip)


def lan_ipv4_addresses() -> List[str]:
    """本机可用的 IPv4 地址（默认路由优先，其次 192.168/10/172.16-31）."""
    ips = set()
    default_ip = ""
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET, socket.SOCK_STREAM):
            ip = str(info[4][0])
            if ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0":
                continue
            ips.add(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))   # 只查路由，不真正发包
            default_ip = str(s.getsockname()[0])
            if default_ip and not default_ip.startswith("127.") and default_ip != "0.0.0.0":
                ips.add(default_ip)
        finally:
            s.close()
    except OSError:
        pass
    ordered = sorted(ips, key=_lan_rank)
    if default_ip and default_ip in ordered:
        ordered.remove(default_ip)
        ordered.insert(0, default_ip)
    return ordered


def setup_windows_portproxy(lan_port: int, local_port: int) -> Tuple[bool, str]:
    """把 0.0.0.0:<lan_port> 转发到 127.0.0.1:<local_port>（需管理员）.

    只更新已存在的 v4tov4 规则；不新增，避免和别的 80 服务冲突。
    """
    if os.name != "nt":
        return False, "仅 Windows 支持 portproxy"
    netsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         "System32", "netsh.exe")
    if not os.path.isfile(netsh):
        netsh = "netsh"
    cmd = [netsh, "interface", "portproxy", "set", "v4tov4",
           "listenport=%d" % lan_port, "listenaddress=0.0.0.0",
           "connectport=%d" % local_port, "connectaddress=127.0.0.1"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except Exception as exc:
        return False, str(exc)
    if p.returncode == 0:
        return True, ""
    msg = ((p.stdout or "") + (p.stderr or "")).strip()
    return False, (msg[:300] or "netsh 返回 %d" % p.returncode)


_WIN_TIMER_RES = False


def set_windows_timer_resolution(on: bool = True) -> bool:
    """把 Windows 定时器精度提到 1ms.

    采样线程靠 Event.wait 定时, 而 Windows 上它的粒度默认是 15.6ms:
    任何小于 15.6ms 的等待都会变成 15.6ms. 不调这个, 100 Hz 目标实际只能
    到 ~60 Hz, 250/300 Hz 更不可能; 调完之后 1ms 级等待是 ~1.5-2ms.
    """
    global _WIN_TIMER_RES
    if os.name != "nt" or _WIN_TIMER_RES == on:
        return _WIN_TIMER_RES
    try:
        import ctypes
        winmm = ctypes.WinDLL("winmm")
        fn = winmm.timeBeginPeriod if on else winmm.timeEndPeriod
        if fn(1) == 0:
            _WIN_TIMER_RES = on
    except Exception:
        pass
    return _WIN_TIMER_RES


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        # Windows 真控制台让 Python 走 Unicode API (PEP 528), 不要强改;
        # 管道/日志 (isatty=False) 用 UTF-8, 便于重定向和本仓库的测试抓取.
        if os.name != "nt" or not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if os.name != "nt" or not sys.stderr.isatty():
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = parse_args(argv)
    set_windows_timer_resolution(True)
    # 采样线程要 5ms 一次；默认 5ms 的 GIL 切换粒度会被重请求（截图/大历史）
    # 整段占住，SWD 传输跟着劣化。调到 1ms，让采样线程及时拿到 CPU。
    try:
        sys.setswitchinterval(0.001)
    except Exception:
        pass
    app = App(args)

    server = None
    port = args.port
    for attempt in range(12):
        try:
            server = Server((args.host, port), Handler)
            break
        except OSError as exc:
            if attempt == 11:
                print("无法监听 %s:%d: %s" % (args.host, port, exc))
                return 1
            port += 1
    server.app = app  # type: ignore[attr-defined]
    lan_port = int(getattr(args, "lan_port", 0) or 0)
    lan_server = None
    lan_proxy = False
    lan_active_port = port
    lan_error = ""
    lan_attempt = bool(lan_port) and lan_port != port
    if lan_attempt:
        try:
            lan_server = Server(("0.0.0.0", lan_port), Handler)
            lan_server.app = app  # type: ignore[attr-defined]
            lan_active_port = lan_port
        except OSError as exc:
            lan_error = str(exc)
            # 80 常被 Windows iphlpsvc 的 portproxy 占着；改规则指向本地端口
            ok, msg = setup_windows_portproxy(lan_port, port)
            if ok:
                lan_proxy = True
                lan_error = ""
                lan_active_port = lan_port
            else:
                lan_error = "%s；portproxy: %s" % (exc, msg)
                lan_active_port = port

    lan_visible = bool(lan_server or lan_proxy or
                       (args.host in ("0.0.0.0", "", "::") and lan_port in (0, port)))
    url = "http://%s:%d/" % (args.host if args.host != "0.0.0.0" else "127.0.0.1", port)
    lan = lan_ipv4_addresses()
    # 即使局域网共享关闭，也把本机 LAN IP 报给前端，分享链接优先用 192.*；
    # 分享链接是否可达取决于是否打开共享（主开关/--host 0.0.0.0）。
    app.lan_ips = list(lan)
    app.lan_port = int(lan_active_port) if lan_visible else 0
    print("MotorScope %s" % VERSION)
    print("  UI   : %s" % url)
    if lan_visible:
        for i, ip in enumerate(lan):
            print("  %s: http://%s:%d/" % ("LAN " if i == 0 else "LAN+", ip, lan_active_port))
        if lan_server is not None:
            print("  INFO : 局域网固定出口 :%d（本地端口变化不影响）" % lan_active_port)
        elif lan_proxy:
            print("  INFO : 局域网 :%d 由 Windows portproxy 转发到 127.0.0.1:%d"
                  % (lan_active_port, port))
        print("  WARN : 局域网可读/写目标内存、复位；无鉴权，仅限可信网络")
        app.add_log("局域网端口 %d（本地 %d，无鉴权）" % (lan_active_port, port))
    elif lan_error:
        print("  WARN : 局域网 %d 端口不可用（%s），本地仍可用"
              % (lan_port, lan_error))
        print("         管理员可执行: netsh interface portproxy set v4tov4 "
              "listenport=%d listenaddress=0.0.0.0 connectport=%d "
              "connectaddress=127.0.0.1" % (lan_port, port))
    else:
        print("  LAN  : 关闭（--lan-port 0 或 --host 127.0.0.1）")
    print("  AXF  : %s" % app.axf)
    print("  JSON : %s" % app.signals_path)
    if app.record_cache.enabled:
        print("  CACHE: %s（上限 %d MB，块 %d 点）" % (
            app.record_cache.root, app.record_cache.limit_bytes // (1024 * 1024),
            app.record_cache.block_points))
    else:
        print("  CACHE: 关闭（%s）" % (app.record_cache.error or "--no-record-cache"))
    oc = app._openocd_info()
    print("  OCD  : %s" % (oc.get("exe") or "not found"))
    print("  Ctrl+C 退出")

    def _atexit():
        try:
            app.shutdown()
        except Exception:
            pass
        try:
            set_windows_timer_resolution(False)
        except Exception:
            pass
    atexit.register(_atexit)

    # 自定义源服务开机自启（如 CH906A 桥+面板）：脚本没启动时由本服务拉起。
    # own="boot"：断开采样源不停进程，只有本服务退出才停。
    def _autostart_launches() -> None:
        time.sleep(1.2)
        for inst in list(getattr(app.manager, "sources", {}).values()):
            # 不限 attach：OpenOCD 也带 TCL，任何配了 launch 的源都同样处理
            # （MotorScope 自管的 openocd 源没有 launch 配置，不受影响）
            if not inst._launch_cfg():
                continue
            try:
                host = str((inst.connection or {}).get("host") or "127.0.0.1")
                port = int((inst.connection or {}).get("port") or 0)
                app.manager._ensure_launch(inst, host, port, own="boot")
            except Exception as exc:
                app.add_log("自动启动 %s 服务失败: %s" % (inst.label, exc))
    threading.Thread(target=_autostart_launches, name="motor-scope-autostart",
                     daemon=True).start()

    app.sampler.start()
    # SSE 每秒给每个客户端发 status；由后台线程刷新快照，避免把拼装开销
    # （机型目录/端口探测/config）摊到 SSE 线程上挤掉样本批次。
    threading.Thread(target=app._status_snapshot_loop,
                     name="motor-scope-status-snapshot", daemon=True).start()

    if lan_server is not None:
        threading.Thread(target=lan_server.serve_forever,
                         kwargs={"poll_interval": 0.25},
                         name="motor-scope-lan", daemon=True).start()

    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    if args.sim:
        # 有 --sim 也不自动连接：启动即“未连接/未采样”，避免每次开页面
        # 都先跑一个仿真源。需要演示自动跑时显式加 --sim-connect。
        app.add_log("仿真模式：启动不自动连接，请在网页点仿真源的“连接”")
    if args.sim_connect:
        try:
            app.connect({"mode": "sim"})
        except Exception as exc:
            app.add_log("仿真启动失败: %s" % exc)
    elif args.attach:
        try:
            host, _, p = args.attach.partition(":")
            app.connect({"mode": "attach", "host": host or "127.0.0.1",
                         "port": int(p or 6666)})
        except Exception as exc:
            app.add_log("附加失败: %s" % exc)
    elif args.auto:
        threading.Thread(target=app.auto_connect, name="auto-connect", daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n退出...")
    finally:
        app.shutdown()
        if lan_server is not None:
            try:
                lan_server.shutdown()
                lan_server.server_close()
            except Exception:
                pass
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
