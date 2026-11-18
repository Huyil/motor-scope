"""Pipeline v5 配置事件历史.

职责：

* 唯一写入口 :meth:`PipelineHistory.append`：分配 ``seq`` / ``ts`` / ``actor``，
  先在状态副本上 fold 校验，通过后才落日志、再提交内存状态；
* 冲突检测：当客户端 ``base_seq`` 落后时，重放 ``(base_seq, seq]`` 的已保存事件，
  收集同一节点（或 settings）上被改过的顶层字段，与新事件字段求交集；
* 撤销：不删除历史，而是追加反向事件；反向事件同样走 ``append`` 的冲突检测；
* 持久化：``pipeline.log.jsonl`` 追加日志 + ``pipeline.snapshot.json`` 周期快照。
  加载时先读快照，再只回放 ``seq > snapshot.seq`` 的日志行；坏行跳过并记录。

本模块不依赖 ``pipeline.compile`` / ``scope_server``，可以单独测试。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
from collections import deque
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional, Tuple

from .model import PipelineState, fold_event, fold_events

logger = logging.getLogger(__name__)

SNAPSHOT_NAME = "pipeline.snapshot.json"
LOG_NAME = "pipeline.log.jsonl"

# settings 没有节点 id，内部用一个不会与真实 id 冲突的键归并；
# 对外 conflict 里的 id 仍用空串表示“不是节点字段”。
_SETTINGS_KEY = "$settings"
_SETTINGS_ID = ""

_NODE_KINDS = ("device", "signal", "filter", "wave", "write")


class PipelineError(RuntimeError):
    """Pipeline 配置层异常基类."""


class ConflictError(PipelineError):
    """并发修改冲突（对应 HTTP 409）.

    ``conflict`` 至少包含 ``id`` / ``path`` / ``server`` / ``client`` / ``event_seq``：

    * ``id``：发生冲突的节点 id；``setting.update`` 冲突时为空串；
    * ``path``：冲突的顶层字段名；
    * ``server``：服务端当前值；
    * ``client``：本次提交想写入的值；
    * ``event_seq``：服务端最后一次修改该字段的事件 seq。
    """

    def __init__(self, message: str, conflict: Optional[Dict[str, Any]] = None,
                 code: str = "conflict") -> None:
        super().__init__(message)
        self.conflict: Dict[str, Any] = dict(conflict or {})
        self.code = code


def _now() -> str:
    """统一事件时间戳格式（本地时区、毫秒）."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _error_text(exc: BaseException) -> str:
    """KeyError 的 str() 带引号，转成人类可读的一行."""
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    return str(exc) or exc.__class__.__name__


def _body(event: Dict[str, Any]) -> Dict[str, Any]:
    body = event.get("body")
    return body if isinstance(body, dict) else {}


def _event_id(event: Dict[str, Any]) -> str:
    """与 fold_event 完全一致的 id 取法（事件顶层优先，其次 body.id）."""
    return str(event.get("id") or _body(event).get("id") or "").strip()


def _is_setting(event: Dict[str, Any]) -> bool:
    return str(event.get("op") or "").strip() == "setting.update"


def _subject(event: Dict[str, Any]) -> str:
    """冲突检测用的归并键：节点 id，或 settings 的内部键."""
    return _SETTINGS_KEY if _is_setting(event) else _event_id(event)


def _field_paths(event: Dict[str, Any]) -> List[str]:
    """事件触及的顶层字段路径.

    常规事件取 ``body`` 的顶层键（``id`` 是身份而不是字段，忽略）。
    ``remove`` 语义上删除整个节点，因此它触及该节点删除前的全部字段：
    事件在 append 校验阶段会带 ``prev``，用 prev 的键；旧日志没有 prev 时退回 body。
    这样“删掉节点”与“并发改节点字段”仍然会判定为冲突，不会静默覆盖。
    """
    op = str(event.get("op") or "").strip()
    _, _, action = op.partition(".")
    if action == "remove":
        prev = event.get("prev")
        if isinstance(prev, dict):
            paths = [str(key) for key in prev if str(key) != "id"]
            if paths:
                return paths
    body = _body(event)
    return [str(key) for key in body if str(key) != "id"]


