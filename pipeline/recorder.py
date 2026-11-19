"""Recorder：把 SampleStore 的块流无损落到 ``.recordings/<id>/``.

目录布局::

    <root>/.recordings/<rec_id>/meta.json
    <root>/.recordings/<rec_id>/<device>.jsonl

约定：

* ``meta.json`` 在 start 时写一次；之后只追加 ``overruns`` / ``stopped_at``，
  已有字段（id / created_at / pipeline_seq / runtime_seq / signals / filters）
  不再改写；
* ``pump()`` 只搬运游标读到的新块，不抽样、不合并、不插值；
* 游标 overrun 时把 ``{device, dropped, at}`` 写进 ``meta["overruns"]``，不静默丢；
* 录制从 start 时刻开始：游标定位到当前 ``latest_seq``，不补录 start 之前的
  环形历史（要回放历史请用 ``SampleStore.read_since`` / ``Cursor.reset(0)``）；
* 不依赖 scope_server、不碰硬件。
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .store import Cursor, SampleBlock, SampleStore

__all__ = ["Recording", "Recorder"]

META_NAME = "meta.json"
PUMP_LIMIT = 1000


def _now() -> str:
    """统一时间戳格式（本地时区、毫秒），与 pipeline.history 一致."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_list(value: Any) -> List[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _device_list(raw: Any) -> List[str]:
    """把 meta["devices"] 归一成去重后的设备 id 列表（容忍 dict / dict 列表）."""
    if isinstance(raw, dict):
        raw = list(raw.keys())
    out: List[str] = []
    for item in _as_list(raw):
        if isinstance(item, dict):
            name = item.get("id") or item.get("device") or ""
        else:
            name = item
        name = str(name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _file_name(device: str) -> str:
    """设备 id -> 安全的 JSONL 文件名（设备 id 一般是 ``dev_*``）."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(device or "")).strip("._")
    return (safe or "device") + ".jsonl"


def _read_meta(path: str) -> Optional[Dict[str, Any]]:
    meta_path = os.path.join(path, META_NAME)
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _recording_from_meta(data: Dict[str, Any], path: str) -> "Recording":
    return Recording(
        id=str(data.get("id") or os.path.basename(path)),
        created_at=str(data.get("created_at") or ""),
        pipeline_seq=_as_int(data.get("pipeline_seq")),
        runtime_seq=_as_int(data.get("runtime_seq")),
        signals=copy.deepcopy(_as_list(data.get("signals"))),
        filters=copy.deepcopy(_as_list(data.get("filters"))),
        path=path,
    )


@dataclass
class Recording:
    """一次录制会话的冻结元数据（不含块本身）."""

    id: str
    created_at: str = ""
    pipeline_seq: int = 0
    runtime_seq: int = 0
    signals: List[Any] = field(default_factory=list)
    filters: List[Any] = field(default_factory=list)
    path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "pipeline_seq": int(self.pipeline_seq),
            "runtime_seq": int(self.runtime_seq),
            "signals": copy.deepcopy(self.signals),
            "filters": copy.deepcopy(self.filters),
            "path": self.path,
        }


class Recorder:
    """一次只录一个 Recording；``pump`` 由外部循环驱动."""

    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(str(root or "."))
        self.base = os.path.join(self.root, ".recordings")
        self._lock = threading.RLock()
        self._recording: Optional[Recording] = None
        self._last: Optional[Recording] = None
        self._store: Optional[SampleStore] = None
        self._cursors: Dict[str, Cursor] = {}
        self._files: Dict[str, Any] = {}
        self._meta: Dict[str, Any] = {}
        self._overruns: List[Dict[str, Any]] = []
        self._blocks_written = 0
        self._device_blocks: Dict[str, int] = {}
        self._pumps = 0

    # ------------------------------------------------------------------ 状态

    @property
    def active(self) -> bool:
        return self._recording is not None

    @property
    def current(self) -> Optional[Recording]:
        return self._recording

    # ------------------------------------------------------------------ 生命周期

    def start(self, store: SampleStore,
              meta: Optional[Dict[str, Any]] = None) -> Recording:
        """开始一次录制：建目录、写冻结 meta、为每台设备建游标."""
        meta = dict(meta or {})
        with self._lock:
            if self._recording is not None:
                raise RuntimeError("已有录制在进行: %s" % self._recording.id)
            os.makedirs(self.base, exist_ok=True)
            rec_id, rec_path = self._claim_dir()
            devices = _device_list(meta.get("devices"))
            rec = Recording(
                id=rec_id,
                created_at=_now(),
                pipeline_seq=_as_int(meta.get("pipeline_seq")),
                runtime_seq=_as_int(meta.get("runtime_seq")),
                signals=copy.deepcopy(_as_list(meta.get("signals"))),
                filters=copy.deepcopy(_as_list(meta.get("filters"))),
                path=rec_path,
            )
            self._recording = rec
            self._store = store
            # 从“现在”开始录：游标定位到当前最新块，不补录 start 之前的历史。
            self._cursors = {
                device: store.cursor("rec:" + rec_id, device,
                                     start_seq=store.latest_seq(device))
                for device in devices
            }
            self._files = {}
            self._overruns = []
            self._blocks_written = 0
            self._device_blocks = {device: 0 for device in devices}
            self._pumps = 0
            self._meta = rec.to_dict()
            self._meta["devices"] = list(devices)
            self._meta["overruns"] = []
            self._write_meta()
            return rec

    def pump(self) -> int:
        """把每个游标读到的新块追加到对应 JSONL，返回本次写入块数."""
        with self._lock:
            if self._recording is None:
                raise RuntimeError("没有进行中的录制")
            store = self._store
            if store is None:
                raise RuntimeError("录制缺少 SampleStore")
            total = 0
            for device, cursor in self._cursors.items():
                while True:
                    before = cursor.next_seq
                    blocks, overrun = cursor.read(store, limit=PUMP_LIMIT)
                    if overrun:
                        dropped = 0
                        if blocks:
                            dropped = max(0, int(blocks[0].seq) - int(before) - 1)
                        self._note_overrun(device, dropped)
                    for block in blocks:
                        self._write_block(device, block)
                        total += 1
                    if len(blocks) < PUMP_LIMIT:
                        break
            self._blocks_written += total
            self._pumps += 1
            self._flush()
            return total

    def stop(self) -> Optional[Recording]:
        """收尾：先 drain 一次剩余块，再写 ``stopped_at`` 并关闭文件.

        重复调用是幂等的（没有进行中的录制时返回 None）。
        """
        with self._lock:
            rec = self._recording
            if rec is None:
                return None
            try:
                self.pump()
            finally:
                self._close_files()
                self._meta["stopped_at"] = _now()
                try:
                    self._write_meta()
                finally:
                    self._recording = None
                    self._last = rec
                    self._store = None
            return rec

    # ------------------------------------------------------------------ 查询

    def list(self) -> List[Recording]:
        """扫描 ``.recordings/`` 下的 meta，按 id（即时间）升序返回."""
        out: List[Recording] = []
        if not os.path.isdir(self.base):
            return out
        for name in sorted(os.listdir(self.base)):
            path = os.path.join(self.base, name)
            if not os.path.isdir(path):
                continue
            meta = _read_meta(path)
            if meta is None:
                continue
            out.append(_recording_from_meta(meta, path))
        return out

    def load(self, recording_id: str) -> Tuple[Recording, Dict[str, List[SampleBlock]]]:
        """读回一次录制：``(Recording, {device: [SampleBlock, ...]})``.

        meta 里列出的设备即使没有块也会以空列表出现；坏行直接报错，不静默跳过。
        """
        rid = str(recording_id or "").strip()
        if not rid or os.path.basename(rid) != rid or rid in (".", ".."):
            raise ValueError("非法录制 id: %r" % (recording_id,))
        path = os.path.join(self.base, rid)
        meta_path = os.path.join(path, META_NAME)
        if not os.path.isfile(meta_path):
            raise FileNotFoundError("录制不存在: %s" % rid)
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                meta = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ValueError("录制 %s 的 meta.json 损坏: %s" % (rid, exc)) from exc
        if not isinstance(meta, dict):
            raise ValueError("录制 %s 的 meta.json 不是对象" % rid)
        rec = _recording_from_meta(meta, path)
        blocks: Dict[str, List[SampleBlock]] = {
            device: [] for device in _device_list(meta.get("devices"))}
        for name in sorted(os.listdir(path)):
            if not name.endswith(".jsonl"):
                continue
            file_path = os.path.join(path, name)
            with open(file_path, "r", encoding="utf-8") as handle:
                for lineno, line in enumerate(handle, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        block = SampleBlock.from_dict(json.loads(line))
                    except (TypeError, ValueError) as exc:
                        raise ValueError("%s:%d 块损坏: %s"
                                         % (name, lineno, exc)) from exc
                    if not block.device:
                        raise ValueError("%s:%d 块缺少 device" % (name, lineno))
                    blocks.setdefault(block.device, []).append(block)
        return rec, blocks

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            rec = self._recording or self._last
            return {
                "active": self._recording is not None,
                "id": rec.id if rec else "",
                "path": rec.path if rec else "",
                "blocks": int(self._blocks_written),
                "pumps": int(self._pumps),
                "overruns": len(self._overruns),
                "devices": {
                    device: {
                        "blocks": int(self._device_blocks.get(device, 0)),
                        "next_seq": int(cursor.next_seq),
                        "overrun": bool(cursor.overrun),
                    }
                    for device, cursor in self._cursors.items()
                },
            }

    # ------------------------------------------------------------------ 内部

    def _claim_dir(self) -> Tuple[str, str]:
        """原子地占一个 ``rec_YYYYmmdd_HHMMSS`` 目录；同秒冲突加 ``_2`` / ``_3``."""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = "rec_" + stamp
        suffix = 1
        while True:
            rec_id = base if suffix == 1 else "%s_%d" % (base, suffix)
            path = os.path.join(self.base, rec_id)
            try:
                os.makedirs(path, exist_ok=False)
                return rec_id, path
            except FileExistsError:
                suffix += 1

    def _write_meta(self) -> None:
        rec = self._recording
        if rec is None:
            return
        path = os.path.join(rec.path, META_NAME)
        tmp_path = path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(self._meta, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _note_overrun(self, device: str, dropped: int) -> None:
        entry = {"device": device, "dropped": int(dropped), "at": _now()}
        self._overruns.append(entry)
        self._meta["overruns"] = list(self._overruns)
        self._write_meta()

    def _write_block(self, device: str, block: SampleBlock) -> None:
        handle = self._files.get(device)
        if handle is None:
            path = os.path.join(self._recording.path, _file_name(device))
            handle = open(path, "a", encoding="utf-8", newline="\n")
            self._files[device] = handle
        handle.write(json.dumps(block.to_dict(), ensure_ascii=False,
                                separators=(",", ":")) + "\n")
        self._device_blocks[device] = self._device_blocks.get(device, 0) + 1

    def _flush(self) -> None:
        for handle in self._files.values():
            try:
                handle.flush()
            except (OSError, ValueError):
                pass

    def _close_files(self) -> None:
        for handle in self._files.values():
            try:
                handle.flush()
                handle.close()
            except (OSError, ValueError):
                pass
        self._files = {}
