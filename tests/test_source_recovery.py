#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采样链路故障后的逐源恢复：离线/留空/退避重连，不伪造数据。

现场故障：CMSIS-DAP 传输错乱时 OpenOCD 一边回显错误一边给出错位数据，
旧实现把坏值当采样、把旧值当新点，并且永远不重建会话。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ocd  # noqa: E402
import scope_server  # noqa: E402

from support import isolate_runtime  # noqa: E402


class _StubClient:
    """够用的 TclClient 替身：只实现 AttachedSource 用到的方法。"""

    host = "127.0.0.1"
    port = 6666

    def __init__(self, error=None, value=5):
        self.error = error
        self.value = value
        self.connected = True
        self.closed = False

    def read_regions(self, regions):
        if self.error:
            raise self.error
        return [self.value for _ in regions]

    def read_words(self, addr, count):
        if self.error:
            raise self.error
        return [self.value] * count

    def write_mem(self, addr, size, value):
        if self.error:
            raise self.error

    def close(self):
        self.connected = False
        self.closed = True


class SourceRecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ms-recover-")
        self._restore_runtime = isolate_runtime(prefix="ms-recover-rt-", profiles=False)
        args = SimpleNamespace(
            project=PROJECT_ROOT, axf="", header="",
            signals=os.path.join(PROJECT_ROOT, "signals.json"),
            openocd="", iface="", target="", verbose=False, rate=50.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        )
        self.app = scope_server.App(args)
        self.app.source = None
        self.app.save_sampler_config = lambda *a, **k: None
        self.app.manager._save_legacy_primary = lambda: None

    def tearDown(self) -> None:
        try:
            self.app.manager.disconnect_all()
        except Exception:
            pass
        self._restore_runtime()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 辅助 ------------------------------------------------------------
    def _inst(self, sid="src", client=None, rate=50.0):
        inst = scope_server.SourceInstance(sid, sid.upper(), "attach", "", rate)
        inst.signals = [scope_server.Signal({
            "id": "v", "name": "v", "addr": 0x40000000, "size": 4,
            "source": sid, "key": sid + "::v"})]
        inst.backend = scope_server.AttachedSource(client or _StubClient(),
                                                   "127.0.0.1", 6666)
        inst.connected = True
        self.app.manager.sources[sid] = inst
        inst.worker = SimpleNamespace(inst=inst, _stop_evt=None)
        import threading
        inst.worker._stop_evt = threading.Event()
        return inst

    def _healthy(self, value=9):
        src = scope_server.AttachedSource(_StubClient(value=value), "127.0.0.1", 6666)
        return src

    # -- 用例 ------------------------------------------------------------
    def test_integrity_error_goes_offline_and_reports_nothing(self) -> None:
        inst = self._inst(client=_StubClient(error=ocd.OcdReadIntegrityError("mismatch")))
        agg = self.app.manager.aggregate
        out = agg._read_one(inst, inst.signals)
        self.assertEqual(out, [None])
        self.assertIn("mismatch", inst.error)
        self.assertEqual(inst.last_values, {})
        # worker 路径的融合快照同样不能补旧值
        self.assertEqual(agg.read(list(inst.signals)), [None])

    def test_begin_recovery_offlines_and_bumps_session(self) -> None:
        inst = self._inst()
        old = inst.backend
        old_session = inst.session
        reopen = self.app.manager._begin_source_recovery(inst.worker, old)
        self.assertIsNotNone(reopen)
        self.assertTrue(inst.recovering)
        self.assertFalse(inst.connected)
        self.assertIsNone(inst.backend)
        self.assertNotEqual(inst.session, old_session)
        self.assertTrue(old.client.closed)

    def test_recovery_retry_then_success_keeps_old_data_out(self) -> None:
        inst = self._inst()
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("探针被占用")
            return self._healthy()

        self.app.manager._attach_session = lambda *_a, **_k: flaky()
        reopen = self.app.manager._begin_source_recovery(inst.worker, inst.backend)
        self.assertEqual(self.app.manager._try_source_recovery(inst.worker, reopen), "retry")
        self.assertIn("探针被占用", inst.error)
        self.assertFalse(inst.connected)
        self.assertEqual(self.app.manager._try_source_recovery(inst.worker, reopen), "opened")
        self.assertTrue(inst.connected)
        self.assertTrue(inst.recovering, "首个可信采样前仍算恢复中")

    def test_recovery_cancelled_when_source_disabled(self) -> None:
        inst = self._inst()
        reopen = self.app.manager._begin_source_recovery(inst.worker, inst.backend)
        inst.enabled = False
        self.assertEqual(self.app.manager._try_source_recovery(inst.worker, reopen),
                         "cancelled")
        self.assertFalse(inst.connected)

    def test_suspect_drops_do_not_rebuild_session(self) -> None:
        """可疑读数只丢点，不能把正常的源重启成“掉线”。"""
        inst = self._inst()
        inst.kind = "openocd"          # 值级判据只对真实调试器启用
        inst.filter_suspect = True
        inst.signals[0].valid_max = 1000.0
        state = {"n": 0}

        class Bad(scope_server.AttachedSource):
            def __init__(self):
                super().__init__(_StubClient(), "127.0.0.1", 6666)

            def read(self, signals):
                state["n"] += 1
                return [999999 for _ in signals]

        inst.backend = Bad()
        inst.connected = True
        inst.worker = scope_server.SourceWorker(self.app.manager, inst)
        inst.worker.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and inst.drops < 5:
                time.sleep(0.05)
        finally:
            inst.worker.stop()
        self.assertGreaterEqual(inst.drops, 5, "超范围的读数应当被丢掉")
        self.assertEqual(inst.recoveries, 0, "数据质量问题不该重建会话")
        self.assertTrue(inst.connected)

    def test_recovery_skipped_for_unknown_backend(self) -> None:
        inst = self._inst()
        inst.backend = scope_server.SimSource()
        reopen = self.app.manager._begin_source_recovery(inst.worker, inst.backend)
        self.assertIsNone(reopen)
        self.assertFalse(inst.connected)
        self.assertFalse(inst.recovering, "不知道探针身份时不能悄悄接管")

    def test_worker_recovers_after_transport_failure(self) -> None:
        inst = self._inst(client=_StubClient(error=ocd.OcdTransportError("socket gone")))
        self.app.manager._attach_session = lambda _inst, _payload: self._healthy(11)
        inst.worker = scope_server.SourceWorker(self.app.manager, inst)
        inst.worker.start()
        try:
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline and not inst.last_values:
                time.sleep(0.05)
        finally:
            inst.worker.stop()
        self.assertEqual(inst.last_values.get(inst.signals[0].key), 11)
        self.assertTrue(inst.connected)
        self.assertFalse(inst.recovering)
        self.assertEqual(inst.error, "")

    def test_delayed_recovery_does_not_immediately_self_kill(self) -> None:
        """重连耗时/退避 >= 5 秒后刚连上时，不能被 stuck 兜底在首次读取前误杀。"""
        inst = self._inst()
        self.app.manager._attach_session = lambda _inst, _payload: self._healthy(22)
        reopen = self.app.manager._begin_source_recovery(inst.worker, inst.backend)
        # 模拟已经退避超过 5 秒并带着上次重连失败的 error
        inst.error = "OpenOCD 已退出 (code=1)"
        inst._error_since = time.monotonic() - 15.0
        inst._last_rebuild = time.monotonic() - 15.0

        self.assertEqual(self.app.manager._try_source_recovery(inst.worker, reopen), "opened")
        self.assertTrue(inst.connected)
        self.assertEqual(inst.error, "", "重连成功打开后端后应清空旧错误")
        self.assertEqual(inst._error_since, 0.0, "重连成功后应清零 _error_since，避免触发 stuck 误杀")
        self.assertLess(time.monotonic() - inst._last_rebuild, 2.0)

    def test_restart_openocd_falls_back_to_alternate_dap_iface_with_same_serial(self) -> None:
        """自动重连遇到 CMD_INFO failed 时，同探针应尝试切换 v2/v1 后端 cfg。"""
        iface_dir = os.path.join(self.tmp, "interface")
        os.makedirs(iface_dir, exist_ok=True)
        v2 = os.path.join(iface_dir, "cmsis-dap.cfg")
        v1 = os.path.join(iface_dir, "cmsis-dap-v1.cfg")
        for p in (v2, v1):
            with open(p, "w", encoding="utf-8") as f:
                f.write("adapter driver cmsis-dap\n")

        old_paths = ocd.OcdPaths("openocd.exe", self.tmp, v2, "n32g003.cfg")
        old_proc = ocd.OcdProcess(old_paths, port=0, serial="9CF28F062290")
        old_src = scope_server.OpenOcdSource(old_proc, _StubClient())

        tried = []
        orig_cls = ocd.OcdProcess

        class FakeProc:
            def __init__(self, paths, port=0, verbose=False, serial=""):
                self.paths = paths
                self.port = port
                self.verbose = verbose
                self.serial = serial

            def start(self, timeout=15.0, require_cpuid=True):
                tried.append((os.path.basename(self.paths.iface), self.serial))
                if os.path.basename(self.paths.iface) == "cmsis-dap.cfg":
                    raise ocd.OcdError("CMSIS-DAP 适配器初始化失败: Error: CMSIS-DAP command CMD_INFO failed.")
                return _StubClient(value=42)

            def stop(self):
                pass

        ocd.OcdProcess = FakeProc
        try:
            new_src = self.app.manager._restart_openocd(old_src, port=0)
        finally:
            ocd.OcdProcess = orig_cls

        self.assertEqual(os.path.basename(new_src.proc.paths.iface), "cmsis-dap-v1.cfg")
        self.assertEqual(new_src.proc.serial.lower(), "9cf28f062290")
        # 绝不放宽到空 serial
        self.assertTrue(all(serial for _iface, serial in tried))
        self.assertIn("cmsis-dap.cfg", [i for i, _ in tried])
        self.assertIn("cmsis-dap-v1.cfg", [i for i, _ in tried])


