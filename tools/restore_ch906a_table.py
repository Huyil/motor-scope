#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""恢复被 AXF 重建覆盖的 CH906A 寄存器表。

CH906A 是 TCL 伪 MCU：寄存器表是「SFR 映射」（0x4000_0000 起 10 个寄存器 + 14 个变量），
不是从固件 AXF 生成的符号表。11-18 17:43 有人对它点了“从 AXF 重建符号”，把它覆盖成了
N32G2108 固件的 467 个变量（led_blink / sys.BATLevel / SpeedValue[] …），
`profile.json.source.axf` 也被改成那个 AXF。

本脚本按 `custom/ch906a-tool/ch906a/motorscope.py: profile_signal_defs()` 与
`custom/ch906a-tool/docs/motorscope.md` 的寄存器表重建 signals.json，并把 profile.json 的
source 清空（CH906A 不依赖 AXF/SVD）。原文件先备份。
"""
from __future__ import annotations

import json
import os
import shutil
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILES = os.path.join(ROOT, "profiles")
PDIR = os.path.join(PROFILES, "CH906A")
SIG = os.path.join(PDIR, "signals.json")
PROF = os.path.join(PDIR, "profile.json")

BASE = 0x40000000
ADDR = {name: BASE + off for name, off in (
    ("VMEAS", 0x00), ("IMEAS", 0x04), ("VSET", 0x08), ("ISET", 0x0C),
    ("CTRL", 0x10), ("RES", 0x14), ("STATUS", 0x18), ("SAMPLE", 0x1C),
    ("POWER", 0x20), ("ID", 0x24),
)}

DEFAULTS = ["CH906A.voltage", "CH906A.current", "CH906A.vset",
            "CH906A.iset", "CH906A.output_state", "CH906A.power"]


def var(name, addr, *, scale=1.0, unit="", axis="left", bit=None,
        signed=True, type_="int32_t", desc=""):
    return {
        "name": name, "addr": addr, "size": 4, "signed": bool(signed),
        "type": type_, "bit": bit, "float": False, "group": "CH906A",
        "scale": float(scale), "offset": 0.0, "unit": unit, "axis": axis,
        "visible": True, "desc": desc,
    }


VARIABLES = [
    var("CH906A.voltage", ADDR["VMEAS"], scale=1e-6, unit="V", axis="left",
        desc="实测电压（µV，×1e-6 → V）"),
    var("CH906A.current", ADDR["IMEAS"], scale=1e-6, unit="A", axis="right",
        desc="实测电流（µA，×1e-6 → A）"),
    var("CH906A.vset", ADDR["VSET"], scale=1e-3, unit="V", axis="left",
        desc="电压设定（mV，×1e-3 → V）"),
    var("CH906A.iset", ADDR["ISET"], scale=1e-3, unit="A", axis="right",
        desc="电流设定（mA，×1e-3 → A）"),
    var("CH906A.output", ADDR["CTRL"], bit=[0, 1], signed=False, type_="uint32_t",
        desc="CTRL.OUT_EN 输出使能（写 1 开输出）"),
    var("CH906A.range", ADDR["CTRL"], bit=[1, 2], signed=False, type_="uint32_t",
        desc="CTRL.RANGE 量程 0=低 1=高 2=自动"),
    var("CH906A.sense", ADDR["CTRL"], bit=[3, 1], signed=False, type_="uint32_t",
        desc="CTRL.SENSE 远端测量（安全策略：写 1 被拒绝）"),
    var("CH906A.resistance", ADDR["RES"], scale=1e-3, unit="Ω", signed=False,
        type_="uint32_t", desc="内阻设定（mΩ，×1e-3 → Ω）"),
    var("CH906A.output_state", ADDR["STATUS"], bit=[0, 1], signed=False,
        type_="uint32_t", desc="STATUS.OUT 实际输出状态"),
    var("CH906A.sense_state", ADDR["STATUS"], bit=[1, 1], signed=False,
        type_="uint32_t", desc="STATUS.SENSE 实际远端测量（应恒为 0）"),
    var("CH906A.valid", ADDR["STATUS"], bit=[2, 1], signed=False, type_="uint32_t",
        desc="STATUS.VALID 采样数据新鲜"),
    var("CH906A.sample_count", ADDR["SAMPLE"], signed=False, type_="uint32_t",
        desc="采样计数"),
    var("CH906A.power", ADDR["POWER"], scale=1e-6, unit="W", axis="right",
        desc="功率（µW，×1e-6 → W）"),
    var("CH906A.device_id", ADDR["ID"], signed=False, type_="uint32_t",
        desc="固定 0x906A"),
]


def reg(name, *, bits=None, signed=True, type_="int32_t", desc=""):
    return {
        "name": name, "addr": ADDR[name], "size": 4, "signed": bool(signed),
        "type": type_, "bits": list(bits or []), "desc": desc,
    }


PERIPHERALS = [{
    "name": "CH906A",
    "base": BASE,
    "type": "CH906A",
    "desc": "CH906A 电池模拟器 SFR 寄存器区（TCL 伪 MCU）",
    "regs": [
        reg("VMEAS", desc="实测电压 µV"),
        reg("IMEAS", desc="实测电流 µA"),
        reg("VSET", desc="电压设定 mV（可写）"),
        reg("ISET", desc="电流设定 mA（可写）"),
        reg("CTRL", type_="uint32_t", desc="输出/量程/远端测量（可写）", bits=[
            {"name": "OUT_EN", "shift": 0, "width": 1},
            {"name": "RANGE", "shift": 1, "width": 2},
            {"name": "SENSE", "shift": 3, "width": 1},
        ]),
        reg("RES", signed=False, type_="uint32_t", desc="内阻 mΩ（可写）"),
        reg("STATUS", type_="uint32_t", desc="实际输出/远端/数据有效", bits=[
            {"name": "OUT", "shift": 0, "width": 1},
            {"name": "SENSE", "shift": 1, "width": 1},
            {"name": "VALID", "shift": 2, "width": 1},
        ]),
        reg("SAMPLE", signed=False, type_="uint32_t", desc="采样计数"),
        reg("POWER", desc="功率 µW"),
        reg("ID", signed=False, type_="uint32_t", desc="固定 0x906A"),
    ],
}]


def main() -> int:
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if os.path.isfile(SIG):
        bak = SIG + ".bak-" + stamp + "-axf467"
        shutil.copy2(SIG, bak)
        print("备份:", bak)
    if os.path.isfile(PROF):
        bak = PROF + ".bak-" + stamp
        shutil.copy2(PROF, bak)
        print("备份:", bak)

    catalog = {
        "meta": {
            "generated_at": now,
            "mcu": "CH906A",
            "core": "sim",
            "register_source": "json",
            "register_table": "CH906A SFR 0x4000_0000",
            "variable_count": len(VARIABLES),
            "peripheral_count": len(PERIPHERALS),
            "profile": "CH906A",
            "note": "TCL 伪 MCU；表格由 custom/ch906a-tool/ch906a/motorscope.py + docs/motorscope.md 恢复，不依赖 AXF/SVD",
        },
        "variables": VARIABLES,
        "peripherals": PERIPHERALS,
        "defaults": DEFAULTS,
        "stall": {},
    }
    tmp = SIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, SIG)

    prof = {}
    if os.path.isfile(PROF):
        try:
            with open(PROF, "r", encoding="utf-8-sig") as f:
                prof = json.load(f)
        except Exception:
            prof = {}
    prof.update({
        "id": "CH906A",
        "name": "CH906A",
        "mcu": "CH906A",
        "arch": "cw32",
        "core": "sim",
        "note": "CH906A 电池模拟器 TCL 伪 MCU（0x4000_0000 寄存器，可读可写）",
        "target": "",
        "interface": "",
        "source": {},          # 不再指向任何 AXF/SVD：重建时不会又生成固件符号
        "defaults": DEFAULTS,
        "stall": {},
        "updated_at": now,
        "counts": {"variables": len(VARIABLES),
                   "peripherals": len(PERIPHERALS),
                   "generated_at": now},
    })
    prof.setdefault("ram", [0x20000000, 0x20002000])
    prof.setdefault("created_at", now)
    tmp = PROF + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, PROF)
    print("已写回: %s（%d 变量 / %d 外设）" % (SIG, len(VARIABLES), len(PERIPHERALS)))
    print("已写回: %s（source={}）" % PROF)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
