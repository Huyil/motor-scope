"""SampleStore：每设备一条 SampleBlock 流 + 环形缓冲 + 游标.

P3 把“采样”和“消费”解耦：

* 设备 reader 只负责 :meth:`SampleStore.append`，永远不被消费者拖慢；
* 显示 / 录制 / 派生各自持有 :class:`Cursor`，按自己的节奏读；
* 慢消费者落后到环形缓冲之外时显式 ``overrun``，不静默补点。

本模块是纯内存实现：不依赖 scope_server、不碰硬件、不做 IO。
"""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

__all__ = ["SampleBlock", "SampleStore", "Cursor"]


def _as_list(value: Any, name: str) -> List[Any]:
    """把 list/tuple/None 归一成 list；其他类型直接报错，避免静默丢数据."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    raise TypeError("SampleBlock.%s 必须是 list，收到 %s"
                    % (name, type(value).__name__))


@dataclass
class SampleBlock:
    """一台设备一次读取的批量值；``values`` 与 ``signals`` 一一对应.

    ``values`` 是原始字（raw），解码/标定在读取时做；``seq`` 在设备内单调递增。
    """

    device: str
    seq: int
    t0_ms: float
    dt_us: int
    signals: List[str] = field(default_factory=list)
    values: List[List[int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.device = str(self.device or "")
        self.seq = int(self.seq)
        self.t0_ms = float(self.t0_ms)
        self.dt_us = int(self.dt_us)
        self.signals = [str(s) for s in _as_list(self.signals, "signals")]
        self.values = [
            [int(v) for v in _as_list(row, "values")]
            for row in _as_list(self.values, "values")
        ]
        if len(self.values) != len(self.signals):
            raise ValueError(
                "SampleBlock values 行数 %d 与 signals 数 %d 不一致"
                % (len(self.values), len(self.signals)))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "device": self.device,
            "seq": int(self.seq),
            "t0_ms": float(self.t0_ms),
            "dt_us": int(self.dt_us),
            "signals": list(self.signals),
            "values": [list(row) for row in self.values],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SampleBlock":
        data = dict(data) if isinstance(data, dict) else {}
        return cls(
            device=str(data.get("device") or ""),
            seq=int(data.get("seq") or 0),
            t0_ms=float(data.get("t0_ms") or 0.0),
            dt_us=int(data.get("dt_us") or 0),
            signals=_as_list(data.get("signals"), "signals"),
            values=_as_list(data.get("values"), "values"),
        )


class SampleStore:
    """每设备一个环形缓冲；append 只追加，读走 read_since / Cursor.

    线程安全：所有公开方法都在同一把 ``RLock`` 下操作。``append`` 只追加，
    不会因为消费者慢而阻塞或丢块；只有环形缓冲满时才会淘汰最老块。
    """

    def __init__(self, ring_size: int = 4096) -> None:
        size = int(ring_size)
        if size < 1:
            raise ValueError("ring_size 必须 >= 1")
        self.ring_size = size
        self._lock = threading.RLock()
        self._rings: Dict[str, Deque[SampleBlock]] = {}
        self._latest: Dict[str, int] = {}
        self._counts: Dict[str, int] = {}
        self._overruns: Dict[str, int] = {}

    # ------------------------------------------------------------------ 写

    def append(self, block: SampleBlock) -> None:
        """追加一块；同一设备 seq 必须严格递增（从 1 开始，允许跳号）."""
        if isinstance(block, dict):
            block = SampleBlock.from_dict(block)
        if not isinstance(block, SampleBlock):
            raise TypeError("append 需要 SampleBlock，收到 %s"
                            % type(block).__name__)
        device = block.device
        if not device:
            raise ValueError("SampleBlock.device 不能为空")
        if block.seq < 1:
            raise ValueError("seq 必须从 1 开始（收到 %d）" % block.seq)
        with self._lock:
            last = self._latest.get(device)
            if last is not None and block.seq <= last:
                raise ValueError(
                    "设备 %s 的 seq 必须严格递增：已有 %d，收到 %d"
                    % (device, last, block.seq))
            ring = self._rings.get(device)
            if ring is None:
                ring = deque(maxlen=self.ring_size)
                self._rings[device] = ring
            ring.append(block)
            self._latest[device] = block.seq
            self._counts[device] = self._counts.get(device, 0) + 1

    # ------------------------------------------------------------------ 读

    def latest(self, device: str) -> Optional[SampleBlock]:
        """该设备最新一块；没有数据返回 None."""
        with self._lock:
            ring = self._rings.get(str(device or ""))
            return ring[-1] if ring else None

    def latest_seq(self, device: str) -> int:
        """该设备最新 seq；没有数据返回 0（seq 从 1 开始）."""
        with self._lock:
            return int(self._latest.get(str(device or ""), 0))

    def read_since(self, device: str, seq: int,
                   limit: int = 1000) -> Tuple[List[SampleBlock], bool]:
        """返回 ``seq > 参数`` 的块，最多 ``limit`` 块.

        overrun 判定：请求位置之后的第一块（``seq + 1``）已经被环形淘汰，
        即 ``seq < oldest_seq - 1``。``seq == oldest_seq - 1`` 时下一块正好是
        最老块，没有丢块，不算 overrun。

        返回的块对象由 store 持有，调用方只读，不要原地修改。
        """
        name = str(device or "")
        try:
            after = int(seq)
        except (TypeError, ValueError):
            after = 0
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = 1000
        with self._lock:
            ring = self._rings.get(name)
            if not ring:
                return [], False
            oldest = ring[0].seq
            overrun = after < oldest - 1
            if overrun:
                self._overruns[name] = self._overruns.get(name, 0) + 1
            if cap <= 0:
                return [], overrun
            blocks: List[SampleBlock] = []
            for block in ring:
                if block.seq > after:
                    blocks.append(block)
                    if len(blocks) >= cap:
                        break
            return blocks, overrun

    def cursor(self, consumer: str, device: str,
               start_seq: int = 0) -> "Cursor":
        """新建一个消费者游标.

        默认 ``start_seq=0``：从环形最老块开始读（回放/预热）。
        只想读“从现在开始”的新块时传 ``start_seq=store.latest_seq(device)``。
        """
        return Cursor(consumer=str(consumer or ""), device=str(device or ""),
                      next_seq=int(start_seq or 0))

    # ------------------------------------------------------------------ 维护

    def stats(self) -> Dict[str, Dict[str, Any]]:
        """每设备统计.

        * ``count``：累计 append 块数（含已被环形淘汰的）；
        * ``oldest_seq`` / ``latest_seq``：当前环形缓冲的边界，空为 0；
        * ``overrun``：累计检测到的丢块次数（int，0 表示从未丢块）。
        """
        with self._lock:
            out: Dict[str, Dict[str, Any]] = {}
            for device, ring in self._rings.items():
                out[device] = {
                    "count": int(self._counts.get(device, 0)),
                    "oldest_seq": int(ring[0].seq) if ring else 0,
                    "latest_seq": int(ring[-1].seq) if ring else 0,
                    "overrun": int(self._overruns.get(device, 0)),
                }
            return out

    def clear(self, device: Optional[str] = None) -> None:
        """清空一台设备（``device=None`` 清空全部）；seq 计数与 overrun 一并重置."""
        with self._lock:
            if device is None:
                self._rings.clear()
                self._latest.clear()
                self._counts.clear()
                self._overruns.clear()
                return
            name = str(device or "")
            self._rings.pop(name, None)
            self._latest.pop(name, None)
            self._counts.pop(name, None)
            self._overruns.pop(name, None)


@dataclass
class Cursor:
    """一个消费者的读位置；``next_seq`` 是“已经读到的最后一块”的 seq.

    ``overrun`` 是粘滞状态：一旦发生丢块就保持 True，直到 :meth:`reset`。
    :meth:`read` 返回的 bool 是“本次读是否发生丢块”，与粘滞状态分开。
    """

    consumer: str
    device: str
    next_seq: int = 0
    overrun: bool = False

    def read(self, store: SampleStore,
             limit: int = 1000) -> Tuple[List[SampleBlock], bool]:
        blocks, overrun = store.read_since(self.device, self.next_seq, limit)
        if overrun:
            self.overrun = True
        if blocks:
            self.next_seq = int(blocks[-1].seq)
        return blocks, overrun

    def reset(self, seq: int = 0) -> None:
        self.next_seq = int(seq or 0)
        self.overrun = False
