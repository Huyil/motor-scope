#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试公共工具：把服务端会读写真实数据的位置全部隔离到临时目录。

线上踩过的坑：
  1. 测试构造 ``App`` 时没隔离 ``WORKSPACE_PATH``，跑一次测试就把用户
     ``runtime/workspace.json`` 里选好的通道改写成“符号表最前面几个变量”；
  2. 用例直接写 ``profiles/<机型>/config.json``、``sampler.json``。

所以测试一律用**临时沙箱**：workspace 一个临时文件，profiles 是真实目录的
一次性模板拷贝，写坏也只坏在临时目录里。要造新通道/机型就在沙箱里造，不要
碰用户现有数据。
"""
from __future__ import annotations

import os
import shutil
import tempfile

_TEMPLATE: str = ""


def _template() -> str:
    """真实 profiles/ 的只读模板（会话内只拷一次）。"""
    global _TEMPLATE
    if _TEMPLATE and os.path.isdir(_TEMPLATE):
        return _TEMPLATE
    import scope_server
    src = os.path.join(scope_server.HERE, "profiles")
    base = tempfile.mkdtemp(prefix="ms-test-template-")
    dst = os.path.join(base, "profiles")
    if os.path.isdir(src):
        shutil.copytree(src, dst)
    else:
        os.makedirs(dst)
    _TEMPLATE = dst
    return _TEMPLATE


def isolate_runtime(prefix: str = "ms-test-", profiles: bool = True):
    """把 workspace / profiles 指到临时沙箱；返回 restore() 给 tearDown 调用。

    ``profiles=True`` 时给出真实目录的**拷贝**（机型 id 仍旧可用，但写入只落在
    沙箱里）；``profiles=False`` 时给一个空目录——需要验证“全新安装”的用例用。
    """
    import scope_server

    tmp = tempfile.mkdtemp(prefix=prefix)
    prof = os.path.join(tmp, "profiles")
    if profiles:
        shutil.copytree(_template(), prof)
    else:
        os.makedirs(prof)
    old_ws = scope_server.WORKSPACE_PATH
    old_profiles = scope_server.PROFILES_DIR
    scope_server.WORKSPACE_PATH = os.path.join(tmp, "workspace.json")
    scope_server.PROFILES_DIR = prof

    def restore() -> None:
        scope_server.WORKSPACE_PATH = old_ws
        scope_server.PROFILES_DIR = old_profiles
        shutil.rmtree(tmp, ignore_errors=True)

    return restore


def fingerprint(path: str, limit: int = 2000) -> dict:
    """目录/文件的轻量指纹：用来断言“测试没动真实数据”。"""
    out = {}
    if os.path.isfile(path):
        st = os.stat(path)
        out[path] = (st.st_size, int(st.st_mtime))
        return out
    count = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out[full] = (st.st_size, int(st.st_mtime))
            count += 1
            if count >= limit:
                return out
    return out


def make_profile(root: str, pid: str = "TESTMCU", *,
                 variables=("sig.a", "sig.b", "sig.c", "sig.d"),
                 mcu: str = "TESTMCU", arch: str = "cw32",
                 defaults=None, base_addr: int = 0x20000000) -> str:
    """在沙箱 profiles/ 里造一个**假机型**，测试不要依赖真实机型。

    返回 pid。变量按给定顺序落在 base_addr，每个 4 字节；``defaults`` 缺省
    取前 2 个变量（对应“默认采样集”的语义）。
    """
    import scope_server

    prof_root = root
    os.makedirs(os.path.join(prof_root, pid), exist_ok=True)
    cat = {
        "meta": {"mcu": mcu, "profile": pid, "variable_count": len(variables),
                 "peripheral_count": 0},
        "variables": [
            {"name": name, "addr": base_addr + i * 4, "size": 4, "signed": False,
             "type": "uint32_t", "bit": None, "float": False,
             "group": name.split(".")[0]}
            for i, name in enumerate(variables)
        ],
        "peripherals": [],
        "defaults": list(defaults if defaults is not None else variables[:2]),
        "stall": {"current": "", "threshold": ""},
    }
    import json
    with open(os.path.join(prof_root, pid, "signals.json"), "w", encoding="utf-8") as f:
        json.dump(cat, f, ensure_ascii=False)
    meta = {
        "id": pid, "name": pid, "mcu": mcu, "arch": arch, "core": "",
        "note": "测试假机型", "ram": [0x20000000, 0x20001000],
        "target": "", "interface": "", "source": {},
        "defaults": cat["defaults"], "flash": {}, "stall": {},
    }
    import profiles
    profiles.write_profile(meta, prof_root)
    return pid
