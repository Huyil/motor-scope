"""Pipeline HTTP 适配层（纯函数，方便单测；不依赖 scope_server）。"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from . import adapter, model
from .compile import compile_pipeline


def _state_for(app: Any) -> Tuple[model.PipelineState, Any]:
    hist = getattr(app, "pipeline_history", None)
    if hist is not None:
        return hist.state, hist
    return adapter.from_manager(getattr(app, "manager", None), app), None


def _payload(app: Any) -> Dict[str, Any]:
    state, hist = _state_for(app)
    runtime = compile_pipeline(state)
    summary = model.summary(state)
    summary["valid"] = bool(runtime.valid)
    summary["errors"] = len(runtime.errors)
    summary["warnings"] = len(runtime.warnings)
    chain = adapter.build_chain(getattr(app, "manager", None), app, state=state)
    return {
        "ok": True,
        "mode": "log" if hist is not None else "live",
        "seq": int(state.seq),
        "state": state.to_dict(),
        "runtime": runtime.to_dict(),
        "summary": summary,
        "chain": chain,
    }


def pipeline_payload(app: Any) -> Dict[str, Any]:
    """GET /api/pipeline：只读快照（当前运行时或已启用的日志）。"""
    return _payload(app)


def pipeline_history_payload(app: Any, since: int = 0,
                             limit: int = 200) -> Dict[str, Any]:
    """GET /api/pipeline/history：变更事件（log 模式才有内容）。"""
    state, hist = _state_for(app)
    events = []
    if hist is not None:
        events = hist.history(since=int(since or 0), limit=int(limit or 200))
    return {"ok": True, "seq": int(state.seq), "events": events}


def pipeline_append_payload(app: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    """POST /api/pipeline/append：唯一配置写入口（需要显式启用日志）。"""
    hist = getattr(app, "pipeline_history", None)
    if hist is None:
        raise RuntimeError("Pipeline 写入口未启用（只读模式）")
    body = dict(body or {})
    events = body.get("events")
    if not isinstance(events, list) or not events:
        raise RuntimeError("events 必须是非空数组")
    base_seq = body.get("base_seq")
    actor = str(body.get("actor") or "api")
    res = hist.append(events, base_seq=base_seq, actor=actor)
    payload = _payload(app)
    payload["append"] = res
    return payload


def pipeline_undo_payload(app: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    hist = getattr(app, "pipeline_history", None)
    if hist is None:
        raise RuntimeError("Pipeline 写入口未启用（只读模式）")
    body = dict(body or {})
    res = hist.undo(int(body.get("seq") or 0), actor=str(body.get("actor") or "api"))
    payload = _payload(app)
    payload["undo"] = res
    return payload
