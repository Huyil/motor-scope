"""把现有运行时（SourceManager）读成 Pipeline 文档.

只读适配器：不写任何文件、不改 SourceManager。用于 ``GET /api/pipeline`` 的第一版，
以及迁移前的影子对比。旧对象只按 duck typing 访问，避免 import scope_server 造成循环。
"""
from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

from . import model

_KIND_LABELS = {
    "openocd": "HID 调试器",
    "attach": "TCL 桥",
    "sim": "仿真",
    "stream": "流源",
}

_ARCH_LABELS = {
    "cw32": "ARM Cortex-M",
    "arm": "ARM Cortex-M",
    "riscv": "RISC-V",
}


def _basename(path: Any) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.basename(raw.replace("\\", "/")) or raw


def _fmt_hex(addr: Optional[int]) -> str:
    if addr is None:
        return ""
    try:
        return "0x%08X" % int(addr)
    except (TypeError, ValueError):
        return ""


def _fmt_ram(ram: Any) -> str:
    if isinstance(ram, (list, tuple)) and len(ram) >= 2:
        try:
            lo, hi = int(ram[0]), int(ram[1])
            kb = max(0, hi - lo) / 1024.0
            kb_s = ("%dKB" % int(kb)) if abs(kb - int(kb)) < 1e-6 else ("%.1fKB" % kb)
            return "0x%08X..0x%08X (%s)" % (lo, hi, kb_s)
        except (TypeError, ValueError):
            pass
    return ""


