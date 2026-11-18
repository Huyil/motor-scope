#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机型 config 不应保存别的源的通道（N32G003 里的 [SPEED] rpm 回归）."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import scope_server  # noqa: E402


class _Inst:
    def __init__(self, sid, profile_id):
        self.id = sid
        self.profile_id = profile_id
        self.profile = {"id": profile_id}


class ProfileConfigFilterTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ms-pcfg-filter-")
        self.app = SimpleNamespace(
            profile={"id": "N32G003"},
            profiles_root=self.root,
            manager=SimpleNamespace(sources={
                "n32g003": _Inst("n32g003", "N32G003"),
                "speed": _Inst("speed", "SPEED"),
                "ch906a": _Inst("ch906a", "CH906A"),
            }),
            add_log=lambda *a, **k: None,
        )

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_drops_rows_from_other_profiles(self):
        cfg = {"machine": "N32G003", "rows": [
            {"id": "n32g003::motor.rpm", "addr": 1},
            {"id": "speed::motor.rpm", "addr": 2},
            {"id": "ch906a::CH906A.voltage", "addr": 3},
            {"id": "default::legacy", "addr": 4},
            {"id": "gone::x", "addr": 5},
            {"id": "bare", "addr": 6},
        ]}
        out = scope_server.App._filter_machine_config(self.app, cfg, "N32G003")
        ids = [r["id"] for r in out["rows"]]
        self.assertEqual(ids, ["n32g003::motor.rpm", "n32g003::legacy", "bare"])

    def test_save_writes_filtered_config(self):
        cfg = {"machine": "N32G003", "rows": [
            {"id": "n32g003::motor.rpm", "addr": 1},
            {"id": "speed::motor.rpm", "addr": 2},
        ], "virtuals": [
            {"id": "avg", "sourceIds": ["speed::motor.rpm"]},
            {"id": "avg2", "sourceIds": ["n32g003::motor.rpm"]},
        ]}
        res = scope_server.App.save_profile_config(
            self.app, {"config": cfg}, manual=False)
        self.assertTrue(res["ok"])
        path = os.path.join(self.root, "N32G003", "config.json")
        with open(path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)["config"]
        self.assertEqual([r["id"] for r in saved["rows"]], ["n32g003::motor.rpm"])
        self.assertEqual([v["id"] for v in saved["virtuals"]], ["avg2"])

    def test_no_manager_leaves_config_untouched(self):
        app = SimpleNamespace(profile={"id": "N32G003"}, profiles_root=self.root)
        cfg = {"rows": [{"id": "speed::motor.rpm"}]}
        self.assertIs(scope_server.App._filter_machine_config(app, cfg, "N32G003"), cfg)

    def test_signals_shape_is_filtered_too(self):
        cfg = {"machine": "N32G003", "signals": [
            {"key": "n32g003::a", "source": "n32g003"},
            {"key": "speed::b", "source": "speed"},
        ]}
        out = scope_server.App._filter_machine_config(self.app, cfg, "N32G003")
        self.assertEqual([s["key"] for s in out["signals"]], ["n32g003::a"])
        self.assertNotIn("rows", out)


    def test_default_prefix_migrates_to_bound_source(self):
        cfg = {"machine": "N32G003", "rows": [
            {"id": "default::lcd.page", "addr": 1},
        ], "virtuals": [
            {"id": "avg", "sourceIds": ["default::lcd.page"]},
        ]}
        out = scope_server.App._filter_machine_config(self.app, cfg, "N32G003")
        self.assertEqual(out["rows"][0]["id"], "n32g003::lcd.page")
        self.assertEqual(out["rows"][0]["source"], "n32g003")
        self.assertEqual(out["virtuals"][0]["sourceIds"], ["n32g003::lcd.page"])

    def test_default_prefix_kept_when_no_source_bound(self):
        app = SimpleNamespace(
            profile={"id": "N32G003"}, profiles_root=self.root,
            manager=SimpleNamespace(sources={"speed": _Inst("speed", "SPEED")}),
            add_log=lambda *a, **k: None,
        )
        cfg = {"rows": [{"id": "default::lcd.page", "addr": 1}]}
        out = scope_server.App._filter_machine_config(app, cfg, "N32G003")
        self.assertIs(out, cfg)


if __name__ == "__main__":
    unittest.main()
