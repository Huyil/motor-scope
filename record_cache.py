#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MotorScope 服务端分块压缩录制缓存（旁路存储）。

设计要点
--------
- 与现有实时链路完全解耦：采样线程只做一次非阻塞 ``append()``，真正的压缩/落盘
  在独立 writer 线程里完成；``/api/history``、SSE、``Recorder``/CSV 语义不变。
- 每个“录制会话”一个目录 ``session-<时间>-<随机>/``，会话内数据按块写盘：
  ``blk-000001.bin``（zlib 压缩的二进制块）。块在满 ``block_points``（默认 2000）
  或最长 5 秒时落盘（低速率下也不会无限积压）。元数据 ``meta.json`` 保存信号列、
  块索引（含每通道 min/max）、总量、saved/clearable 状态。
- 块格式（压缩前）::

      header: magic(4s)="MSMC", version(H), channels(H), seq(I),
              start_ms(d), count(I), reserved(I)   # struct "<4sHHIdII"
      ts:     int32 offset_ms * (count-1)          # 相对 start_ms 的毫秒偏移
      data:   int32 values[count * channels]       # 行优先，浮点列保存 IEEE754 bits
      nulls:  ceil(count * channels / 8) bytes   # V2：行优先、字节内低位在前，1 表示缺失

  V1 不含 nulls；整数列无法区分原来的占位与同值整数，只能按原值读。
  V2 缺失位置的 data 写 0，nulls 末字节的未用位也写 0。
  整个 header+payload 用 stdlib zlib 压缩后落盘，临时文件 + os.replace 原子替换。
- 总容量默认 4 GB（可配）。超限清理顺序：
    1. 已结束且未“固定”的会话，按创建时间从旧到新；
    2. 已固定（saved）的已结束会话，按创建时间从旧到新（即“最旧 saved 循环覆盖”）；
    3. 仍超限时，裁掉当前活动会话最旧的块（保留最新 1 块，绝不删正在写入的块）。
  当前活动会话不会被整体删除；若单块就超过上限，则允许短暂超限并记录 error。
- **历史会话保留**：每个会话有自己的 ``uid``（= ``id``）和当时固定的信号列
  （``signals``）+ 机型（``machine``）+ 前端配置快照（``config``）。进程重启后
  不再删除未固定的会话（旧行为是启动就清掉，导致“重启后看不到历史波形”）：
  按 ``keep_sessions``（默认 24）保留最近的会话，超出后才淘汰最老的未固定会话，
  再按上面 1/2/3 的顺序做容量清理。
- 时间戳：会话内 ``t_ms`` 相对“录制它的那个进程”的启动时刻。跨进程恢复的会话
  （``recovered=true``）对外统一重定基到该会话自己的起点（``t0``），这样历史会话
  的时间轴从 0 开始，不会和当前进程的实时时间轴混在一起。
- 会话视图：``open_session(uid)`` 只是“看旧会话”（``_view_id``），不影响正在写入的
  活动会话；新会话开始写入时自动回到实时视图。``info()/overview()/window()``
  默认看视图会话，可显式传 ``session=uid``。
