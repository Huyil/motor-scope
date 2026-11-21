#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""烧录计划：Keil UV4 命令 / AXF 修改检测（不执行真实烧录）。"""
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import scope_server


class FlashPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ms-flash-")
        self.root = os.path.join(self.tmp, "profiles")
        os.makedirs(os.path.join(self.root, "DR2108"))
        self.uv4 = os.path.join(self.tmp, "UV4.exe")
        with open(self.uv4, "wb") as f:
            f.write(b"MZ")
        self.project = os.path.join(self.tmp, "LA24020.uvprojx")
        with open(self.project, "w", encoding="utf-8") as f:
            f.write("<Targets><Target><TargetName>N32G003</TargetName>"
                    "<Device>N32G003F5</Device></Target></Targets>")
        self.axf = os.path.join(self.tmp, "LA24020.axf")
        with open(self.axf, "wb") as f:
            f.write(b"AXF" * 10)
        self.mgr = scope_server.SourceManager.__new__(scope_server.SourceManager)
        self.mgr.app = SimpleNamespace(project=self.tmp, openocd_override=None,
                                       profiles_root=self.root,
                                       add_log=lambda *a, **k: None)
        self.inst = SimpleNamespace(
            id="dr2108", label="DR2108", profile_id="DR2108", connection={},
            profile={"id": "DR2108", "source": {"axf": self.axf}})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_keil_flash_command(self):
        plan = self.mgr._flash_plan(
            self.inst, self.axf, self.axf, "keil", {},
            {"uv4": self.uv4, "project": self.project, "target": ""})
        self.assertEqual(plan["tool"], "keil")
        self.assertEqual(plan["target"], "N32G003")
        self.assertEqual(plan["cmd"][0], self.uv4)
        self.assertIn("-f", plan["cmd"])
        self.assertIn("-j0", plan["cmd"])
        self.assertIn(self.project, plan["cmd"])
        self.assertTrue(plan["log"].endswith(".log"))

    def test_update_flash_config_writes_profile(self):
        prof = {"id": "DR2108", "name": "DR2108",
                "source": {"axf": self.axf}, "flash": {"tool": "keil"}}
        with open(os.path.join(self.root, "DR2108", "profile.json"), "w",
                  encoding="utf-8") as f:
            json.dump(prof, f)
        self.mgr.sources = {"dr2108": self.inst}
        self.mgr.primary_id = "dr2108"
        self.mgr.workspace_path = os.path.join(self.tmp, "workspace.json")
        self.mgr.fusion_rate = 20.0
        out = self.mgr.update_flash_config("dr2108", {
            "project": self.project, "artifact": "foo", "target": "N32G003"})
        self.assertTrue(out["ok"])
        self.assertIn("Objects", out["axf"])
        self.assertTrue(out["axf"].endswith("foo.axf"))
        saved = json.load(open(os.path.join(self.root, "DR2108", "profile.json"),
                              encoding="utf-8"))
        self.assertEqual(saved["flash"]["project"], self.project)
        self.assertEqual(saved["flash"]["artifact"], "foo.axf")
        self.assertEqual(saved["source"]["axf"], out["axf"])

    def test_build_command_and_result(self):
        plan = self.mgr._flash_plan(
            self.inst, self.axf, self.axf, "keil", {},
            {"uv4": self.uv4, "project": self.project, "target": ""})
        b = self.mgr._build_plan(plan)
        self.assertIn("-b", b["cmd"])
        self.assertNotIn("-f", b["cmd"])
        self.assertIn(self.project, b["cmd"])
        self.assertTrue(self.mgr._build_ok(0, "Program Size: Code=1234 RO-data=56"))
        # 工程已最新：没有 Program Size，只有 0 Error(s) + Build Time Elapsed
        up_to_date = ('*** Using Compiler \'V5.06 update 7 (build 960)\', folder: \'C:\\Keil_v5\\ARM\\AC5\\Bin\'\n'
                      "Build target 'N32G003'\n"
                      '".\\Objects\\LA24020.axf" - 0 Error(s), 0 Warning(s).\n'
                      'Build Time Elapsed:  00:00:00')
        self.assertTrue(self.mgr._build_ok(0, up_to_date))
        self.assertFalse(self.mgr._build_ok(0, '".\\Objects\\LA24020.axf" - 1 Error(s), 0 Warning(s).'))
        self.assertFalse(self.mgr._build_ok(0, "Target not created"))
        self.assertFalse(self.mgr._build_ok(0, "ERROR L6218E: Undefined symbol"))
        self.assertFalse(self.mgr._build_ok(2, "Program Size: Code=1"))
        self.assertFalse(self.mgr._build_ok(0, "Build target 'N32G003' failed"))

    def test_axf_modified_detection(self):
        meta = {"meta": {"axf_mtime": int(os.path.getmtime(self.axf)) - 100,
                         "axf_size": os.path.getsize(self.axf)}}
        with open(os.path.join(self.root, "DR2108", "signals.json"), "w",
                  encoding="utf-8") as f:
            json.dump(meta, f)
        info = self.mgr._axf_modified("DR2108", self.axf)
        self.assertTrue(info["modified"])
        self.assertEqual(info["reason"], "mtime")

        meta["meta"]["axf_mtime"] = int(os.path.getmtime(self.axf))
        with open(os.path.join(self.root, "DR2108", "signals.json"), "w",
                  encoding="utf-8") as f:
            json.dump(meta, f)
        info = self.mgr._axf_modified("DR2108", self.axf)
        self.assertFalse(info["modified"])

    def test_axf_modified_size_change(self):
        meta = {"meta": {"axf_mtime": int(os.path.getmtime(self.axf)),
                         "axf_size": os.path.getsize(self.axf) - 1}}
        with open(os.path.join(self.root, "DR2108", "signals.json"), "w",
                  encoding="utf-8") as f:
            json.dump(meta, f)
        info = self.mgr._axf_modified("DR2108", self.axf)
        self.assertTrue(info["modified"])
        self.assertEqual(info["reason"], "size")


if __name__ == "__main__":
    unittest.main()
