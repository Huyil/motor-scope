#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机型配置 <-> 录制会话绑定：``/api/profiles/config`` 保存的那套配置要落进
当前录制会话的 meta（重启后打开历史会话能原样还原当时的固定波形）。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import profiles
import scope_server
from record_cache import RecordCache

SIGS = [
    {"id": "T1.a", "name": "T1.a", "unit": "V", "scale": 1.0, "offset": 0.0},
    {"id": "T1.b", "name": "T1.b", "unit": "A", "scale": 2.0, "offset": 1.0},
]


class SessionConfigBindingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ms-session-cfg-")
        self.root = os.path.join(self.tmp, "profiles")
        os.makedirs(self.root, exist_ok=True)
        profiles.write_profile({"id": "T1", "name": "T1", "mcu": "T1",
                                "arch": "cw32", "source": {}}, self.root)
        self.cache = RecordCache(os.path.join(self.tmp, "cache"), block_points=10,
                                 keep_sessions=8)
        self.app = SimpleNamespace(
            profile={"id": "T1"}, profiles_root=self.root,
            record_cache=self.cache, add_log=lambda _m: None,
            save_sampler_config=lambda *a, **k: None,
        )

    def tearDown(self) -> None:
        try:
            self.cache.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_session(self, n: int = 20) -> str:
        self.cache.configure(SIGS, machine="T1")
        for i in range(n):
            self.cache.append(1000.0 + i * 10.0, [i, i * 2])
        self.assertTrue(self.cache.flush(2.0))
        self.assertTrue(self.cache.finish())
        return str(self.cache.info()["session"])

    def test_save_profile_config_binds_snapshot(self) -> None:
        self.cache.configure(SIGS, machine="T1")
        for i in range(20):
            self.cache.append(1000.0 + i * 10.0, [i, i * 2])
        self.assertTrue(self.cache.flush(2.0))
        cfg = {"machine": "T1", "rows": [{"id": "T1.a", "color": "#123456"}],
               "rate": 20, "windowSec": 30}
        out = scope_server.App.save_profile_config(self.app, {"config": cfg})
        self.assertTrue(out["ok"])
        win = self.cache.window(0, 10 ** 9)
        self.assertEqual(win["config"]["rate"], 20)
        self.assertEqual(win["config"]["rows"][0]["color"], "#123456")
        self.assertEqual(win["machine"], "T1")
        # 落盘的 config.json 也要有（老接口语义没变）
        saved = profiles.read_config("T1", self.root)
        self.assertEqual(saved["config"]["rate"], 20)

    def test_apply_config_fallback_only_when_empty(self) -> None:
        sig = scope_server.Signal({"id": "T1.a", "addr": 0x20000000, "size": 4,
                                   "source": "m1", "key": "m1::T1.a"})
        inst = SimpleNamespace(id="m1", signals=[sig], rate=20.0, connected=False,
                               backend=None, status=lambda: {})
        mgr = SimpleNamespace(
            sources={"m1": inst}, fusion_rate=20.0, primary_id="m1",
            app=self.app,
            _fusion_rate=lambda: 20.0,
            _flat_signals=lambda: [sig],
            _apply_signals=lambda *a, **k: None,
            _last_apply_sig=None,
        )
        self.app.profile = {"id": "T1"}
        # 先绑定一次 config，apply_config 不应覆盖它
        self.cache.configure(SIGS, machine="T1")
        for i in range(20):
            self.cache.append(1000.0 + i * 10.0, [i, i * 2])
        self.assertTrue(self.cache.flush(2.0))
        scope_server.SourceManager.apply_config(mgr, {"signals": []})
        self.assertFalse((self.cache.window(0, 10 ** 9).get("config") or {}).get("signals"))
        # 手动绑定一次快照后，兜底不再覆盖
        self.cache.set_config({"rows": [{"id": "T1.a"}], "rate": 20})
        scope_server.SourceManager.apply_config(mgr, {"signals": []})
        self.assertTrue(self.cache.window(0, 10 ** 9)["config"]["rows"])


if __name__ == "__main__":
    unittest.main()
