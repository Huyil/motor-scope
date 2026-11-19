"""把只读推导出的 :class:`PipelineState` 变成第一批事件（一次性迁移）.

设计边界：

* 纯逻辑：不 import ``scope_server``，不做文件 IO（落盘由 ``PipelineHistory`` 负责）；
* 事件顺序固定为 ``devices -> signals -> filters -> waves -> writes -> settings``，
  被引用方先出现，fold 时不会因为引用未定义而失败；
* 不生成 profile 事件：``ProfileRef`` 只是引用，device body 里已经带 profile id；
* 坏节点（不是 dataclass、``to_dict`` 抛异常、状态表不是 dict）只退化成空 body，
  不阻断整批迁移——迁移宁可少字段，也不要半途崩掉。
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any, Dict, Iterable, List

from .model import NODE_KINDS, PipelineState, fold_events

# 迁移顺序：与 model.NODE_KINDS 一致；settings 没有节点，单独追加在最后。
_KIND_ORDER = tuple(NODE_KINDS)


def _mapping(value: Any) -> Dict[str, Any]:
    """任意值 -> 可安全修改的 dict 副本；不是 mapping 时返回空 dict."""
    if not isinstance(value, Mapping):
        return {}
    try:
        return copy.deepcopy(dict(value))
    except Exception:
        return dict(value)


def _node_payload(node: Any) -> Dict[str, Any]:
    """节点 -> ``to_dict()`` 的副本；坏节点返回空 dict，绝不抛异常."""
    raw: Any = None
    to_dict = getattr(node, "to_dict", None)
    if callable(to_dict):
        try:
            raw = to_dict()
        except Exception:
            raw = None
    if not isinstance(raw, Mapping) and isinstance(node, Mapping):
        raw = node
    return _mapping(raw)


def _node_event(kind: str, key: Any, node: Any) -> Dict[str, Any]:
    """一个节点 -> 一条 ``<kind>.add``；id 以状态表里的键为准."""
    payload = _node_payload(node)
    node_id = str(key or payload.get("id") or "").strip()
    body = dict(payload)
    body.pop("id", None)
    return {"op": kind + ".add", "id": node_id, "body": body}


def _table(state: PipelineState, kind: str) -> Dict[str, Any]:
    table = state.table(kind)
    return table if isinstance(table, Mapping) else {}


def _settings(state: PipelineState) -> Dict[str, Any]:
    return _mapping(getattr(state, "settings", None))


def _has_settings(state: PipelineState) -> bool:
    settings = getattr(state, "settings", None)
    return bool(settings) if isinstance(settings, Mapping) else False


def _has_nodes(state: PipelineState) -> bool:
    return any(_table(state, kind) for kind in _KIND_ORDER)


def state_to_events(state: PipelineState) -> List[Dict[str, Any]]:
    """把状态展开成第一批事件（可直接交给 ``PipelineHistory.append``）.

    同一 kind 内按状态表顺序（dict 插入顺序）输出；settings 非空时最后追加
    一条 ``setting.update``。返回的事件只有 ``op`` / ``id`` / ``body``，
    ``seq`` / ``ts`` / ``actor`` 由 ``append`` 分配。
    """
    events: List[Dict[str, Any]] = []
    for kind in _KIND_ORDER:
        for key, node in _table(state, kind).items():
            events.append(_node_event(kind, key, node))
    settings = _settings(state)
    if settings:
        events.append({"op": "setting.update", "body": settings})
    return events


def seed_history(history: Any, state: PipelineState,
                 actor: str = "migrate") -> Dict[str, Any]:
    """把状态灌进空历史；非空历史/空状态直接跳过（幂等）.

    * ``history.seq != 0`` -> ``history_not_empty``，不重复写；
    * 没有任何节点且 settings 为空 -> ``empty_state``；
    * 否则 ``append(events, base_seq=0)``，返回值追加 ``seeded`` 事件数。
    """
    seq = int(getattr(history, "seq", 0) or 0)
    if seq != 0:
        return {"ok": True, "skipped": True,
                "reason": "history_not_empty", "seq": seq}
    if not _has_nodes(state) and not _has_settings(state):
        return {"ok": True, "skipped": True, "reason": "empty_state", "seq": seq}
    events = state_to_events(state)
    result = dict(history.append(events, base_seq=0, actor=actor))
    result["seeded"] = len(events)
    return result


def _changed_fields(old: Any, new: Any) -> Dict[str, Any]:
    """节点 -> 顶层字段 patch（只包含变化项，忽略 id）."""
    old_dict = _node_payload(old)
    new_dict = _node_payload(new)
    patch: Dict[str, Any] = {}
    for key, value in new_dict.items():
        if key == "id":
            continue
        if old_dict.get(key) != value:
            patch[key] = copy.deepcopy(value)
    return patch


def diff_events(old_state: PipelineState, new_state: PipelineState) -> List[Dict[str, Any]]:
    """把 ``old_state -> new_state`` 的差异变成事件（旧 UI 写路径的影子同步）.

    先 add/update（被引用方先出现），再按相反顺序 remove（先删引用方），
    最后 settings。返回空列表表示没有变化。
    """
    events: List[Dict[str, Any]] = []
    for kind in _KIND_ORDER:
        old_table = _table(old_state, kind)
        new_table = _table(new_state, kind)
        for key, node in new_table.items():
            if key not in old_table:
                events.append(_node_event(kind, key, node))
            else:
                patch = _changed_fields(old_table[key], node)
                if patch:
                    events.append({"op": kind + ".update", "id": str(key), "body": patch})

    for kind in reversed(_KIND_ORDER):
        old_table = _table(old_state, kind)
        new_table = _table(new_state, kind)
        for key in old_table:
            if key not in new_table:
                events.append({"op": kind + ".remove", "id": str(key),
                               "body": {"detach": True}})

    old_settings = _settings(old_state)
    new_settings = _settings(new_state)
    if old_settings != new_settings:
        patch = {key: copy.deepcopy(value) for key, value in new_settings.items()
                 if old_settings.get(key) != value}
        if patch:
            events.append({"op": "setting.update", "body": patch})
    return events


def _seq_of(event: Mapping[str, Any]) -> int:
    try:
        return int(event.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def events_to_state(events: Iterable[Dict[str, Any]]) -> PipelineState:
    """按 seq 升序 fold 回状态（测试/回放用）.

    非 dict 条目跳过；坏事件仍按 ``fold_event`` 的语义抛异常，调用方可用
    ``history.load_errors`` 定位。settings 是事件日志的投影：有
    ``setting.update`` 时从空 settings 开始 fold，回放才精确；没有时保留
    ``PipelineState`` 的默认 settings（与 ``PipelineHistory`` 的初始状态一致）。
    """
    ordered = sorted(
        (event for event in (events or []) if isinstance(event, Mapping)),
        key=_seq_of,
    )
    has_settings = any(
        str(event.get("op") or "").strip() == "setting.update" for event in ordered)
    state = PipelineState(settings={}) if has_settings else PipelineState()
    fold_events(state, [dict(event) for event in ordered])
    return state


__all__ = ["diff_events", "events_to_state", "seed_history", "state_to_events"]
