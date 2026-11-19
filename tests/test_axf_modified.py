#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AXF 修改检测：连接前提示“更新符号 / 忽略”。"""
import json
import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace

import profiles
import scope_server


class AxfModifiedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ms-axf-mod-")
        self.root = os.path.join(self.tmp, "profiles")
        os.makedirs(self.root, exist_ok=True)
        self.axf = os.path.join(self.tmp, "fw.axf")
        with open(self.axf, "wb") as f:
            f.write(b"AXF" * 100)
        self.mtime = int(os.path.getmtime(self.axf))
        self.size = os.path.getsize(self.axf)
        profiles.write_profile({
            "id": "T1", "name": "T1", "mcu": "T1", "arch": "cw32",
            "source": {"axf": self.axf},
        }, self.root)
        with open(profiles.signals_path("T1", self.root), "w", encoding="utf-8") as f:
            json.dump({"meta": {"axf_mtime": self.mtime, "axf_size": self.size},
                       "variables": [], "peripherals": []}, f)
        self.app = SimpleNamespace(
            profile={"id": "T1"}, profiles_root=self.root,
            catalog={"meta": {"axf_mtime": self.mtime, "axf_size": self.size}},
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def info(self):
        return scope_server.App.catalog_source_info(self.app, {"profile": "T1"})

    def test_unchanged(self):
        out = self.info()
        self.assertTrue(out["ok"])
        self.assertFalse(out["modified"])
        self.assertEqual(out["axf_mtime"], self.mtime)
        self.assertEqual(out["current_size"], self.size)

    def test_mtime_newer(self):
        os.utime(self.axf, (self.mtime + 10, self.mtime + 10))
        out = self.info()
        self.assertTrue(out["modified"])
        self.assertEqual(out["modified_reason"], "mtime")

    def test_size_changed(self):
        with open(self.axf, "ab") as f:
            f.write(b"x")
        out = self.info()
        self.assertTrue(out["modified"])
        self.assertEqual(out["modified_reason"], "size")

    def test_missing_axf_not_modified(self):
        os.remove(self.axf)
        out = self.info()
        self.assertFalse(out["modified"])
        self.assertFalse(out["exists"]["axf"])


if __name__ == "__main__":
    unittest.main()