if __name__ == "__main__":
    unittest.main()


class SuspectValueTest(unittest.TestCase):
    """静默错位的字（如 motor.rpm=16777217）必须按坏读处理。"""

    def _inst(self):
        inst = scope_server.SourceInstance("s", "S", "openocd", "", 200.0)
        return inst

    def _sig(self, **kw):
        d = {"id": "motor.rpm", "name": "motor.rpm", "addr": 0x20000144,
             "size": 4, "signed": False, "source": "s", "key": "s::motor.rpm"}
        d.update(kw)
        return scope_server.Signal(d)

    def test_absurd_jump_is_suspect(self):
        inst, sig = self._inst(), self._sig()
        self.assertEqual(scope_server.suspect_value(inst, sig, 16777217), "",
                         "没有任何历史时不能凭量级定罪")
        for _ in range(20):
            scope_server.note_raw(inst, sig, 10188)
            scope_server.remember_value(inst, sig, 10188)
        # 第一次就要拦住：坏值不能进历史/录制
        self.assertTrue(scope_server.suspect_value(inst, sig, 16777217),
                        "16777217 远高于近期峰值，第一帧就该判坏")
        scope_server.note_raw(inst, sig, 10250)
        self.assertEqual(scope_server.suspect_value(inst, sig, 10250), "")

    def test_counter_crossing_million_is_not_suspect(self):
        inst, sig = self._inst(), self._sig()
        scope_server.remember_value(inst, sig, 999999)
        self.assertEqual(scope_server.suspect_value(inst, sig, 1000001), "")

    def test_explicit_range_wins(self):
        inst = self._inst()
        sig = self._sig(valid_min=0, valid_max=20000)
        self.assertTrue(scope_server.suspect_value(inst, sig, 16777217))
        self.assertEqual(scope_server.suspect_value(inst, sig, 12000), "")
        self.assertTrue(scope_server.suspect_value(inst, sig, -1))

    def test_zero_baseline_still_catches_absurd_value(self):
        """电机停着（基线 0）时出现的 16777217 也要拦住。"""
        inst, sig = self._inst(), self._sig()
        for _ in range(20):
            scope_server.note_raw(inst, sig, 0)
            scope_server.remember_value(inst, sig, 0)
        for _ in range(4):
            scope_server.note_raw(inst, sig, 16777217)
        self.assertTrue(scope_server.suspect_value(inst, sig, 16777217))

    def test_small_zero_baseline_jump_passes(self):
        inst, sig = self._inst(), self._sig()
        for _ in range(20):
            scope_server.note_raw(inst, sig, 0)
            scope_server.remember_value(inst, sig, 0)
        for _ in range(4):
            scope_server.note_raw(inst, sig, 1200)
        self.assertEqual(scope_server.suspect_value(inst, sig, 1200), "")

    def test_none_and_nan_pass_through(self):
        inst, sig = self._inst(), self._sig()
        self.assertEqual(scope_server.suspect_value(inst, sig, None), "")
        self.assertTrue(scope_server.suspect_value(inst, sig, float("nan")))