"""
from __future__ import annotations

import json
import math
import os
import queue
import secrets
import shutil
import struct
import threading
import time
import zlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAGIC = b"MSMC"
LEGACY_BLOCK_VERSION = 1
CACHE_VERSION = 2
BLOCK_HEADER = struct.Struct("<4sHHIdII")
# magic, version, channels, block seq, start_ms, count, reserved
DEFAULT_LIMIT_BYTES = 4096 * 1024 * 1024
DEFAULT_BLOCK_POINTS = 2000
DEFAULT_KEEP_SESSIONS = 24      # 保留最近多少个历史会话（含未固定的）
DEFAULT_FLUSH_SECONDS = 5.0       # 采样停止/低速率时，半块最长等待时间
DEFAULT_MAX_BLOCK_SECONDS = 5.0   # 连续采样时，半块最长积压时间
QUEUE_MAX = 20000
META_NAME = "meta.json"


def _atomic_json(path: str, data: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _clamp_int32(v: Any) -> int:
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return 0
    if n > 2147483647:
        return 2147483647
    if n < -2147483648:
        return -2147483648
    return n


def _signal_meta(sig: Any) -> Dict[str, Any]:
    """把 Signal 对象或 dict 归一化成缓存信号元数据。"""
    get = sig.get if isinstance(sig, dict) else (lambda k, d=None: getattr(sig, k, d))
    sid = str(get("id") or get("name") or "")
    out = {
        "id": sid,
        "name": str(get("name") or sid),
        "unit": str(get("unit") or ""),
        "float": bool(get("float")),
    }
    key = str(get("key") or "")
    if key:
        out["key"] = key
    for key, default in (("scale", 1.0), ("offset", 0.0)):
        try:
            out[key] = float(get(key)) if get(key) is not None else default
        except (TypeError, ValueError):
            out[key] = default
    # 这些字段只影响显示，不影响原始数据解释
    for key in ("color", "axis"):
        val = get(key)
        if val not in (None, ""):
            out[key] = str(val)
    # 地址/宽度/符号也存下来：会话万一没有配置快照，也能按它重建“当时的行”
    for key, conv in (("addr", int), ("size", int)):
        val = get(key)
        if val is not None:
            try:
                out[key] = conv(val)
            except (TypeError, ValueError):
                pass
    if get("signed") is not None:
        out["signed"] = bool(get("signed"))
    return out


def _sig_key(signals: Sequence[Dict[str, Any]]) -> Tuple[Any, ...]:
    """信号列指纹：顺序、缩放/偏移、单位或 float 解释变化都必须换会话。

    用 ``key``（源ID::局部ID）优先：多源同名信号是不同列，不能因为局部名相同
    就被当成同一列复用。
    """
    return tuple((s.get("key") or s.get("id"), s.get("scale"), s.get("offset"),
                  s.get("unit"), bool(s.get("float")))
                 for s in signals)


def _read_block_layout(path: str):
    """校验压缩流及块布局，返回未解包的数据和各部分位置。"""
    with open(path, "rb") as f:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(f.read())
    if not decoder.eof or decoder.unused_data:
        raise ValueError("invalid compressed block length")
    if len(raw) < BLOCK_HEADER.size:
        raise ValueError("block too short")
    header = BLOCK_HEADER.unpack_from(raw)
    magic, version, channels, _seq, start_ms, count, reserved = header
    if magic != MAGIC:
        raise ValueError("bad block magic")
    if version not in (LEGACY_BLOCK_VERSION, CACHE_VERSION):
        raise ValueError("unsupported block version %s" % version)
    if not channels or not count or reserved or not math.isfinite(start_ms):
        raise ValueError("bad block header")
    data_off = BLOCK_HEADER.size + (count - 1) * 4
    n_val = count * channels
    null_off = data_off + n_val * 4
    has_nulls = version == CACHE_VERSION
    expected_size = null_off + ((n_val + 7) // 8 if has_nulls else 0)
    if len(raw) != expected_size:
        raise ValueError("bad block payload length")
    if has_nulls and n_val % 8 and raw[-1] >> (n_val % 8):
        raise ValueError("nonzero missing bitmap padding")
    return raw, header, data_off, null_off


def read_block(path: str) -> List[List[Any]]:
    """返回 ``[[t_ms, [int32 | None, ...]], ...]``，浮点列仍以 bits 返回。"""
    raw, header, data_off, null_off = _read_block_layout(path)
    _, version, channels, _, start_ms, count, _ = header
    offsets = struct.unpack_from("<%di" % (count - 1), raw, BLOCK_HEADER.size)
    vals = struct.unpack_from("<%di" % (count * channels), raw, data_off)
    bitmap = memoryview(raw)[null_off:] if version == CACHE_VERSION else None
    has_missing = bitmap is not None and any(bitmap)
    rows: List[List[Any]] = []
    last_offset = 0
    for i in range(count):
        offset = offsets[i - 1] if i else 0
        if offset < last_offset:
            raise ValueError("nonmonotonic timestamp offsets")
        last_offset = offset
        base = i * channels
        values: List[Optional[int]] = list(vals[base:base + channels])
        if has_missing:
            for j in range(channels):
                pos = base + j
                if bitmap[pos >> 3] & (1 << (pos & 7)):
                    if values[j] != 0:
                        raise ValueError("nonzero missing sample")
                    values[j] = None
        rows.append([start_ms + offset, values])
    return rows


def block_header(path: str) -> Dict[str, Any]:
    """返回块头信息（测试/诊断用）。"""
    raw, header, _, _ = _read_block_layout(path)
    magic, version, channels, seq, start_ms, count, reserved = header
    return {
        "magic": magic, "version": version, "channels": channels, "seq": seq,
        "start_ms": start_ms, "count": count, "reserved": reserved,
        "raw_size": len(raw),
    }


class RecordCache:
    """分块压缩缓存管理器。线程安全；``append()`` 永不阻塞采样线程。"""

    def __init__(self, root: Optional[str], limit_bytes: int = DEFAULT_LIMIT_BYTES,
                 block_points: int = DEFAULT_BLOCK_POINTS, enabled: bool = True,
                 logger=None, flush_seconds: float = DEFAULT_FLUSH_SECONDS,
                 max_block_seconds: float = DEFAULT_MAX_BLOCK_SECONDS,
                 keep_sessions: int = DEFAULT_KEEP_SESSIONS):
        self.root = os.path.abspath(os.path.expanduser(root)) if root else ""
        self.limit_bytes = max(1024 * 1024, int(limit_bytes or DEFAULT_LIMIT_BYTES))
        self.block_points = max(10, min(50000, int(block_points or DEFAULT_BLOCK_POINTS)))
        self.keep_sessions = max(1, min(500, int(keep_sessions or DEFAULT_KEEP_SESSIONS)))
        self.flush_seconds = max(0.05, float(flush_seconds or DEFAULT_FLUSH_SECONDS))
        self.max_block_seconds = max(1.0, float(max_block_seconds or DEFAULT_MAX_BLOCK_SECONDS))
        self.logger = logger or (lambda _msg: None)
        self.enabled = bool(enabled and self.root)
        self.error = ""
        self._lock = threading.RLock()
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._current_id: Optional[str] = None
        self._view_id: Optional[str] = None      # 浏览历史会话；None = 跟实时会话
        self._total_bytes = 0
        self._desired_signals: List[Dict[str, Any]] = []
        self._desired_key: Tuple[Any, ...] = ()
        self._desired_config: Dict[str, Any] = {}
        self._desired_machine = ""
        self._active_signals: List[Dict[str, Any]] = []
        self._active_key: Tuple[Any, ...] = ()
        self._pending: List[List[Any]] = []
        self._pending_signals: List[Dict[str, Any]] = []
        self._pending_key: Tuple[Any, ...] = ()
        self._last_flush = time.monotonic()
        self._pending_since = 0.0
        self._dropped = 0
        self._closed = False
        self._queue: "queue.Queue[Tuple[Any, ...]]" = queue.Queue(maxsize=QUEUE_MAX)
        self._thread: Optional[threading.Thread] = None
        if not self.enabled:
            self.error = "disabled"
            return
        try:
            os.makedirs(self.root, exist_ok=True)
            self._load_and_cleanup()
            self._thread = threading.Thread(target=self._writer_loop,
                                            name="motor-scope-record-cache",
                                            daemon=True)
            self._thread.start()
        except Exception as exc:
            self.enabled = False
            self.error = str(exc)
            self.logger("录制缓存初始化失败: %s" % exc)

    # ------------------------------------------------------------ 生命周期 / 配置
    def configure(self, signals: Sequence[Any], config: Optional[Dict[str, Any]] = None,
                  machine: str = "") -> None:
        """采样通道配置变化时调用；下一次写入会先结束旧会话再开新会话。

        ``config`` / ``machine`` 是可选的“当时的前端配置/机型”，会写进会话元数据，
        以后打开历史会话时用它还原固定波形（颜色/换算/单位/轴）。
        """
        if not self.enabled:
            return
        meta: List[Dict[str, Any]] = []
        for sig in signals or []:
            item = _signal_meta(sig)
            if item.get("id"):
                meta.append(item)
        key = _sig_key(meta)
        with self._lock:
            self._desired_signals = meta
            self._desired_key = key
            if isinstance(config, dict) and config:
                self._desired_config = dict(config)
            if machine:
                self._desired_machine = str(machine)
            rotate = bool(self._current_id and self._active_key and key != self._active_key)
        # 让 writer 尽快结束旧会话，而不是等下一批样本；不阻塞调用方。
        if rotate:
            try:
                self._queue.put_nowait(("rotate", None))
            except queue.Full:
                pass

    def set_config(self, config: Optional[Dict[str, Any]], machine: str = "",
                   only_if_empty: bool = False) -> None:
        """把前端配置快照绑定到当前会话（重启后打开历史会话时还原这套波形）。

        只更新元数据，不动数据块；与上一次相同则跳过写盘。
        ``only_if_empty=True`` 时只在会话还没有配置快照时写入（用于
        ``/api/config`` 这种较小的通道配置兜底，不覆盖真正的 profile 快照）。
        """
        if not self.enabled:
            return
        cfg = dict(config) if isinstance(config, dict) else {}
        with self._lock:
            if machine:
                self._desired_machine = str(machine)
            if cfg:
                self._desired_config = cfg
            sess = self._session_by_id(self._current_id)
            if sess and sess.get("active"):
                if only_if_empty and sess.get("config"):
                    return
                same = (sess.get("config") == cfg
                        and (not machine or sess.get("machine") == str(machine)))
                if not same:
                    sess["config"] = cfg
                    if self._desired_machine:
                        sess["machine"] = self._desired_machine
                    self._write_meta_locked(sess)

    def set_machine(self, machine: str) -> None:
        """当前机型变化时只更新“会话归属机型”，不影响通道指纹。"""
        if not self.enabled:
            return
        name = str(machine or "")
        with self._lock:
            self._desired_machine = name
            sess = self._session_by_id(self._current_id)
            if sess and sess.get("active") and name and sess.get("machine") != name:
                sess["machine"] = name
                self._write_meta_locked(sess)

    def append(self, t_ms: float, values: Sequence[Any]) -> None:
        """采样线程调用：仅入队，不做文件 IO，不阻塞实时采样。"""
        if not self.enabled or self._closed:
            return
        try:
            vals: List[Optional[int]] = []
            for v in values:
                if v is None or (isinstance(v, float) and not math.isfinite(v)):
                    # 信号源缺帧和无效浮点值均由缺失位图表示，不占用任何整数值。
                    vals.append(None)
                elif isinstance(v, float):
                    # 浮点通道按 IEEE754 raw bits 存 int32，window 读取时再解码。
                    vals.append(struct.unpack("<i", struct.pack("<f", v))[0])
                else:
                    vals.append(_clamp_int32(v))
            self._queue.put_nowait(("s", float(t_ms), vals))
        except queue.Full:
            self._dropped += 1
        except Exception:
            self._dropped += 1

    def flush(self, timeout: float = 1.0) -> bool:
        """请求 writer 把当前未满块落盘（供 API/测试使用）。"""
        if not self.enabled or not self._thread or self._closed:
            return False
        ev = threading.Event()
        try:
            self._queue.put(("flush", ev), timeout=max(0.05, timeout))
        except queue.Full:
            return False
        return ev.wait(max(0.05, timeout))

    def finish(self, wait: bool = True, timeout: float = 5.0) -> bool:
        """结束当前会话：flush 尾部，未保存则标记 clearable。可重复调用。"""
        if not self.enabled or not self._thread or self._closed:
            return False
        ev = threading.Event()
        try:
            self._queue.put(("finish", ev), timeout=timeout)
        except queue.Full:
            return False
        return ev.wait(timeout) if wait else True

    def close(self) -> None:
        if self._closed:
            return
        self.finish(wait=True)
        self._closed = True
        if not self.enabled or not self._thread:
            return
        try:
            self._queue.put(("stop", None), timeout=2.0)
        except queue.Full:
            pass
        self._thread.join(timeout=3.0)

    def wait_idle(self, timeout: float = 3.0) -> bool:
        """测试辅助：等待队列/待写块清空。"""
        return self.flush(timeout)

    # ------------------------------------------------------------ writer
    def _writer_loop(self) -> None:
        while not self._closed:
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                with self._lock:
                    if self._pending and (time.monotonic() - self._last_flush) >= self.flush_seconds:
                        self._safe_flush_locked()
                continue
            kind = item[0]
            if kind == "stop":
                break
            if kind == "flush":
                with self._lock:
                    self._safe_flush_locked()
                item[1].set()
                continue
            if kind == "finish":
                with self._lock:
                    self._safe_flush_locked()
                    self._finish_current_locked(clearable_if_unsaved=True)
                item[1].set()
                continue
            if kind == "rotate":
                with self._lock:
                    self._safe_flush_locked()
                    self._finish_current_locked(clearable_if_unsaved=True)
                continue
            if kind == "s":
                _kind, t_ms, vals = item
                with self._lock:
                    try:
                        self._accept_sample_locked(t_ms, vals)
                    except Exception as exc:
                        self.error = "写缓存失败: %s" % exc
                        self.logger(self.error)
                        self._pending = []
                continue
        # 退出：落盘并结束会话
        with self._lock:
            self._safe_flush_locked()
            self._finish_current_locked(clearable_if_unsaved=True)

    def _accept_sample_locked(self, t_ms: float, vals: List[Optional[int]]) -> None:
        # 配置变了：先把旧会话尾部写完，再结束旧会话；新会话在下一块开始时创建。
        if self._desired_key != self._active_key:
            self._safe_flush_locked()
            self._finish_current_locked(clearable_if_unsaved=True)
        if not self._current_id or not self._session_by_id(self._current_id).get("active"):
            self._start_session_locked(self._desired_signals, self._desired_key)
        sess = self._session_by_id(self._current_id)
        if not sess or not sess.get("active"):
            return
        if len(vals) != len(sess.get("signals") or []):
            self._dropped += 1
            return
        if not self._pending:
            self._pending_since = time.monotonic()
        self._pending.append([float(t_ms), vals])
        if (len(self._pending) >= self.block_points or
                (time.monotonic() - self._pending_since) >= self.max_block_seconds):
            self._safe_flush_locked()

    def _safe_flush_locked(self) -> None:
        try:
            self._flush_pending_locked()
        except Exception as exc:
            self.error = "写缓存块失败: %s" % exc
            self.logger(self.error)
            self._pending = []

    # ------------------------------------------------------------ sessions
    def _session_by_id(self, sid: Optional[str]) -> Optional[Dict[str, Any]]:
        return self._sessions.get(sid) if sid else None

    def _new_session_meta(self, signals: Sequence[Dict[str, Any]],
                          key: Tuple[Any, ...]) -> Dict[str, Any]:
        now = time.time()
        sid = "session-%s-%s" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
                                 secrets.token_hex(3))
        path = os.path.join(self.root, sid)
        return {
            "version": CACHE_VERSION,
            "id": sid,
            "uid": sid,                 # 对外统一叫 uid（与 id 相同，稳定唯一）
            "machine": str(self._desired_machine or ""),
            "config": dict(self._desired_config or {}),
            "created": now,
            "updated": now,
            "ended_wall": None,
            "active": True,
            "saved": False,
            "clearable": False,
            "recovered": False,         # 是否是上个进程留下的历史会话
            "t0": 0.0,                  # 历史会话的时间轴原点（对外 rebase 用）
            "block_points": self.block_points,
            "limit_bytes": self.limit_bytes,
            "signals": list(signals),
            "sig_key": list(key),
            "blocks": [],
            "count": 0,
            "start": None,
            "end": None,
            "bytes": 0,
            "dir": path,
        }

    def _start_session_locked(self, signals: Sequence[Dict[str, Any]],
                              key: Tuple[Any, ...]) -> None:
        if not signals:
            return
        meta = self._new_session_meta(signals, key)
        try:
            os.makedirs(meta["dir"], exist_ok=True)
            _atomic_json(os.path.join(meta["dir"], META_NAME),
                         self._public_meta(meta))
        except Exception as exc:
            self.error = "创建缓存会话失败: %s" % exc
            self.logger(self.error)
            return
        self._sessions[meta["id"]] = meta
        self._current_id = meta["id"]
        self._view_id = None            # 实时会话开始写 → 回到实时视图
        self._active_signals = list(signals)
        self._active_key = key
        self._pending_signals = list(signals)
        self._pending_key = key

    def _finish_current_locked(self, clearable_if_unsaved: bool = True) -> None:
        sess = self._session_by_id(self._current_id)
        self._active_signals = []
        self._active_key = ()
        if not sess or not sess.get("active"):
            return
        sess["active"] = False
        sess["ended_wall"] = time.time()
        sess["updated"] = time.time()
        if not sess.get("saved"):
            sess["clearable"] = bool(clearable_if_unsaved)
        else:
            sess["clearable"] = False
        # 空会话（未写出任何块）没有保留价值
        if not sess.get("blocks"):
            self._delete_session_locked(sess["id"])
            return
        self._write_meta_locked(sess)
        if not sess.get("clearable") and not sess.get("saved"):
            # 不该发生，保底
            sess["clearable"] = True
            self._write_meta_locked(sess)
        # 会话结束后按“保留最近 N 个”淘汰；saved 会话只受容量上限约束
        self._enforce_keep_locked()

    def _write_meta_locked(self, sess: Dict[str, Any]) -> None:
        sess["updated"] = time.time()
        try:
            _atomic_json(os.path.join(sess["dir"], META_NAME), self._public_meta(sess))
        except Exception as exc:
            self.error = "写 meta 失败: %s" % exc
            self.logger(self.error)

    @staticmethod
    def _public_meta(sess: Dict[str, Any]) -> Dict[str, Any]:
        """去掉内存路径字段，落盘只保留可迁移的信息。"""
        out = dict(sess)
        out.pop("dir", None)
        return out

    # ------------------------------------------------------------ blocks
    def _flush_pending_locked(self) -> None:
        if not self._pending:
            return
        sess = self._session_by_id(self._current_id)
        if not sess or not sess.get("active"):
            # 没有活动会话（例如刚被结束）：丢掉孤立 pending，避免无限增长
            self._pending = []
            return
        if self._pending_key != self._active_key:
            self._pending = []
            return
        rows = self._pending
        self._pending = []
        self._pending_since = 0.0
        if not rows:
            return
        channels = len(sess.get("signals") or [])
        if channels <= 0:
            return
        seq = max([int(b.get("seq") or 0) for b in (sess.get("blocks") or [])] or [0]) + 1
        name = "blk-%06d.bin" % seq
        path = os.path.join(sess["dir"], name)
        start_ms = float(rows[0][0])
        count = len(rows)
        offsets = []
        for t, _vals in rows[1:]:
            off = int(round(float(t) - start_ms))
            if off < 0:
                off = 0
            if offsets and off < offsets[-1]:
                off = offsets[-1]
            offsets.append(off)
        end_ms = start_ms + (offsets[-1] if offsets else 0)
        flat: List[int] = []
        nulls = bytearray((count * channels + 7) // 8)
        mins = [None] * channels
        maxs = [None] * channels
        float_flags = [bool(s.get("float")) for s in sess["signals"]]
        for _t, vals in rows:
            for i, v in enumerate(vals):
                real = v
                if v is not None and float_flags[i]:
                    real = struct.unpack("<f", struct.pack("<i", v))[0]
                    if not math.isfinite(real):
                        real = None
                if real is None:
                    pos = len(flat)
                    nulls[pos >> 3] |= 1 << (pos & 7)
                    flat.append(0)
                    continue
                flat.append(v)
                if mins[i] is None or real < mins[i]:
                    mins[i] = real
                if maxs[i] is None or real > maxs[i]:
                    maxs[i] = real
        payload = b"".join((
            BLOCK_HEADER.pack(MAGIC, CACHE_VERSION, channels, seq, start_ms, count, 0),
            struct.pack("<%di" % len(offsets), *offsets),
            struct.pack("<%di" % len(flat), *flat),
            nulls,
        ))
        comp = zlib.compress(payload, 6)
        tmp = path + ".tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(comp)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        block = {
            "seq": seq,
            "file": name,
            "start": start_ms,
            "end": end_ms,
            "count": count,
            "size": len(comp),
            "raw_size": len(payload),
            "mins": mins,
            "maxs": maxs,
        }
        sess.setdefault("blocks", []).append(block)
        sess["count"] = int(sess.get("count") or 0) + count
        sess["start"] = sess["blocks"][0]["start"] if sess["blocks"] else None
        sess["end"] = end_ms
        sess["bytes"] = int(sess.get("bytes") or 0) + len(comp)
        self._total_bytes += len(comp)
        self._write_meta_locked(sess)
        self._last_flush = time.monotonic()
        self._enforce_limit_locked()

    # ------------------------------------------------------------ capacity
    def _delete_block_locked(self, sess: Dict[str, Any], block: Dict[str, Any]) -> None:
        try:
            os.remove(os.path.join(sess["dir"], block.get("file") or ""))
        except OSError:
            pass
        size = int(block.get("size") or 0)
        sess["bytes"] = max(0, int(sess.get("bytes") or 0) - size)
        self._total_bytes = max(0, self._total_bytes - size)

    def _delete_session_locked(self, sid: str) -> None:
        sess = self._sessions.pop(sid, None)
        if not sess:
            return
        self._total_bytes = max(0, self._total_bytes - int(sess.get("bytes") or 0))
        try:
            shutil.rmtree(sess.get("dir") or "", ignore_errors=True)
        except Exception:
            pass
        if self._current_id == sid:
            self._current_id = None

    def _enforce_limit_locked(self) -> None:
        if self.limit_bytes <= 0 or self._total_bytes <= self.limit_bytes:
            if self.error.startswith("缓存超过上限"):
                self.error = ""
            return
        # 1) clearable 会话（旧 → 新）
        finished = [s for s in self._sessions.values()
                    if not s.get("active") and s.get("clearable")]
        for sess in sorted(finished, key=lambda x: x.get("created") or 0):
            if self._total_bytes <= self.limit_bytes:
                return
            self._delete_session_locked(sess["id"])
            self.logger("缓存超限，清理未保存会话 %s" % sess["id"])
        # 2) 最旧 saved 会话循环覆盖
        saved = [s for s in self._sessions.values()
                 if not s.get("active") and s.get("saved")]
        for sess in sorted(saved, key=lambda x: x.get("created") or 0):
            if self._total_bytes <= self.limit_bytes:
                return
            self._delete_session_locked(sess["id"])
            self.logger("缓存超限，覆盖最旧已保存会话 %s" % sess["id"])
        # 3) 当前活动会话：只裁最旧的块，保留最新一块（正在写/刚写的块不删）
        sess = self._session_by_id(self._current_id)
        if sess:
            while self._total_bytes > self.limit_bytes and len(sess.get("blocks") or []) > 1:
                block = sess["blocks"].pop(0)
                self._delete_block_locked(sess, block)
                sess["count"] = max(0, int(sess.get("count") or 0) - int(block.get("count") or 0))
                sess["start"] = sess["blocks"][0]["start"] if sess["blocks"] else None
                sess["end"] = sess["blocks"][-1]["end"] if sess["blocks"] else None
                self._write_meta_locked(sess)
                self.logger("缓存超限，裁掉当前会话最旧块 %s/%s"
                            % (sess["id"], block.get("file")))
        if self._total_bytes > self.limit_bytes:
            self.error = ("缓存超过上限 %d 字节，当前会话仅保留最新块；"
                          "请保存/清理缓存或调大 --record-cache-limit-mb" % self.limit_bytes)
            self.logger(self.error)

    # ------------------------------------------------------------ 启动扫描/修复
    def _load_and_cleanup(self) -> None:
        now = time.time()
        for name in sorted(os.listdir(self.root)):
            path = os.path.join(self.root, name)
            if not os.path.isdir(path) or not name.startswith("session-"):
                continue
            meta_path = os.path.join(path, META_NAME)
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if not isinstance(meta, dict):
                    raise ValueError("bad meta")
            except Exception:
                shutil.rmtree(path, ignore_errors=True)
                continue
            meta["dir"] = path
            if not meta.get("id"):
                meta["id"] = name
            meta.setdefault("blocks", [])
            meta.setdefault("signals", [])
            meta.setdefault("saved", False)
            meta.setdefault("clearable", False)
            # 索引修复：丢掉文件缺失的块，删除没有索引的孤儿块
            valid = []
            referenced = set()
            for block in meta["blocks"]:
                if not isinstance(block, dict):
                    continue
                fname = str(block.get("file") or "")
                if not fname or not os.path.isfile(os.path.join(path, fname)):
                    continue
                valid.append(block)
                referenced.add(fname)
            for fname in os.listdir(path):
                if fname.startswith("blk-") and fname not in referenced:
                    try:
                        os.remove(os.path.join(path, fname))
                    except OSError:
                        pass
                elif fname.endswith(".tmp"):
                    try:
                        os.remove(os.path.join(path, fname))
                    except OSError:
                        pass
            try:
                valid.sort(key=lambda b: int(b.get("seq") or 0))
            except (TypeError, ValueError):
                valid.sort(key=lambda b: str(b.get("file") or ""))
            meta["blocks"] = valid
            meta["bytes"] = sum(int(b.get("size") or 0) for b in valid)
            meta["count"] = sum(int(b.get("count") or 0) for b in valid)
            meta["start"] = valid[0]["start"] if valid else None
            meta["end"] = valid[-1]["end"] if valid else None
            # 上次进程异常退出：active 会话按“已结束”处理（不再删除，作为历史保留）
            if meta.get("active"):
                meta["active"] = False
                meta["ended_wall"] = meta.get("ended_wall") or now
                if not meta.get("saved"):
                    meta["clearable"] = True
            # 历史会话：跨进程恢复后按会话自己的起点重定基（时间轴从 0 开始）
            meta["recovered"] = True
            meta.setdefault("uid", meta["id"])
            meta.setdefault("machine", "")
            meta.setdefault("config", {})
            try:
                meta["t0"] = float(meta.get("t0") or (valid[0]["start"] if valid else 0.0))
            except (TypeError, ValueError):
                meta["t0"] = 0.0
            if not valid and not meta.get("saved") and not meta.get("config"):
                # 既没数据也没有配置快照的空壳才删
                shutil.rmtree(path, ignore_errors=True)
                continue
            self._sessions[meta["id"]] = meta
            self._total_bytes += int(meta.get("bytes") or 0)
            try:
                _atomic_json(meta_path, self._public_meta(meta))
            except Exception:
                pass
        self._current_id = None
        self._enforce_keep_locked()
        self._enforce_limit_locked()
        # 启动时不自动进入某个历史会话的“视图”，避免实时页面被旧会话的时间轴拽走；
        # 需要回看时显式 open_session(uid)（前端会挑最近一个会话打开）。

    def _finished_sessions(self) -> List[Dict[str, Any]]:
        return [s for s in self._sessions.values() if not s.get("active")]

    def _newest_session_id(self) -> Optional[str]:
        cand = [s for s in self._finished_sessions() if s.get("blocks")]
        if not cand:
            return None
        return max(cand, key=lambda s: float(s.get("created") or 0)).get("id")

    def _enforce_keep_locked(self) -> None:
        """只保留最近 ``keep_sessions`` 个未固定会话；saved 会话不受条数限制。"""
        if self.keep_sessions <= 0:
            return
        unsaved = [s for s in self._finished_sessions() if not s.get("saved")]
        if len(unsaved) <= self.keep_sessions:
            return
        unsaved.sort(key=lambda s: float(s.get("created") or 0))
        for sess in unsaved[:len(unsaved) - self.keep_sessions]:
            if sess.get("id") in (self._current_id,):
                continue
            self.logger("历史会话超过 %d 个，淘汰最旧未固定会话 %s"
                        % (self.keep_sessions, sess.get("id")))
            if self._view_id == sess.get("id"):
                self._view_id = None
            self._delete_session_locked(sess["id"])

    # ------------------------------------------------------------ 查询/API
    def _view_meta(self, session: Optional[str] = None) -> Dict[str, Any]:
        """默认永远是“当前会话”；历史会话必须显式点名（session=uid）。

        说明：这里刻意不读 ``_view_id``。会话视图是**每个页面各自的**状态，如果服务端
        用一个全局 view 做默认值，A 页面（或某个脚本）打开历史会话会让 B 页面的
        ``/api/record-cache`` 突然指向别的会话，B 页面的时间轴/缓存窗口就会被清掉
        （表现：历史波形一闪而过、整体视图突然退回实时）。
        """
        sid = str(session or "")
        if sid:
            sess = self._session_by_id(sid)
            if sess is None:
                sess = next((x for x in self._sessions.values()
                             if str(x.get("uid") or "") == sid), None)
            return sess or {}
        return self._session_by_id(self._current_id or "") or {}

    @staticmethod
    def _rebase_base(sess: Dict[str, Any]) -> float:
        if not sess or not sess.get("recovered"):
            return 0.0
        try:
            return float(sess.get("t0") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _session_summary(sess: Dict[str, Any]) -> Dict[str, Any]:
        base = RecordCache._rebase_base(sess)
        start = sess.get("start")
        end = sess.get("end")
        return {
            "uid": str(sess.get("uid") or sess.get("id") or ""),
            "id": str(sess.get("id") or ""),
            "created": sess.get("created"),
            "ended": sess.get("ended_wall"),
            "active": bool(sess.get("active")),
            "saved": bool(sess.get("saved")),
            "recovered": bool(sess.get("recovered")),
            "machine": str(sess.get("machine") or ""),
            "count": int(sess.get("count") or 0),
            "bytes": int(sess.get("bytes") or 0),
            "blocks": len(sess.get("blocks") or []),
            "start": (float(start) - base) if start is not None else None,
            "end": (float(end) - base) if end is not None else None,
            "t0": base,
            "signals": list(sess.get("signals") or []),
            # 列表只给摘要：完整 config 快照在 open_session / window 响应里返回，
            # 避免 24 个会话 × 整份行配置每 10 秒轮询一次
            "config_rows": len(((sess.get("config") or {}).get("rows")
                                or (sess.get("config") or {}).get("signals") or [])),
        }

    def info(self, session: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            sess = self._view_meta(session)
            live = self._session_by_id(self._current_id)
            base = self._rebase_base(sess)
            start = sess.get("start")
            end = sess.get("end")
            out = {
                "ok": True,
                "enabled": bool(self.enabled),
                "session": sess.get("id") if sess else None,
                "uid": str(sess.get("uid") or sess.get("id") or "") if sess else None,
                "view": None,   # 兼容字段：会话视图由页面自己维护，服务端不再有全局 view
                "live_session": self._current_id,
                "active": bool(sess.get("active")) if sess else False,
                "saved": bool(sess.get("saved")) if sess else False,
                "clearable": bool(sess.get("clearable")) if sess else False,
                "recovered": bool(sess.get("recovered")) if sess else False,
                "machine": str(sess.get("machine") or "") if sess else "",
                "count": int(sess.get("count") or 0) if sess else 0,
                "start": (float(start) - base) if start is not None else None,
                "end": (float(end) - base) if end is not None else None,
                "t0": base,
                "signals": list(sess.get("signals") or []) if sess else [],
                "blocks": len(sess.get("blocks") or []) if sess else 0,
                "session_bytes": int(sess.get("bytes") or 0) if sess else 0,
                "total_bytes": int(self._total_bytes),
                "limit_bytes": int(self.limit_bytes),
                "block_points": int(self.block_points),
                "keep_sessions": int(self.keep_sessions),
                "created": sess.get("created") if sess else None,
                "error": self.error,
                "dropped": int(self._dropped),
                "sessions": len(self._sessions),
                "live_count": int(live.get("count") or 0) if live else 0,
            }
            return out

    def sessions(self) -> Dict[str, Any]:
        """历史会话列表（新的在前）：uid + 当时机型 + 固定信号列 + 配置快照。"""
        with self._lock:
            items = [self._session_summary(s) for s in self._sessions.values()]
            items.sort(key=lambda x: float(x.get("created") or 0), reverse=True)
            return {
                "ok": True, "enabled": bool(self.enabled),
                "view": None,   # 兼容字段：会话视图由页面自己维护，服务端不再有全局 view
                "live": self._current_id,
                "latest": self._newest_session_id(),
                "sessions": items,
                "total_bytes": int(self._total_bytes),
                "limit_bytes": int(self.limit_bytes),
                "keep_sessions": int(self.keep_sessions),
                "error": self.error,
            }

    def open_session(self, session: Optional[str]) -> Dict[str, Any]:
        """只读地“打开”某个历史会话：返回它的元数据 + 当时配置快照。

        不改任何全局状态——回看哪个会话由页面自己记住，并用 ``session=uid`` 显式
        读取 overview/window。这样多页面/多设备同时开着也不会互相把对方踢回实时。
        """
        sid = str(session or "")
        with self._lock:
            if not sid:
                return dict(self.info(), ok=True)
            sess = self._session_by_id(sid) or next(
                (x for x in self._sessions.values()
                 if str(x.get("uid") or "") == sid), None)
            if sess is None:
                return {"ok": False, "error": "未知会话: %s" % sid}
            out = dict(self.info(sess["id"]))
            out["ok"] = True
            out["session"] = sess.get("id")
            out["uid"] = str(sess.get("uid") or sess.get("id") or "")
            out["config"] = sess.get("config") or {}
            return out

    def save_session(self, session: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            sess = self._view_meta(session)
            if not sess:
                return {"ok": False, "error": "没有可保存的缓存会话"}
            sess["saved"] = True
            sess["saved_at"] = time.time()
            sess["clearable"] = False
            self._write_meta_locked(sess)
            out = dict(self.info())
            out["ok"] = True
            self.logger("缓存会话已固定: %s" % sess.get("id"))
            return out

    def overview(self, max_points: int = 2000,
                 session: Optional[str] = None) -> Dict[str, Any]:
        # 让刚采到的尾巴也能出现在当前会话 overview 里（最多等 1 s）
        if not session:
            self.flush(timeout=1.0)
        try:
            max_points = max(1, min(20000, int(max_points)))
        except (TypeError, ValueError):
            max_points = 2000
        with self._lock:
            sess = self._view_meta(session)
            if not sess or not sess.get("blocks"):
                out = self.info()
                out.update({"ok": True, "empty": True, "max_points": max_points,
                            "buckets": []})
                return out
            blocks = list(sess.get("blocks") or [])
            base = self._rebase_base(sess)
            n = len(blocks)
            buckets_n = min(max_points, n)
            buckets: List[Dict[str, Any]] = []
            for i in range(buckets_n):
                lo = i * n // buckets_n
                hi = (i + 1) * n // buckets_n
                part = blocks[lo:hi]
                if not part:
                    continue
                ch = len(sess.get("signals") or [])
                mins = [None] * ch
                maxs = [None] * ch
                count = 0
                for b in part:
                    count += int(b.get("count") or 0)
                    for j in range(min(ch, len(b.get("mins") or []))):
                        v = b["mins"][j]
                        if v is not None and (mins[j] is None or v < mins[j]):
                            mins[j] = v
                    for j in range(min(ch, len(b.get("maxs") or []))):
                        v = b["maxs"][j]
                        if v is not None and (maxs[j] is None or v > maxs[j]):
                            maxs[j] = v
                buckets.append({
                    "start": part[0]["start"] - base, "end": part[-1]["end"] - base,
                    "count": count, "min": mins, "max": maxs,
                })
            return {
                "ok": True, "empty": False,
                "session": sess.get("id"),
                "uid": str(sess.get("uid") or sess.get("id") or ""),
                "machine": str(sess.get("machine") or ""),
                "active": bool(sess.get("active")),
                "saved": bool(sess.get("saved")),
                "recovered": bool(sess.get("recovered")),
                "start": (float(sess["start"]) - base) if sess.get("start") is not None else None,
                "end": (float(sess["end"]) - base) if sess.get("end") is not None else None,
                "t0": base,
                "count": int(sess.get("count") or 0),
                "signals": list(sess.get("signals") or []),
                "blocks": n, "max_points": max_points,
                "session_bytes": int(sess.get("bytes") or 0),
                "total_bytes": int(self._total_bytes),
                "limit_bytes": int(self.limit_bytes),
                "buckets": buckets,
                "error": self.error,
            }

    def window(self, start: Optional[float] = None, end: Optional[float] = None,
               max_points: int = 20000,
               session: Optional[str] = None) -> Dict[str, Any]:
        try:
            max_points = max(1, min(60000, int(max_points)))
        except (TypeError, ValueError):
            max_points = 20000
        with self._lock:
            sess = self._view_meta(session)
            if not sess or not sess.get("blocks"):
                return {"ok": True, "enabled": self.enabled, "empty": True,
                        "session": None, "signals": [], "samples": [],
                        "start": None, "end": None, "count": 0,
                        "returned": 0, "decimated": False}
            base = self._rebase_base(sess)
            # 入参是 rebase 之后的时间轴，要补 base 换回块里的原始时间；
            # 缺省值直接取会话元数据（本来就是原始时间），不能再加一次
            # —— 否则恢复的会话默认窗口整体偏移一个 t0，取不到任何点。
            try:
                start = (float(start) + base) if start is not None \
                    else float(sess.get("start") or 0)
                end = (float(end) + base) if end is not None \
                    else float(sess.get("end") or 0)
            except (TypeError, ValueError):
                start = float(sess.get("start") or 0)
                end = float(sess.get("end") or 0)
            if end < start:
                start, end = end, start
            samples: List[List[Any]] = []
            for block in sess.get("blocks") or []:
                if float(block.get("end") or 0) < start:
                    continue
                if float(block.get("start") or 0) > end:
                    break
                path = os.path.join(sess["dir"], str(block.get("file") or ""))
                try:
                    rows = read_block(path)
                except Exception as exc:
                    self.error = "读块失败 %s: %s" % (block.get("file"), exc)
                    continue
                for k, row in enumerate(rows):
                    if k % 5000 == 4999:
                        time.sleep(0)   # 长循环让出 GIL，别饿住采样线程
                    if start <= row[0] <= end:
                        samples.append([row[0] - base, row[1]])
            total = len(samples)
            decimated = False
            stride = 1
            if total > max_points:
                stride = max(1, (total + max_points - 1) // max_points)
                last_sample = samples[-1]
                samples = samples[::stride]
                if samples and samples[-1] is not last_sample and samples[-1][0] != last_sample[0]:
                    samples.append(last_sample)
                decimated = True
            sig_meta = sess.get("signals") or []
            float_flags = [bool(s.get("float")) for s in sig_meta]
            if any(float_flags):
                for row in samples:
                    vals = row[1]
                    for i, flag in enumerate(float_flags):
                        if not flag or i >= len(vals):
                            continue
                        try:
                            fv = struct.unpack("<f", struct.pack("<i", int(vals[i])))[0]
                        except Exception:
                            fv = float("nan")
                        vals[i] = fv if math.isfinite(fv) else None
            return {
                "ok": True, "enabled": self.enabled, "empty": False,
                "session": sess.get("id"),
                "uid": str(sess.get("uid") or sess.get("id") or ""),
                "machine": str(sess.get("machine") or ""),
                "active": bool(sess.get("active")),
                "saved": bool(sess.get("saved")),
                "recovered": bool(sess.get("recovered")),
                "signals": list(sess.get("signals") or []),
                "t0": base,
                "samples": samples,
                "start": start - base, "end": end - base,
                "count": total, "returned": len(samples),
                "decimated": decimated, "stride": stride,
                "session_bytes": int(sess.get("bytes") or 0),
                "total_bytes": int(self._total_bytes),
                "limit_bytes": int(self.limit_bytes),
                "config": sess.get("config") or {},
                "error": self.error,
            }

    def save_current(self) -> Dict[str, Any]:
        return self.save_session(None)
