#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""局部 /api/config 不能清空其它输入源的采样集。"""
import unittest
from types import SimpleNamespace

import scope_server


def _sig(sid, name, addr):
    return scope_server.Signal({"id": name, "addr": addr, "size": 4,
                                "source": sid, "key": sid + "::" + name})


class ApplyConfigMultiSourceTest(unittest.TestCase):
    def setUp(self):
        self.s1 = _sig("m1", "T1.a", 0x20000000)
        self.s2 = _sig("m2", "T2.b", 0x20000004)
        self.applied = []

        def apply(signals, rate, persist=True):
            self.applied.append([s.key for s in signals])

        def inst(sid, sigs):
            return SimpleNamespace(
                id=sid, signals=list(sigs), rate=20.0, connected=True,
                backend=None, worker=None, status=lambda: {"id": sid})

        self.mgr = SimpleNamespace(
            sources={"m1": inst("m1", [self.s1]), "m2": inst("m2", [self.s2])},
            fusion_rate=20.0, primary_id="m1",
            app=SimpleNamespace(add_log=lambda *a, **k: None, record_cache=None,
                                profile={}),
            _fusion_rate=lambda: 20.0,
            _flat_signals=lambda: [self.s1, self.s2],
            _apply_signals=apply,
            _last_apply_sig=None,
        )

    def test_partial_payload_keeps_other_sources(self):
        # 只带 m1 的旧 localStorage / 另一个标签页
        scope_server.SourceManager.apply_config(self.mgr, {
            "signals": [self.s1.to_dict()],
            "fusion_rate": 20,
        })
        self.assertEqual([s.key for s in self.mgr.sources["m1"].signals], ["m1::T1.a"])
        self.assertEqual([s.key for s in self.mgr.sources["m2"].signals], ["m2::T2.b"])
        # 实际下发的采样集包含两个源
        self.assertEqual(self.applied[-1], ["m1::T1.a", "m2::T2.b"])

    def test_unknown_source_rows_are_ignored(self):
        # 旧页面还带着已经删除的源：不能 500，现有源照常更新。
        payload = {"signals": [self.s1.to_dict(),
                               {"id": "old.x", "addr": 0x20000008,
                                "source": "gone", "key": "gone::old.x"}],
                   "fusion_rate": 20}
        scope_server.SourceManager.apply_config(self.mgr, payload)
        self.assertEqual([s.key for s in self.mgr.sources["m1"].signals], ["m1::T1.a"])
        self.assertEqual([s.key for s in self.mgr.sources["m2"].signals], ["m2::T2.b"])
        self.assertEqual(self.applied[-1], ["m1::T1.a", "m2::T2.b"])

    def test_empty_payload_does_not_clear_by_default(self):
        # 新开空白页面/旧 localStorage 推空 signals：不能把后台正在采的通道清掉。
        res = scope_server.SourceManager.apply_config(self.mgr, {"signals": []})
        self.assertTrue(res.get("empty_ignored"))
        self.assertEqual([s.key for s in self.mgr.sources["m1"].signals], ["m1::T1.a"])
        self.assertEqual([s.key for s in self.mgr.sources["m2"].signals], ["m2::T2.b"])
        self.assertEqual(self.applied, [])

    def test_empty_payload_clears_only_when_explicit(self):
        scope_server.SourceManager.apply_config(
            self.mgr, {"signals": [], "allow_empty": True})
        self.assertEqual([s.key for s in self.mgr.sources["m1"].signals], ["m1::T1.a"])
        self.assertEqual(self.applied[-1], [])


if __name__ == "__main__":
    unittest.main()