class SustainedCorruptionRebuildTest(unittest.TestCase):
    """连续 1 秒都在出坏读 → 探针卡住了 → 重建会话（手动断开重连能治好）。"""

    def test_probe_source_rebuilds_after_sustained_corruption(self):
        app = scope_server.App(SimpleNamespace(
            project=PROJECT_ROOT, axf="", header="", signals="",
            openocd="", iface="", target="", verbose=False, rate=50.0,
            record_cache_dir=None, no_record_cache=True,
            record_cache_limit_mb=1, record_cache_block_points=100,
        ))
        pulls = {"n": 0}

        def fake_attach(_inst, _payload):
            pulls["n"] += 1
            return scope_server.AttachedSource(_StubClient(value=7), "127.0.0.1", 6666)

        app.manager._attach_session = fake_attach
        inst = scope_server.SourceInstance("p", "P", "openocd", "", 50.0)
        inst.signals = [scope_server.Signal({
            "id": "rpm", "name": "rpm", "addr": 0x20000144, "size": 4,
            "valid_max": 1000, "source": "p", "key": "p::rpm"})]
        inst.filter_suspect = True
        inst.backend = scope_server.AttachedSource(_StubClient(value=999999),
                                                   "127.0.0.1", 6666)
        inst.connected = True
        app.manager.sources["p"] = inst
        inst.worker = scope_server.SourceWorker(app.manager, inst)
        inst.worker.start()
        try:
            # 阈值是 10 秒持续腐坏（负载抖动不该触发重建），留够余量
            deadline = time.monotonic() + 18.0
            while time.monotonic() < deadline and inst.recoveries < 1:
                time.sleep(0.05)
        finally:
            inst.worker.stop()
        self.assertGreaterEqual(inst.recoveries, 1, "持续腐坏应当触发重建")
        self.assertGreaterEqual(inst.drops, 1)
