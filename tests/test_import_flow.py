#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导入链路集成测试：新建机型 / 更新寄存器表 / 复制机型。

需要仓库 imports/ 里有真实的 AXF + SVD（用户私有数据，通常被 gitignore）；
没有时整组跳过，不影响常规单测。
"""
from __future__ import annotations

import os
import sys
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import profiles
import scope_server
from scope_server import App, Signal
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import isolate_runtime  # noqa: E402


HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
AXF = os.path.join(PROJECT_ROOT, "imports", "20261110_110620_570200_LA24020.axf")
SVD = os.path.join(PROJECT_ROOT, "imports", "20261110_110624_432000_N32G003.svd")

HAVE_FIXTURES = os.path.isfile(AXF) and os.path.isfile(SVD)


@unittest.skipUnless(HAVE_FIXTURES, "imports/ 里没有 N32G003 AXF/SVD 测试素材")
class ImportFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="msimport-")
        args = SimpleNamespace(
            project=PROJECT_ROOT, axf="", header="",
            signals=os.path.join(self.root, "signals.json"),
            openocd="", iface="", target="", verbose=False, rate=100.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        self._restore_runtime = isolate_runtime()
        self.app = App(args)
        # 把运行期状态全部切到临时目录，避免写真实 profiles/
        self.app.profiles_root = os.path.join(self.root, "profiles")
        profiles.ensure(root=self.app.profiles_root)
        self.app.profile = None
        self.app.catalog = {}
        self.app.signals_path = os.path.join(self.root, "signals.json")
        self.app.import_dir = os.path.join(self.root, "imports")
        with open(AXF, "rb") as f:
            self.axf = f.read()
        with open(SVD, "rb") as f:
            self.svd = f.read()

    def tearDown(self) -> None:
        try:
            self.app.source = None
        except Exception:
            pass
        self._restore_runtime()
        shutil.rmtree(self.root, ignore_errors=True)

    def _profile(self, pid: str):
        return profiles.read_profile(pid, self.app.profiles_root)

    def test_new_then_update_and_copy(self) -> None:
        res = self.app.import_catalog(
            self.axf, "LA24020.axf",
            table_bytes=self.svd, table_name="N32G003.svd",
            target="new", profile_name="N32G003",
        )
        self.assertTrue(res.get("created"))
        self.assertEqual(res["counts"]["variables"], 293)
        self.assertEqual(res["counts"]["peripherals"], 19)
        # 如果固件里有 float 变量，生成器必须带 float 标记（fixture 不一定有）
        for v in res["catalog"]["variables"]:
            if str(v.get("type") or "").strip().lower() == "float":
                self.assertTrue(v.get("float"), "float 变量必须带 float 标记")
        self.assertEqual(profiles.load_index(self.app.profiles_root)["active"], "N32G003")
        meta = self._profile("N32G003")
        self.assertTrue(os.path.isfile(profiles.signals_path("N32G003", self.app.profiles_root)))
        self.assertEqual(meta["mcu"], "N32G003")
        self.assertTrue(meta["source"]["svd"].endswith("_N32G003.svd"))
        self.assertFalse(meta["source"]["header"])

        # 只导入 SVD：只替换寄存器表，并把来源写回 profile
        res2 = self.app.import_catalog(
            None, "", table_bytes=self.svd, table_name="N32G003.svd", target="update")
        self.assertFalse(res2.get("created"))
        self.assertEqual(res2["counts"]["peripherals"], 19)
        meta2 = self._profile("N32G003")
        self.assertTrue(meta2["source"]["svd"].endswith("_N32G003.svd"))
        self.assertEqual(res2["catalog"]["meta"]["register_source"], "svd")

        # 只导入 AXF：变量重建，但寄存器表沿用已保存的 SVD
        res3 = self.app.import_catalog(self.axf, "LA24020.axf", target="update")
        self.assertEqual(res3["counts"]["variables"], 293)
        self.assertEqual(res3["counts"]["peripherals"], 19)

        # 复制当前机型：符号表/元数据一起复制
        res4 = self.app.create_profile({"name": "N32G003 copy"})
        self.assertTrue(res4.get("created"))
        self.assertEqual(res4["counts"]["variables"], 293)
        self.assertEqual(profiles.load_index(self.app.profiles_root)["active"], "N32G003_copy")
        self.assertTrue(os.path.isfile(
            profiles.signals_path("N32G003_copy", self.app.profiles_root)))

    def test_same_axf_does_not_create_duplicate_profile_or_file(self) -> None:
        # 现场：同一份 AXF 每次新增都再存一份（时间戳不同）并建出 xxx-2 机型
        self.app.import_catalog(
            self.axf, "LA24020.axf", target="new", profile_name="dup", activate=False)
        n_prof = len(profiles.list_profiles(self.app.profiles_root))
        n_files = len(os.listdir(self.app.import_dir))
        hit = self.app._find_profile_by_axf_bytes(self.axf)
        self.assertIsNotNone(hit, "按内容应能找到已指向这份 AXF 的机型")
        self.assertEqual(self.app._find_profile_by_axf_bytes(b"\x7fELF-other"), None)

        # 再导一次同样内容：不应新建机型
        self.app.import_catalog(
            self.axf, "LA24020.axf", target="new", profile_name="dup again",
            activate=False)
        self.assertEqual(len(profiles.list_profiles(self.app.profiles_root)), n_prof,
                         "同一份 AXF 不能建出第二个机型")
        self.assertEqual(len(os.listdir(self.app.import_dir)), n_files,
                         "同一份 AXF 不能重复落盘")

    def test_axf_override_on_non_active_machine(self) -> None:
        # “AXF 覆盖”必须能作用于任意机型（不只是当前激活的）
        self.app.import_catalog(
            self.axf, "LA24020.axf", target="new", profile_name="OVR", activate=False)
        before_active = profiles.get_active(self.app.profiles_root)
        old_meta = profiles.read_profile("OVR", self.app.profiles_root)
        old_axf = (old_meta.get("source") or {}).get("axf")
        res = self.app.update_catalog_source({"profile": "OVR", "axf": AXF})
        self.assertTrue(res["ok"])
        self.assertEqual(res["profile"]["id"], "OVR")
        new_meta = profiles.read_profile("OVR", self.app.profiles_root)
        self.assertEqual((new_meta.get("source") or {}).get("axf"), AXF)
        self.assertNotEqual((new_meta.get("source") or {}).get("axf"), old_axf)
        self.assertEqual(profiles.get_active(self.app.profiles_root), before_active,
                         "覆盖非激活机型不能改变当前机型")
        self.assertEqual(res["counts"]["variables"], 293)

    def test_update_axf_by_local_path(self) -> None:
        # 先建一个 N32G003 机型（导入会复制到临时 imports/）
        self.app.import_catalog(
            self.axf, "LA24020.axf",
            table_bytes=self.svd, table_name="N32G003.svd",
            target="new", profile_name="N32G003",
        )
        # 先用新符号表里真实存在的变量配置采样通道，更新 AXF 后应能按 id 恢复
        var = self.app.catalog["variables"][0]
        sig = Signal({"id": var["name"], "name": var["name"],
                      "addr": var["addr"], "size": var.get("size", 2)})
        self.app.sampler.set_signals([sig], 100.0)

        # 再用本机路径把 AXF 指回原始工程文件并重建
        res = self.app.update_catalog_source({"axf": AXF})
        self.assertTrue(res["ok"])
        self.assertIn("axf", res["changed"])
        self.assertEqual(res["profile"]["id"], "N32G003")
        self.assertEqual(res["profile"]["source_axf"], AXF)
        self.assertTrue(res["profile"]["source_axf_exists"])
        self.assertEqual(res["counts"]["variables"], 293)
        self.assertEqual(res["counts"]["peripherals"], 19)
        self.assertIn(var["name"], res["restored_signals"])
        meta = profiles.read_profile("N32G003", self.app.profiles_root)
        self.assertEqual(meta["source"]["axf"], AXF)
        self.assertEqual(meta["counts"]["variables"], 293)
        info = self.app.catalog_source_info({"profile": "N32G003"})
        self.assertTrue(info["exists"]["axf"])
        self.assertTrue(info["exists"]["svd"])

        # 路径不存在：必须报错且不改 profile
        with self.assertRaises(RuntimeError):
            self.app.update_catalog_source({"axf": os.path.join(self.root, "nope.axf")})
        self.assertEqual(
            profiles.read_profile("N32G003", self.app.profiles_root)["source"]["axf"],
            AXF)

    def test_register_table_apply_keeps_axf_variables(self) -> None:
        created = self.app.import_catalog(
            self.axf, "LA24020.axf", table_bytes=self.svd,
            table_name="N32G003.svd", target="new",
            profile_name="TBL-A", activate=True)
        pid = created["profile"]["id"]
        before = [v["name"] for v in
                  (profiles.load_catalog(pid, self.app.profiles_root) or {}).get("variables") or []]
        out = self.app.apply_register_table({"profile": pid, "path": SVD})
        self.assertTrue(out["ok"])
        after = [v["name"] for v in
                 (profiles.load_catalog(pid, self.app.profiles_root) or {}).get("variables") or []]
        self.assertEqual(before, after, "换寄存器表不能改 AXF 变量")
        self.assertGreater(out["counts"]["peripherals"], 0)

    def test_register_table_rolls_back_when_axf_missing(self) -> None:
        created = self.app.import_catalog(
            self.axf, "LA24020.axf", table_bytes=self.svd,
            table_name="N32G003.svd", target="new",
            profile_name="TBL-B", activate=True)
        pid = created["profile"]["id"]
        meta = profiles.read_profile(pid, self.app.profiles_root)
        meta["source"]["axf"] = "/nonexistent/missing.axf"
        profiles.write_profile(meta, self.app.profiles_root)
        old_src = dict(meta.get("source") or {})
        with self.assertRaises(RuntimeError):
            self.app.apply_register_table({"profile": pid, "path": SVD})
        after = profiles.read_profile(pid, self.app.profiles_root)
        self.assertEqual(dict(after.get("source") or {}), old_src,
                         "失败必须回滚，不能把原配置清空")

    def test_svd_only_import_keeps_axf_variables(self) -> None:
        # 寄存器表（SVD/JSON）是独立配置：只换外设表，AXF 变量与地址不变
        first = self.app.import_catalog(
            self.axf, "LA24020.axf", table_bytes=self.svd, table_name="N32G003.svd",
            target="new", profile_name="SVDSEP", activate=False)
        import profiles as _profiles
        _profiles.set_active("SVDSEP", self.app.profiles_root)
        self.app._apply_profile_meta(_profiles.read_profile("SVDSEP", self.app.profiles_root))
        before_vars = first["catalog"]["variables"]
        before_axf = (_profiles.read_profile("SVDSEP", self.app.profiles_root)
                      .get("source") or {}).get("axf")
        res = self.app.import_catalog(
            None, "", table_bytes=self.svd, table_name="N32G003.svd", target="update")
        self.assertTrue(res["ok"])
        cat = _profiles.load_catalog("SVDSEP", self.app.profiles_root) or {}
        self.assertEqual(len(cat.get("variables") or []), len(before_vars),
                         "只导 SVD 不能改变 AXF 变量")
        self.assertGreater(len(cat.get("peripherals") or []), 0, "SVD 应补上外设")
        meta = _profiles.read_profile("SVDSEP", self.app.profiles_root)
        self.assertEqual((meta.get("source") or {}).get("axf"), before_axf)
        self.assertTrue((meta.get("source") or {}).get("svd"))

    def test_update_svd_by_local_path(self) -> None:
        self.app.import_catalog(
            self.axf, "LA24020.axf",
            table_bytes=self.svd, table_name="N32G003.svd",
            target="new", profile_name="N32G003",
        )
        res = self.app.update_catalog_source({"svd": SVD})
        self.assertTrue(res["ok"])
        self.assertEqual(res["counts"]["peripherals"], 19)
        meta = profiles.read_profile("N32G003", self.app.profiles_root)
        self.assertEqual(meta["source"]["svd"], SVD)
        self.assertEqual(meta["source"]["header"], "")


if __name__ == "__main__":
    unittest.main()