class PipelineHistory:
    """append-only 的 Pipeline 配置历史 + 内存状态.

    同一个实例内的读写由 ``threading.RLock`` 保护。快照/日志路径固定为
    ``root/pipeline.snapshot.json`` 与 ``root/pipeline.log.jsonl``。
    """

    def __init__(self, root: str, snapshot_every: int = 200,
                 keep_events: int = 1000) -> None:
        self.root = os.path.abspath(os.fspath(root))
        self.snapshot_every = int(snapshot_every)
        self.keep_events = max(1, int(keep_events))
        self.snapshot_path = os.path.join(self.root, SNAPSHOT_NAME)
        self.log_path = os.path.join(self.root, LOG_NAME)
        self._lock = threading.RLock()
        self._state = PipelineState()
        self._events: Deque[Dict[str, Any]] = deque(maxlen=self.keep_events)
        self._since_snapshot = 0
        self._snapshot_error: Optional[BaseException] = None
        # 载入时跳过的坏行/坏快照，结构：{"source", "line", "error"}
        self.load_errors: List[Dict[str, Any]] = []
        os.makedirs(self.root, exist_ok=True)
        self._load()

    # ------------------------------------------------------------------ 只读

    @property
    def state(self) -> PipelineState:
        """当前状态。调用方只读；不要跨 append 缓存这个对象."""
        with self._lock:
            return self._state

    @property
    def seq(self) -> int:
        with self._lock:
            return int(self._state.seq)

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)

    # ------------------------------------------------------------------ 写入

    def append(self, events: Any, base_seq: Optional[int] = None,
               actor: str = "api") -> Dict[str, Any]:
        """校验并追加一批事件，返回 ``{"ok", "seq", "events"}``.

        * 任何校验错误 -> ``ValueError``，状态/seq/日志都不变；
        * ``base_seq`` 落后且与新事件字段冲突 -> ``ConflictError``，状态不变。
        """
        if events is None or isinstance(events, (str, bytes, dict)):
            raise ValueError("events 必须是事件列表")
        try:
            raw_events = list(events)
        except TypeError as exc:
            raise ValueError("events 必须是事件列表") from exc

        with self._lock:
            if not raw_events:
                return {"ok": True, "seq": int(self._state.seq), "events": []}
            if base_seq is not None:
                try:
                    base_seq = int(base_seq)
                except (TypeError, ValueError) as exc:
                    raise ValueError("base_seq 必须是整数") from exc

            allocated = self._allocate(raw_events, actor)
            # 在副本上 fold：失败绝不会污染当前状态/seq/日志。
            trial = self._validate(allocated)

            if base_seq is not None and base_seq != int(self._state.seq):
                self._reject_conflict(base_seq, allocated)

            # 先落盘，再提交内存；落盘失败时内存保持原状。
            self._append_log(allocated)
            self._state = trial
            self._events.extend(allocated)
            self._since_snapshot += len(allocated)
            self._maybe_snapshot()
            return {
                "ok": True,
                "seq": int(self._state.seq),
                "events": copy.deepcopy(allocated),
            }

    def undo(self, seq: int, actor: str = "api") -> Dict[str, Any]:
        """追加 seq 对应事件的反向事件，返回与 :meth:`append` 相同."""
        with self._lock:
            try:
                target_seq = int(seq)
            except (TypeError, ValueError) as exc:
                raise KeyError(seq) from exc
            target = self._find_event(target_seq)
            if target is None:
                raise KeyError(seq)
            inverse = self._inverse_event(target)
            # base_seq 用目标事件自身的 seq：之后若有同字段修改，append 的
            # 冲突检测会返回 ConflictError，而不是静默覆盖。
            return self.append([inverse], base_seq=target_seq, actor=actor)

    # ------------------------------------------------------------------ 查询

    def history(self, since: int = 0, limit: Optional[int] = 200) -> List[Dict[str, Any]]:
        """按 seq 升序返回 ``seq > since`` 的事件（副本，含 prev）."""
        with self._lock:
            try:
                since_seq = int(since or 0)
            except (TypeError, ValueError):
                since_seq = 0
            items = [
                copy.deepcopy(event) for event in self._events
                if int(event.get("seq") or 0) > since_seq
            ]
            items.sort(key=lambda event: int(event.get("seq") or 0))
            if limit is not None:
                try:
                    max_items = max(0, int(limit))
                except (TypeError, ValueError):
                    max_items = 200
                items = items[:max_items]
            return items

    # ------------------------------------------------------------------ 持久化

    def snapshot(self) -> None:
        """写快照并把日志重写为内存中保留的事件（有界）."""
        with self._lock:
            self._write_snapshot()
            self._rewrite_log()
            self._since_snapshot = 0
            self._snapshot_error = None

    def reload(self) -> None:
        """丢弃内存状态，从快照 + 日志重新加载."""
        with self._lock:
            self._load()

    # ------------------------------------------------------------------ 内部：事件分配/校验

    def _allocate(self, raw_events: List[Any], actor: str) -> List[Dict[str, Any]]:
        base = int(self._state.seq)
        actor_text = str(actor)
        allocated: List[Dict[str, Any]] = []
        for offset, raw in enumerate(raw_events):
            if not isinstance(raw, dict):
                raise ValueError("事件必须是对象: %r" % (raw,))
            event = copy.deepcopy(raw)
            event.pop("prev", None)          # 由本模块按服务端状态生成
            event["seq"] = base + offset + 1
            event["ts"] = _now()
            event["actor"] = actor_text
            event["op"] = str(event.get("op") or "").strip()
            allocated.append(event)
        return allocated

    def _validate(self, events: List[Dict[str, Any]]) -> PipelineState:
        """在 deepcopy 上逐条 fold，同时写入每条事件的 prev."""
        trial = copy.deepcopy(self._state)
        for event in events:
            try:
                event["prev"] = self._prev_snapshot(trial, event)
                fold_event(trial, event)
                trial.seq = int(event["seq"])
            except Exception as exc:
                raise ValueError(_error_text(exc)) from exc
        return trial

    @staticmethod
    def _prev_snapshot(state: PipelineState, event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """事件应用前的旧值；add 没有旧节点，返回 None."""
        op = str(event.get("op") or "").strip()
        if op == "setting.update":
            return copy.deepcopy(state.settings)
        kind, _, action = op.partition(".")
        if action == "add" or kind not in _NODE_KINDS:
            return None
        node = _event_id(event)
        if not node:
            return None
        node_obj = state.table(kind).get(node)
        if node_obj is None:
            return None
        return node_obj.to_dict()

    # ------------------------------------------------------------------ 内部：冲突检测

    def _reject_conflict(self, base_seq: int, events: List[Dict[str, Any]]) -> None:
        """重放 (base_seq, 当前 seq] 并检查同一 id 的字段交集."""
        if self._events:
            oldest = int(self._events[0].get("seq") or 0)
        else:
            oldest = int(self._state.seq) + 1
        if base_seq < oldest - 1:
            # 日志窗口已经盖不住 base_seq，无法保证合并安全：让客户端整份重载。
            conflict = {
                "id": _SETTINGS_ID,
                "path": "",
                "server": int(self._state.seq),
                "client": base_seq,
                "event_seq": oldest,
            }
            raise ConflictError(
                "base_seq=%s 早于日志保留窗口（最老事件 seq=%s），请整份重载"
                % (base_seq, oldest), conflict, code="stale_client")

        # (subject, path) -> 最后一次修改它的事件
        touched: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for event in self._events:
            try:
                seq = int(event.get("seq") or 0)
            except (TypeError, ValueError):
                continue
            if seq <= base_seq:
                continue
            subject = _subject(event)
            for path in _field_paths(event):
                touched[(subject, path)] = event

        for event in events:
            subject = _subject(event)
            body = _body(event)
            for path in _field_paths(event):
                hit = touched.get((subject, path))
                if hit is None:
                    continue
                conflict = {
                    "id": _SETTINGS_ID if subject == _SETTINGS_KEY else subject,
                    "path": path,
                    "server": self._field_value(subject, path),
                    "client": copy.deepcopy(body.get(path)),
                    "event_seq": int(hit.get("seq") or 0),
                }
                raise ConflictError(
                    "字段冲突: %s.%s 已被 seq=%s 修改"
                    % (conflict["id"] or "settings", path, conflict["event_seq"]),
                    conflict)

    def _field_value(self, subject: str, path: str) -> Any:
        """服务端当前字段值；节点不存在时返回 None."""
        if subject == _SETTINGS_KEY:
            return copy.deepcopy(self._state.settings.get(path))
        node = self._state.node(subject)
        if node is None:
            return None
        try:
            return copy.deepcopy(node.to_dict().get(path))
        except Exception:
            return None

    # ------------------------------------------------------------------ 内部：undo

    def _find_event(self, seq: int) -> Optional[Dict[str, Any]]:
        for event in self._events:
            try:
                if int(event.get("seq") or 0) == seq:
                    return event
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _inverse_event(target: Dict[str, Any]) -> Dict[str, Any]:
        op = str(target.get("op") or "").strip()
        body = _body(target)
        prev = target.get("prev")
        node = _event_id(target)

        if op == "setting.update":
            if not isinstance(prev, dict):
                raise ValueError("事件缺少 prev，无法撤销: seq=%s" % target.get("seq"))
            inverse_body = {
                str(key): copy.deepcopy(prev[key])
                for key in body if str(key) != "id" and key in prev
            }
            return {"op": "setting.update", "body": inverse_body}

        kind, _, action = op.partition(".")
        if kind not in _NODE_KINDS or not node:
            raise ValueError("不支持撤销的事件: %s" % op)

        if action == "add":
            return {"op": kind + ".remove", "id": node, "body": {}}

        if action == "remove":
            if not isinstance(prev, dict):
                raise ValueError("事件缺少 prev，无法撤销: seq=%s" % target.get("seq"))
            inverse_body = {
                str(key): copy.deepcopy(value)
                for key, value in prev.items() if str(key) != "id"
            }
            return {"op": kind + ".add", "id": node, "body": inverse_body}

        if action in ("update", "bind") or op == "device.profile":
            if not isinstance(prev, dict):
                raise ValueError("事件缺少 prev，无法撤销: seq=%s" % target.get("seq"))
            if op == "device.profile":
                return {
                    "op": op, "id": node,
                    "body": {"profile": prev.get("profile", "")},
                }
            inverse_body = {
                str(key): copy.deepcopy(prev[key])
                for key in body if str(key) != "id" and key in prev
            }
            return {"op": op, "id": node, "body": inverse_body}

        raise ValueError("不支持撤销的事件: %s" % op)

    # ------------------------------------------------------------------ 内部：快照/日志

    def _maybe_snapshot(self) -> None:
        every = int(self.snapshot_every)
        if every <= 0 or self._since_snapshot < every:
            return
        try:
            self.snapshot()
        except Exception as exc:  # 事件已经落日志，自动快照失败不应回滚 append
            self._snapshot_error = exc
            logger.warning("pipeline snapshot 失败（日志已保留，稍后重试）: %s", exc)

    def _append_log(self, events: List[Dict[str, Any]]) -> None:
        lines = []
        for event in events:
            try:
                lines.append(json.dumps(event, ensure_ascii=False,
                                        separators=(",", ":")))
            except (TypeError, ValueError) as exc:
                raise ValueError("事件无法序列化: %s" % exc) from exc
        with open(self.log_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()

    def _write_snapshot(self) -> None:
        data = {"seq": int(self._state.seq), "state": self._state.to_dict()}
        tmp_path = self.snapshot_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
            os.replace(tmp_path, self.snapshot_path)
        except Exception:
            self._unlink_quiet(tmp_path)
            raise

    def _rewrite_log(self) -> None:
        """把日志重写为最近保留的事件；快照之后日志仍然有界."""
        tmp_path = self.log_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
                for event in self._events:
                    handle.write(json.dumps(event, ensure_ascii=False,
                                            separators=(",", ":")) + "\n")
                handle.flush()
            os.replace(tmp_path, self.log_path)
        except Exception:
            self._unlink_quiet(tmp_path)
            raise

    @staticmethod
    def _unlink_quiet(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    # ------------------------------------------------------------------ 内部：加载

    def _load(self) -> None:
        with self._lock:
            errors: List[Dict[str, Any]] = []
            state = PipelineState()
            snapshot_seq = 0

            if os.path.exists(self.snapshot_path):
                try:
                    with open(self.snapshot_path, "r", encoding="utf-8") as handle:
                        data = json.load(handle)
                    if not isinstance(data, dict):
                        raise ValueError("快照不是 JSON 对象")
                    raw_state = data.get("state")
                    if not isinstance(raw_state, dict):
                        raw_state = data
                    state = PipelineState.from_dict(raw_state)
                    raw_seq = data.get("seq")
                    if raw_seq is None:
                        raw_seq = state.seq
                    # 外层的 seq 与 state.seq 理论上一致；取较大值，避免任何一方
                    # 偏小时把快照已覆盖的事件再 fold 一次。
                    snapshot_seq = max(0, int(raw_seq), int(state.seq))
                    state.seq = snapshot_seq
                except Exception as exc:
                    errors.append({"source": "snapshot", "line": 0,
                                   "error": _error_text(exc)})
                    state = PipelineState()
                    snapshot_seq = 0

            loaded: List[Dict[str, Any]] = []
            if os.path.exists(self.log_path):
                try:
                    with open(self.log_path, "r", encoding="utf-8",
                              errors="replace") as handle:
                        for line_no, line in enumerate(handle, 1):
                            text = line.strip()
                            if not text:
                                continue
                            try:
                                event = json.loads(text)
                                if not isinstance(event, dict):
                                    raise ValueError("事件不是 JSON 对象")
                                seq = int(event.get("seq"))
                            except Exception as exc:
                                errors.append({"source": "log", "line": line_no,
                                               "error": _error_text(exc)})
                                continue

                            loaded.append(event)
                            # 快照已经覆盖的事件不再 fold，但仍保留在内存窗口里，
                            # 用于最近 keep_events 次修改的冲突检测。
                            if seq <= snapshot_seq:
                                continue
                            try:
                                fold_events(state, [event])
                            except Exception as exc:
                                errors.append({"source": "log", "line": line_no,
                                               "error": "fold: " + _error_text(exc)})
                                continue
                except OSError as exc:
                    errors.append({"source": "log", "line": 0,
                                   "error": _error_text(exc)})

            loaded.sort(key=lambda event: int(event.get("seq") or 0))
            if loaded:
                state.seq = max(int(state.seq),
                                int(loaded[-1].get("seq") or 0))

            self._state = state
            self._events = deque(loaded[-self.keep_events:],
                                 maxlen=self.keep_events)
            self._since_snapshot = 0
            self._snapshot_error = None
            self.load_errors = errors
            for item in errors:
                logger.warning("pipeline history 载入跳过 %s:%s: %s",
                               item["source"], item["line"], item["error"])


__all__ = [
    "ConflictError",
    "LOG_NAME",
    "PipelineError",
    "PipelineHistory",
    "SNAPSHOT_NAME",
]
