"""把现有运行时（SourceManager）读成 Pipeline 文档.

只读适配器：不写任何文件、不改 SourceManager。用于 ``GET /api/pipeline`` 的第一版，
以及迁移前的影子对比。旧对象只按 duck typing 访问，避免 import scope_server 造成循环。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import model


def _profile_ref(inst: Any) -> model.ProfileRef:
    prof = getattr(inst, "profile", None) or {}
    pid = str(prof.get("id") or getattr(inst, "profile_id", "") or "")
    name = str(prof.get("name") or pid or "")
    return model.ProfileRef(id=pid, name=name)


def _decode(sig: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "size": int(getattr(sig, "size", 4) or 4),
        "signed": bool(getattr(sig, "signed", False)),
        "float": bool(getattr(sig, "is_float", False)),
    }
    width = int(getattr(sig, "width", 0) or 0)
    if width:
        out["bit"] = [int(getattr(sig, "shift", 0) or 0), width]
    return out


def _addr(sig: Any) -> Optional[int]:
    try:
        addr = int(getattr(sig, "addr", 0) or 0)
    except (TypeError, ValueError):
        return None
    # 旧 Signal 用 0 表示“没有解析到地址”；0 不是可采样的 RAM/SFR 地址。
    return addr if addr > 0 else None


def _flag_for(app: Any, keys: List[str]) -> Dict[str, Any]:
    flags = getattr(app, "signal_flags", None) if app is not None else None
    if not isinstance(flags, dict):
        return {}
    for key in keys:
        if key and isinstance(flags.get(key), dict):
            return dict(flags[key])
    return {}


def from_manager(manager: Any, app: Any = None) -> model.PipelineState:
    """从 SourceManager 当前状态构建只读 PipelineState（seq=0）。"""
    state = model.PipelineState(seq=0)
    if manager is None:
        return state
    sources = getattr(manager, "sources", None) or {}
    if not isinstance(sources, dict):
        return state

    wave_index = 0
    for order, (sid, inst) in enumerate(sources.items()):
        sid = str(sid or getattr(inst, "id", "") or "source")
        dev_id = model.node_id("device", sid)
        prof = _profile_ref(inst)
        if prof.id:
            state.profiles[prof.id] = prof
        state.devices[dev_id] = model.Device(
            id=dev_id,
            label=str(getattr(inst, "label", "") or sid),
            driver=str(getattr(inst, "kind", "") or "openocd"),
            connection=dict(getattr(inst, "connection", None) or {}),
            profile=prof.id,
            enabled=bool(getattr(inst, "enabled", True)),
            color=str(getattr(inst, "color", "") or ""),
        )

        rate = float(getattr(inst, "rate", 100.0) or 100.0)
        signals = list(getattr(inst, "signals", None) or [])
        for sig in signals:
            local = str(getattr(sig, "id", "") or getattr(sig, "name", "") or "signal")
            sig_id = model.node_id("signal", sid + "_" + local)
            addr = _addr(sig)
            state.signals[sig_id] = model.Signal(
                id=sig_id,
                device=dev_id,
                label=str(getattr(sig, "name", "") or local),
                symbol=local,
                addr=addr,
                decode=_decode(sig),
                rate=rate,
                # 旧 Signal.visible 是 UI 显示标记；只要在 inst.signals 里就是采样集。
                enabled=True,
                resolved=addr is not None,
            )

            scale = float(getattr(sig, "scale", 1.0) or 1.0)
            offset = float(getattr(sig, "offset", 0.0) or 0.0)
            unit = str(getattr(sig, "unit", "") or "")
            series_id = sig_id
            if abs(scale - 1.0) > 1e-12 or abs(offset) > 1e-12 or unit:
                flt_id = model.node_id("filter", sid + "_" + local)
                ops: List[Dict[str, Any]] = []
                if abs(scale - 1.0) > 1e-12:
                    ops.append({"op": "scale", "k": scale})
                if abs(offset) > 1e-12:
                    ops.append({"op": "offset", "b": offset})
                state.filters[flt_id] = model.Filter(
                    id=flt_id, inputs=[sig_id], ops=ops, unit=unit,
                    enabled=True, version=1,
                )
                series_id = flt_id

            flags = _flag_for(app, [
                str(getattr(sig, "key", "") or ""), local, sig_id, series_id])
            if flags and flags.get("plot") is False and flags.get("table") is False:
                continue
            render = "table" if (flags.get("table") and flags.get("plot") is False) else "wave"
            wave_index += 1
            wav_id = model.node_id("wave", sid + "_" + local)
            state.waves[wav_id] = model.Wave(
                id=wav_id, inputs=[series_id], render=render,
                pane="p%d" % (order + 1), axis=str(getattr(sig, "axis", "") or "left"),
                enabled=True,
            )

    return state


def to_legacy_signals(state: model.PipelineState) -> List[Dict[str, Any]]:
    """只读投影：把 Pipeline 的 Signal 还原成旧 /api/config 形状（迁移期用）。"""
    out: List[Dict[str, Any]] = []
    for sig in state.signals.values():
        dev = state.devices.get(sig.device)
        decode = dict(sig.decode or {})
        item: Dict[str, Any] = {
            "id": sig.id, "name": sig.label or sig.symbol or sig.id,
            "addr": int(sig.addr or 0), "size": int(decode.get("size") or 4),
            "signed": bool(decode.get("signed")),
            "float": bool(decode.get("float")),
            "scale": 1.0, "offset": 0.0, "unit": "",
            "source": dev.id if dev else "", "key": sig.id,
        }
        if decode.get("bit"):
            item["bit"] = list(decode["bit"])
        out.append(item)
    return out