def _debugger_id_of(inst: Any) -> str:
    did = str(getattr(inst, "debugger_id", "") or "").strip()
    if did:
        return did
    kind = str(getattr(inst, "kind", "") or "openocd").lower()
    conn = dict(getattr(inst, "connection", None) or {})
    if kind == "openocd":
        serial = str(conn.get("serial") or "").strip()
        if serial:
            return "dap:" + serial.lower()
        parts = [str(conn.get(k) or "").strip() for k in ("openocd", "iface", "target")]
        return "ocd:" + "|".join(parts)
    if kind == "attach":
        host = str(conn.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        try:
            port = int(conn.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        return "tcl:%s:%d" % (host, port)
    if kind == "sim":
        return "sim:" + str(getattr(inst, "id", "") or "default")
    return "%s:%s" % (kind, str(getattr(inst, "id", "") or ""))


def _endpoint_of(kind: str, conn: Dict[str, Any]) -> str:
    kind = str(kind or "openocd").lower()
    if kind == "openocd":
        serial = str((conn or {}).get("serial") or "").strip()
        return ("S/N " + serial) if serial else "未指定序列号"
    if kind == "attach":
        host = str((conn or {}).get("host") or "127.0.0.1").strip() or "127.0.0.1"
        try:
            port = int((conn or {}).get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        return "%s:%d" % (host, port) if port else host
    if kind == "sim":
        return "内置波形仿真"
    return kind


def _type_str(decode: Dict[str, Any]) -> str:
    size = int(decode.get("size") or 4)
    bits = size * 8
    if decode.get("float"):
        base = "f%d" % bits
    else:
        base = ("s%d" if decode.get("signed") else "u%d") % bits
    bit = decode.get("bit")
    if isinstance(bit, (list, tuple)) and len(bit) == 2:
        try:
            return "%s[%d:%d]" % (base, int(bit[0]), int(bit[1]))
        except (TypeError, ValueError):
            pass
    return base


def _catalog_index(catalog: Any) -> Tuple[Dict[str, Dict[str, Any]], Dict[int, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """从 inst.catalog 抽取外设寄存器（按名/地址）与 RAM 变量元数据。"""
    reg_by_name: Dict[str, Dict[str, Any]] = {}
    reg_by_addr: Dict[int, Dict[str, Any]] = {}
    var_by_name: Dict[str, Dict[str, Any]] = {}
    if not isinstance(catalog, dict):
        return reg_by_name, reg_by_addr, var_by_name
    for v in catalog.get("variables") or []:
        if not isinstance(v, dict):
            continue
        for key in (v.get("id"), v.get("name")):
            if key:
                var_by_name[str(key)] = v
    for p in catalog.get("peripherals") or []:
        if not isinstance(p, dict):
            continue
        pname = str(p.get("name") or "")
        for r in p.get("registers") or []:
            if not isinstance(r, dict):
                continue
            rname = str(r.get("name") or "")
            full = ("%s.%s" % (pname, rname)) if (pname and rname and "." not in rname) else rname
            meta = {"peripheral": pname, "register": rname, "desc": str(r.get("desc") or "")}
            for k in (r.get("id"), full, rname):
                if k:
                    reg_by_name[str(k)] = meta
            try:
                raddr = int(r.get("addr")) if r.get("addr") is not None else None
            except (TypeError, ValueError):
                raddr = None
            if raddr is not None and raddr not in reg_by_addr:
                reg_by_addr[raddr] = meta
            for f in r.get("fields") or []:
                if not isinstance(f, dict):
                    continue
                fname = str(f.get("name") or "")
                fmeta = {"peripheral": pname, "register": rname, "field": fname,
                         "desc": str(f.get("desc") or r.get("desc") or "")}
                for fk in (f.get("id"), "%s.%s.%s" % (pname, rname, fname), "%s.%s" % (rname, fname)):
                    if fk:
                        reg_by_name[str(fk)] = fmeta
    return reg_by_name, reg_by_addr, var_by_name


def _classify_signal(sig: Any, addr: Optional[int], local: str,
                     reg_by_name: Dict[str, Dict[str, Any]],
                     reg_by_addr: Dict[int, Dict[str, Any]],
                     var_by_name: Dict[str, Dict[str, Any]]) -> Tuple[str, str, str]:
    """判定信号类别 (register / variable / custom)、归属外设与说明。"""
    name = str(getattr(sig, "name", "") or local)
    reg_hit = reg_by_name.get(local) or reg_by_name.get(name)
    if reg_hit is None and addr is not None:
        reg_hit = reg_by_addr.get(int(addr)) or reg_by_addr.get(int(addr) & ~0x3)
    if reg_hit is not None:
        return "register", str(reg_hit.get("peripheral") or ""), str(reg_hit.get("desc") or "")
    if addr is not None and 0x40000000 <= int(addr) < 0x60000000:
        periph = name.split(".", 1)[0] if "." in name else "SFR"
        return "register", periph, ""
    var_hit = var_by_name.get(local) or var_by_name.get(name)
    if var_hit is not None:
        return "variable", "", str(var_hit.get("desc") or "")
    if addr is not None and 0x20000000 <= int(addr) < 0x40000000:
        return "variable", "", ""
    if addr is None:
        return "variable", "", ""
    return "custom", "", ""


def _list_profiles_safe(app: Any) -> Tuple[List[Dict[str, Any]], str]:
    """安全读取机型列表与当前激活机型 ID（兼容轻量 mock）。"""
    active = str(((getattr(app, "profile", None) or {}) if app is not None else {}).get("id") or "")
    root = getattr(app, "profiles_root", None) if app is not None else None
    if not root:
        return [], active
    try:
        import profiles as profiles_mod
        items = profiles_mod.list_profiles(root) or []
        if not active:
            active = str(profiles_mod.get_active(root) or "")
        return [dict(x) for x in items if isinstance(x, dict)], active
    except Exception:
        return [], active


def _chip_summary(inst: Any) -> Optional[Dict[str, Any]]:
    chip = getattr(inst, "chip", None)
    backend = getattr(inst, "backend", None)
    cpuid = getattr(backend, "cpuid", None) if backend is not None else None
    if isinstance(chip, dict) and (chip.get("detected") or chip.get("evidence") or chip.get("warning") or chip.get("error")):
        ev = chip.get("evidence") if isinstance(chip.get("evidence"), dict) else {}
        cid = ev.get("cpuid", cpuid)
        return {
            "detected": str(chip.get("detected") or ""),
            "expected": str(chip.get("expected") or getattr(inst, "mcu", "") or ""),
            "match": chip.get("match"),
            "warning": str(chip.get("warning") or ""),
            "error": str(chip.get("error") or ""),
            "vendor": str(chip.get("vendor") or ""),
            "family": str(chip.get("family") or ""),
            "cpuid": cid,
            "cpuid_hex": _fmt_hex(cid) if cid is not None else "",
            "flash_kb": ev.get("flash_kb"),
        }
    if cpuid is not None:
        return {
            "detected": "",
            "expected": str(getattr(inst, "mcu", "") or ""),
            "match": None,
            "warning": "",
            "error": "",
            "vendor": "",
            "family": "",
            "cpuid": cpuid,
            "cpuid_hex": _fmt_hex(cpuid),
            "flash_kb": None,
        }
    return None


def _source_status_tag(inst: Any) -> str:
    if not bool(getattr(inst, "enabled", True)):
        return "disabled"
    if bool(getattr(inst, "recovering", False)):
        return "recovering"
    connected = bool(getattr(inst, "connected", False) and getattr(inst, "backend", None) is not None)
    err = str(getattr(inst, "error", "") or "")
    if err and not connected:
        return "error"
    if connected:
        if err:
            return "error"
        return "sampling" if (getattr(inst, "signals", None) or []) else "connected"
    return "idle"


def build_chain(manager: Any, app: Any = None,
                state: Optional[model.PipelineState] = None) -> Dict[str, Any]:
    """构建真实分层信号链视图：信号源 → 机器型号 → MCU型号 → 寄存器/信号 + 采集状态。

    纯只读快照：不触发 USB 枚举、不发硬件命令、不改运行时状态。
    """
    if state is None:
        state = from_manager(manager, app)

    sources_map = getattr(manager, "sources", None) if manager is not None else None
    if not isinstance(sources_map, dict):
        sources_map = {}
    primary_id = str(getattr(manager, "primary_id", "") or "") if manager is not None else ""

    # 1. 安全读取调试器注册表与 MCU 型号库（不触发写盘）
    raw_debuggers: Dict[str, Dict[str, Any]] = {}
    if manager is not None:
        loader = getattr(manager, "_load_debuggers", None)
        if callable(loader) and not getattr(manager, "debuggers_loaded", True):
            try:
                loader()
            except Exception:
                pass
        for did, meta in (getattr(manager, "debuggers", None) or {}).items():
            if isinstance(meta, dict):
                raw_debuggers[str(did)] = dict(meta)

    raw_mcus: Dict[str, Dict[str, Any]] = {}
    if manager is not None:
        mloader = getattr(manager, "_load_mcus", None)
        if callable(mloader) and not getattr(manager, "mcus_loaded", True):
            try:
                mloader()
            except Exception:
                pass
        for mid, meta in (getattr(manager, "mcus", None) or {}).items():
            if isinstance(meta, dict):
                raw_mcus[str(mid)] = dict(meta)

    profile_metas, active_profile = _list_profiles_safe(app)
    profiles_by_id: Dict[str, Dict[str, Any]] = {
        str(m.get("id")): m for m in profile_metas if m.get("id")
    }
    # 补齐只存在于 inst.profile 中但未落盘的机型（例如 mock / 临时源）
    for inst in sources_map.values():
        prof = getattr(inst, "profile", None) or {}
        pid = str(prof.get("id") or getattr(inst, "profile_id", "") or "")
        if pid and pid not in profiles_by_id:
            profiles_by_id[pid] = dict(prof, id=pid, name=str(prof.get("name") or pid))

    # 2. 收集绑定、信号与实时值
    bindings_by_debugger: Dict[str, List[Dict[str, Any]]] = {}
    bindings_by_machine: Dict[str, List[Dict[str, Any]]] = {}
    chips_by_mcu: Dict[str, List[Dict[str, Any]]] = {}
    all_signals: List[Dict[str, Any]] = []
    links: List[Dict[str, Any]] = []
    now_mono = time.monotonic()

    for sid, inst in sources_map.items():
        sid = str(sid or getattr(inst, "id", "") or "source")
        dev_id = model.node_id("device", sid)
        kind = str(getattr(inst, "kind", "") or "openocd").lower()
        conn = dict(getattr(inst, "connection", None) or {})
        dbg_id = _debugger_id_of(inst)
        dbg_meta = raw_debuggers.get(dbg_id) or {}
        dbg_label = str(dbg_meta.get("label") or getattr(inst, "label", "") or sid)
        if dbg_id not in raw_debuggers:
            raw_debuggers[dbg_id] = {
                "id": dbg_id, "label": dbg_label, "kind": kind,
                "connection": conn, "launch": dict(getattr(inst, "launch", None) or {}),
            }

        prof = dict(getattr(inst, "profile", None) or {})
        pid = str(prof.get("id") or getattr(inst, "profile_id", "") or "")
        if pid and pid in profiles_by_id:
            merged_prof = dict(profiles_by_id[pid])
            merged_prof.update({k: v for k, v in prof.items() if v})
            prof = merged_prof
        p_name = str(prof.get("name") or pid or "")
        mcu_name = str(prof.get("mcu") or getattr(inst, "mcu", "") or "")
        mcu_id = str(prof.get("mcu_id") or mcu_name or "")
        arch = str(prof.get("arch") or getattr(inst, "arch", "") or "cw32").lower()
        core = str(prof.get("core") or "")
        ram_str = _fmt_ram(prof.get("ram"))
        psrc = prof.get("source") if isinstance(prof.get("source"), dict) else {}
        target_cfg = _basename(conn.get("target") or prof.get("target") or "")
        reg_src = _basename(psrc.get("svd") or psrc.get("table") or "")
        axf_name = _basename(psrc.get("axf") or "")

        connected = bool(getattr(inst, "connected", False) and getattr(inst, "backend", None) is not None)
        enabled = bool(getattr(inst, "enabled", True))
        recovering = bool(getattr(inst, "recovering", False))
        err = str(getattr(inst, "error", "") or "")
        suspect = str(getattr(inst, "suspect", "") or "")
        rate = round(float(getattr(inst, "rate", 100.0) or 100.0), 1)
        rate_actual = round(float(getattr(inst, "rate_actual", 0.0) or 0.0), 1)
        busy_ms = round(float(getattr(inst, "busy_ms", 0.0) or 0.0), 2)
        duty = round(float(getattr(inst, "duty", 0.0) or 0.0), 3)
        drops = int(getattr(inst, "drops", 0) or 0)
        recoveries = int(getattr(inst, "recoveries", 0) or 0)
        status_tag = _source_status_tag(inst)

        tcl_ep = ""
        tcl_fn = getattr(inst, "_tcl_endpoint", None)
        if callable(tcl_fn):
            try:
                tcl_ep = str(tcl_fn() or "")
            except Exception:
                tcl_ep = ""
        svc_running = False
        svc_fn = getattr(inst, "_service_running", None)
        if callable(svc_fn):
            try:
                svc_running = bool(svc_fn(fresh=False))
            except Exception:
                svc_running = False
        panel_url = ""
        panel_fn = getattr(inst, "_panel_url", None)
        if callable(panel_fn):
            try:
                panel_url = str(panel_fn() or "")
            except Exception:
                panel_url = ""

        chip = _chip_summary(inst)
        if mcu_id and chip is not None:
            chips_by_mcu.setdefault(mcu_id, []).append(
                dict(chip, source_id=sid, machine_id=pid))

        # 采样实时快照（非阻塞）
        last_values: Dict[str, Any] = {}
        last_read_at = getattr(inst, "last_read_at", None)
        last_t = getattr(inst, "last_t", None)
        inst_lock = getattr(inst, "lock", None)
        if inst_lock is not None:
            try:
                with inst_lock:
                    last_values = dict(getattr(inst, "last_values", None) or {})
                    last_read_at = getattr(inst, "last_read_at", None)
                    last_t = getattr(inst, "last_t", None)
            except Exception:
                last_values = dict(getattr(inst, "last_values", None) or {})
        else:
            last_values = dict(getattr(inst, "last_values", None) or {})

        stale = bool(
            connected and (
                last_read_at is None
                or (now_mono - float(last_read_at)) > max(1.5, 3.0 / max(0.1, rate))
            )
        )

        catalog = getattr(inst, "catalog", None) or {}
        reg_by_name, reg_by_addr, var_by_name = _catalog_index(catalog)
        cat_counts = {
            "variables": len(catalog.get("variables") or [])
            or int((prof.get("counts") or {}).get("variables") or 0),
            "peripherals": len(catalog.get("peripherals") or [])
            or int((prof.get("counts") or {}).get("peripherals") or 0),
        }

        link_signals: List[Dict[str, Any]] = []
        reg_cnt = 0
        var_cnt = 0
        custom_cnt = 0
        unres_cnt = 0

        for sig in list(getattr(inst, "signals", None) or []):
            local = str(getattr(sig, "id", "") or getattr(sig, "name", "") or "signal")
            sig_id = model.node_id("signal", sid + "_" + local)
            flt_id = model.node_id("filter", sid + "_" + local)
            wav_id = model.node_id("wave", sid + "_" + local)
            addr = _addr(sig)
            decode = _decode(sig)
            cat, periph, desc = _classify_signal(
                sig, addr, local, reg_by_name, reg_by_addr, var_by_name)
            resolved = addr is not None
            if not resolved:
                unres_cnt += 1
            if cat == "register":
                reg_cnt += 1
            elif cat == "variable":
                var_cnt += 1
            else:
                custom_cnt += 1

            scale = float(getattr(sig, "scale", 1.0) or 1.0)
            offset = float(getattr(sig, "offset", 0.0) or 0.0)
            unit = str(getattr(sig, "unit", "") or "")
            sig_key = str(getattr(sig, "key", "") or (sid + "::" + local))
            raw_val = last_values.get(sig_key)
            if raw_val is None and local in last_values:
                raw_val = last_values.get(local)
            phys_val = None
            if raw_val is not None:
                try:
                    phys_val = float(raw_val) * scale + offset
                except (TypeError, ValueError):
                    phys_val = None

            flags = _flag_for(app, [sig_key, local, sig_id, flt_id])
            roles = {
                "plot": bool(flags.get("plot", True)) if flags else True,
                "table": bool(flags.get("table", True)) if flags else True,
                "write": bool(flags.get("write", False)) if flags else False,
                "support": bool(flags.get("support", False)) if flags else False,
            }

            item = {
                "id": sig_id,
                "key": sig_key,
                "name": str(getattr(sig, "name", "") or local),
                "symbol": local,
                "category": cat,
                "peripheral": periph,
                "desc": desc,
                "source_id": sid,
                "device_id": dev_id,
                "debugger_id": dbg_id,
                "debugger_label": dbg_label,
                "machine_id": pid,
                "machine_name": p_name,
                "mcu": mcu_name,
                "addr": addr,
                "addr_hex": _fmt_hex(addr),
                "decode": decode,
                "type_str": _type_str(decode),
                "scale": scale,
                "offset": offset,
                "unit": unit,
                "rate": rate,
                "axis": str(getattr(sig, "axis", "") or "left"),
                "color": str(getattr(sig, "color", "") or ""),
                "step": bool(getattr(sig, "step", False)),
                "resolved": resolved,
                "enabled": enabled,
                "connected": connected,
                "stale": stale,
                "raw_value": raw_val,
                "phys_value": phys_val,
                "last_t": round(float(last_t), 1) if last_t is not None else None,
                "roles": roles,
                "filter_id": flt_id if flt_id in state.filters else "",
                "wave_id": wav_id if wav_id in state.waves else "",
            }
            link_signals.append(item)
            all_signals.append(item)

        plan_stats = None
        backend = getattr(inst, "backend", None)
        plan_fn = getattr(backend, "plan_stats", None) if backend is not None else None
        if callable(plan_fn):
            try:
                plan_stats = plan_fn()
            except Exception:
                plan_stats = None

        binding_summary = {
            "source_id": sid,
            "device_id": dev_id,
            "label": str(getattr(inst, "label", "") or sid),
            "debugger_id": dbg_id,
            "debugger_label": dbg_label,
            "kind": kind,
            "kind_label": _KIND_LABELS.get(kind, kind),
            "endpoint": _endpoint_of(kind, conn),
            "iface": _basename(conn.get("iface") or ""),
            "tcl": tcl_ep,
            "machine_id": pid,
            "machine_name": p_name,
            "mcu": mcu_name,
            "mcu_id": mcu_id,
            "status": status_tag,
            "connected": connected,
            "enabled": enabled,
            "recovering": recovering,
            "error": err,
            "suspect": suspect,
            "rate": rate,
            "rate_actual": rate_actual,
            "busy_ms": busy_ms,
            "duty": duty,
            "drops": drops,
            "recoveries": recoveries,
            "signal_count": len(link_signals),
            "register_count": reg_cnt,
            "variable_count": var_cnt,
            "custom_count": custom_cnt,
            "unresolved_count": unres_cnt,
            "color": str(getattr(inst, "color", "") or ""),
            "service_running": svc_running,
            "panel_url": panel_url,
            "session": str(getattr(inst, "session", "") or ""),
            "chip": chip,
        }
        bindings_by_debugger.setdefault(dbg_id, []).append(binding_summary)
        if pid:
            bindings_by_machine.setdefault(pid, []).append(binding_summary)

        links.append({
            "source_id": sid,
            "device_id": dev_id,
            "label": binding_summary["label"],
            "color": binding_summary["color"],
            "is_primary": sid == primary_id,
            "status": status_tag,
            "debugger": {
                "id": dbg_id,
                "label": dbg_label,
                "kind": kind,
                "kind_label": _KIND_LABELS.get(kind, kind),
                "endpoint": _endpoint_of(kind, conn),
                "iface": _basename(conn.get("iface") or ""),
                "tcl": tcl_ep,
                "connected": connected,
                "enabled": enabled,
                "recovering": recovering,
                "error": err,
                "suspect": suspect,
                "rate": rate,
                "rate_actual": rate_actual,
                "busy_ms": busy_ms,
                "duty": duty,
                "drops": drops,
                "recoveries": recoveries,
                "service_running": svc_running,
                "panel_url": panel_url,
            },
            "machine": {
                "id": pid,
                "name": p_name,
                "note": str(prof.get("note") or ""),
                "active": bool(pid and pid == active_profile),
                "axf": axf_name,
                "svd": _basename(psrc.get("svd") or ""),
                "table": _basename(psrc.get("table") or ""),
                "counts": cat_counts,
            } if pid else None,
            "mcu": {
                "id": mcu_id,
                "mcu": mcu_name,
                "arch": arch,
                "arch_label": _ARCH_LABELS.get(arch, arch),
                "core": core,
                "ram": ram_str,
                "target": target_cfg,
                "reg_source": reg_src,
                "chip": chip,
            } if (mcu_name or chip) else None,
            "signals": {
                "total": len(link_signals),
                "registers": reg_cnt,
                "variables": var_cnt,
                "custom": custom_cnt,
                "unresolved": unres_cnt,
                "items": link_signals,
            },
            "plan": plan_stats,
        })

    # 3. 信号源 / 调试器层列表（含空闲调试器）
    debuggers_out: List[Dict[str, Any]] = []
    for did, meta in raw_debuggers.items():
        kind = str(meta.get("kind") or "openocd").lower()
        conn = dict(meta.get("connection") or {})
        b_list = bindings_by_debugger.get(did, [])
        active_b = next((b for b in b_list if b["connected"]), None) or (b_list[0] if b_list else None)
        debuggers_out.append({
            "id": did,
            "label": str(meta.get("label") or did),
            "kind": kind,
            "kind_label": _KIND_LABELS.get(kind, kind),
            "endpoint": _endpoint_of(kind, conn),
            "iface": _basename(conn.get("iface") or ""),
            "connected": any(b["connected"] for b in b_list),
            "recovering": any(b["recovering"] for b in b_list),
            "error": (active_b or {}).get("error") or "",
            "status": (active_b or {}).get("status") if b_list else "idle",
            "rate": (active_b or {}).get("rate") or 0.0,
            "rate_actual": (active_b or {}).get("rate_actual") or 0.0,
            "busy_ms": (active_b or {}).get("busy_ms") or 0.0,
            "duty": (active_b or {}).get("duty") or 0.0,
            "drops": sum(int(b.get("drops") or 0) for b in b_list),
            "recoveries": sum(int(b.get("recoveries") or 0) for b in b_list),
            "tcl": (active_b or {}).get("tcl") or "",
            "service_running": any(b.get("service_running") for b in b_list),
            "panel_url": (active_b or {}).get("panel_url") or "",
            "bindings": b_list,
        })
    debuggers_out.sort(key=lambda x: (not x["connected"], not x["bindings"], x["label"]))

    # 4. 机器型号层列表（含未绑定机器）
    machines_out: List[Dict[str, Any]] = []
    mcu_machines: Dict[str, List[str]] = {}
    mcu_periph_counts: Dict[str, int] = {}
    mcu_cores: Dict[str, str] = {}
    mcu_rams: Dict[str, str] = {}

    for pid, meta in profiles_by_id.items():
        b_list = bindings_by_machine.get(pid, [])
        mcu_name = str(meta.get("mcu") or "")
        mcu_id = str(meta.get("mcu_id") or mcu_name or "")
        arch = str(meta.get("arch") or "cw32").lower()
        core = str(meta.get("core") or "")
        ram_str = _fmt_ram(meta.get("ram"))
        psrc = meta.get("source") if isinstance(meta.get("source"), dict) else {}
        counts = meta.get("counts") if isinstance(meta.get("counts"), dict) else {}
        periph_n = int(counts.get("peripherals") or 0)
        var_n = int(counts.get("variables") or 0)

        if mcu_id:
            if mcu_id not in raw_mcus:
                raw_mcus[mcu_id] = {
                    "id": mcu_id, "mcu": mcu_name or mcu_id, "arch": arch,
                    "target": str(meta.get("target") or ""),
                    "svd": str(psrc.get("svd") or ""),
                    "table": str(psrc.get("table") or ""),
                    "note": str(meta.get("note") or ""),
                }
            mcu_machines.setdefault(mcu_id, []).append(pid)
            mcu_periph_counts[mcu_id] = max(mcu_periph_counts.get(mcu_id, 0), periph_n)
            if core and not mcu_cores.get(mcu_id):
                mcu_cores[mcu_id] = core
            if ram_str and not mcu_rams.get(mcu_id):
                mcu_rams[mcu_id] = ram_str

        if any(b["status"] == "sampling" for b in b_list):
            m_status = "sampling"
        elif any(b["connected"] for b in b_list):
            m_status = "connected"
        elif any(b["recovering"] for b in b_list):
            m_status = "recovering"
        elif any(b["error"] for b in b_list):
            m_status = "error"
        elif b_list:
            m_status = "idle"
        else:
            m_status = "unbound"

        machines_out.append({
            "id": pid,
            "name": str(meta.get("name") or pid),
            "note": str(meta.get("note") or ""),
            "active": pid == active_profile,
            "mcu": mcu_name,
            "mcu_id": mcu_id,
            "arch": arch,
            "arch_label": _ARCH_LABELS.get(arch, arch),
            "core": core,
            "ram": ram_str,
            "target": _basename(meta.get("target") or ""),
            "axf": _basename(psrc.get("axf") or ""),
            "svd": _basename(psrc.get("svd") or ""),
            "table": _basename(psrc.get("table") or ""),
            "header": _basename(psrc.get("header") or ""),
            "counts": {"variables": var_n, "peripherals": periph_n},
            "status": m_status,
            "bindings": b_list,
        })
    machines_out.sort(key=lambda x: (
        not x["active"],
        x["status"] not in ("sampling", "connected"),
        not x["bindings"],
        x["name"],
    ))

    # 5. MCU 型号层列表
    mcus_out: List[Dict[str, Any]] = []
    for mid, meta in raw_mcus.items():
        arch = str(meta.get("arch") or "cw32").lower()
        svd_b = _basename(meta.get("svd") or "")
        tbl_b = _basename(meta.get("table") or "")
        mcus_out.append({
            "id": mid,
            "mcu": str(meta.get("mcu") or mid),
            "arch": arch,
            "arch_label": _ARCH_LABELS.get(arch, arch),
            "core": mcu_cores.get(mid, ""),
            "ram": mcu_rams.get(mid, ""),
            "target": _basename(meta.get("target") or ""),
            "svd": svd_b,
            "table": tbl_b,
            "reg_source": svd_b or tbl_b,
            "peripherals_count": mcu_periph_counts.get(mid, 0),
            "note": str(meta.get("note") or ""),
            "machines": sorted(mcu_machines.get(mid, [])),
            "detected_chips": chips_by_mcu.get(mid, []),
        })
    mcus_out.sort(key=lambda x: (not x["detected_chips"], not x["machines"], x["mcu"]))

    # 6. 采集 / 录制 / 缓存状态
    sampler = getattr(app, "sampler", None) if app is not None else None
    recorder = getattr(sampler, "recorder", None) if sampler is not None else None
    cache = getattr(app, "record_cache", None) if app is not None else None
    cache_info: Dict[str, Any] = {"enabled": False}
    if cache is not None and callable(getattr(cache, "info", None)):
        try:
            ci = cache.info() or {}
            cur = ci.get("current") if isinstance(ci.get("current"), dict) else {}
            cache_info = {
                "enabled": bool(ci.get("enabled", True)),
                "session_id": str(cur.get("id") or ci.get("current_id") or ""),
                "blocks": int(cur.get("blocks") or 0),
                "points": int(cur.get("points") or 0),
                "bytes": int(cur.get("bytes") or ci.get("total_bytes") or 0),
                "sessions": len(ci.get("sessions") or []),
            }
        except Exception:
            cache_info = {"enabled": False}

    sampler_info: Dict[str, Any] = {
        "running": bool(getattr(sampler, "source", None) is not None),
        "rate": round(float(getattr(sampler, "rate", 0.0) or 0.0), 1),
        "rate_actual": round(float(getattr(sampler, "rate_actual", 0.0) or 0.0), 1),
        "busy_ms": round(float(getattr(sampler, "busy_ms", 0.0) or 0.0), 2),
        "duty": round(float(getattr(sampler, "duty", 0.0) or 0.0), 3),
        "samples": int(getattr(sampler, "samples", 0) or 0),
        "history_count": len(getattr(sampler, "history", None) or ()),
        "generation": int(getattr(sampler, "generation", 0) or 0),
        "error": str(getattr(sampler, "error", "") or ""),
    } if sampler is not None else {
        "running": False, "rate": 0.0, "rate_actual": 0.0, "busy_ms": 0.0,
        "duty": 0.0, "samples": 0, "history_count": 0, "generation": 0, "error": "",
    }
    recorder_info = {
        "active": bool(getattr(recorder, "active", False)) if recorder is not None else False,
        "count": int(getattr(recorder, "count", 0) or 0) if recorder is not None else 0,
    }

    links.sort(key=lambda x: (
        x["status"] not in ("sampling", "connected"),
        not x["is_primary"],
        x["label"],
    ))

    reg_total = sum(1 for s in all_signals if s["category"] == "register")
    var_total = sum(1 for s in all_signals if s["category"] == "variable")
    custom_total = sum(1 for s in all_signals if s["category"] == "custom")
    unres_total = sum(1 for s in all_signals if not s["resolved"])
    write_flagged = sum(1 for s in all_signals if (s.get("roles") or {}).get("write"))

    return {
        "sources": debuggers_out,
        "mcus": mcus_out,
        "machines": machines_out,
        "signals": all_signals,
        "links": links,
        "capture": {
            "sampler": sampler_info,
            "recorder": recorder_info,
            "cache": cache_info,
            "writes": len(state.writes) + write_flagged,
        },
        "counts": {
            "debuggers": len(debuggers_out),
            "debuggers_online": sum(1 for d in debuggers_out if d["connected"]),
            "debuggers_idle": sum(1 for d in debuggers_out if not d["bindings"]),
            "bindings": len(links),
            "bindings_sampling": sum(1 for l in links if l["status"] == "sampling"),
            "mcus": len(mcus_out),
            "machines": len(machines_out),
            "machines_bound": sum(1 for m in machines_out if m["bindings"]),
            "machines_unbound": sum(1 for m in machines_out if not m["bindings"]),
            "signals": len(all_signals),
            "registers": reg_total,
            "variables": var_total,
            "custom": custom_total,
            "unresolved": unres_total,
            "writes": len(state.writes) + write_flagged,
        },
    }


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
