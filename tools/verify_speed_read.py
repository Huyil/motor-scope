#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 OpenOCD 直接读 SPEED(N32G003) 目标内存，验证 motor.rpm 读数。

在 Windows 上直接运行（需要能访问 USB 探针）：
    python tools\\verify_speed_read.py

读 0x20000140 (motor.rpm) 等地址 20 次，打印每次的值。
判据：
  * 值应随电机转动变化；若恒为 0x000F156F(988527) 说明目标 halted/未运行；
  * 若 Keil 读 0x20000140 = 5030 而这里不是，说明 OpenOCD 探针/接线问题。
"""
from __future__ import annotations
import os, sys, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import ocd

ADDRS = [
    (0x20000140, "motor.rpm"),
    (0x20000144, "motor.direction"),
    (0x20000108, "motor.Z_count"),
    (0x20000014, "count"),
    (0xE000ED00, "CPUID"),
]

def main():
    serial = "9CF28F062290"        # WCH-Link（SPEED 当前绑定）
    iface = os.path.join(ROOT, "tools", "openocd", "share", "openocd",
                         "scripts", "interface", "cmsis-dap.cfg")
    target = os.path.join(ROOT, "tools", "openocd-cfg", "target", "n32g003.cfg")
    paths = ocd.OcdPaths(os.path.join(ROOT, "tools", "openocd", "bin", "openocd.exe"),
                         os.path.join(ROOT, "tools", "openocd", "share", "openocd", "scripts"),
                         iface, target)
    print("启动 OpenOCD: serial=%s" % serial)
    proc = ocd.OcdProcess(paths, serial=serial)
    client = proc.start(timeout=20, require_cpuid=True)
    print("已连接，开始读取（每 0.2s 一次，共 20 次）\n")
    print("%-6s %-12s %-12s %-12s %-12s %-12s" %
          ("#", "motor.rpm", "direction", "Z_count", "count", "CPUID"))
    try:
        for i in range(20):
            vals = []
            for addr, _ in ADDRS:
                try:
                    vals.append(client.read_words(addr, 1)[0])
                except Exception as e:
                    vals.append(None)
            rpm = vals[0]
            print("%-6d %-12s %-12s %-12s %-12s %-12s" % (
                i + 1,
                ("%d (0x%x)" % (rpm, rpm)) if rpm is not None else "ERR",
                hex(vals[1]) if vals[1] is not None else "ERR",
                str(vals[2]) if vals[2] is not None else "ERR",
                str(vals[3]) if vals[3] is not None else "ERR",
                hex(vals[4]) if vals[4] is not None else "ERR",
            ))
            time.sleep(0.2)
    finally:
        try:
            client.command("resume")
        except Exception:
            pass
        proc.stop()
    print("\n完成。")

if __name__ == "__main__":
    main()
