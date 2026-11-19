#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pipeline.compile 单测：纯计算，不碰 scope_server / 硬件 / IO."""
from __future__ import annotations

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from pipeline import compile as pipeline_compile  # noqa: E402
from pipeline import model  # noqa: E402


# ---------------------------------------------------------------------------
# 构造助手
# ---------------------------------------------------------------------------

def make_device(dev_id, *, driver="sim", serial="", enabled=True, profile=""):
    connection = {}
    if serial:
        connection["serial"] = serial
    return model.Device(
        id=dev_id, driver=driver, connection=connection,
        profile=profile, enabled=enabled)


def make_signal(sig_id, device, addr, *, size=4, rate=100.0,
                enabled=True, resolved=True, bit=None, float_=False,
                signed=False):
    decode = {"size": size, "signed": signed, "float": float_}
    if bit is not None:
        decode["bit"] = list(bit)
    return model.Signal(
        id=sig_id, device=device, addr=addr, decode=decode,
        rate=rate, enabled=enabled, resolved=resolved)


def make_filter(flt_id, inputs=(), ops=(), enabled=True):
    return model.Filter(
        id=flt_id, inputs=list(inputs), ops=[dict(op) for op in ops],
        enabled=enabled)


def make_wave(wav_id, inputs=()):
    return model.Wave(id=wav_id, inputs=list(inputs))


def make_write(wr_id, device, addr, encode="u16", *, limits=None,
               interlock=None, enabled=True):
    return model.Write(
        id=wr_id, device=device, addr=addr,
        encode={"type": encode}, limits=dict(limits or {}),
        interlock=dict(interlock or {}), enabled=enabled)


def issue_codes(issues):
    return [item["code"] for item in issues]


def issues_with(issues, code):
    return [item for item in issues if item["code"] == code]


# ---------------------------------------------------------------------------
# readers
# ---------------------------------------------------------------------------

class ReaderCompileTest(unittest.TestCase):
    def _state(self):
        state = model.PipelineState(seq=7)
        state.devices = {
            "dev_a": make_device("dev_a", serial="A"),
            "dev_b": make_device("dev_b", serial="B"),
        }
        state.signals = {
            "sig_a": make_signal("sig_a", "dev_a", 0x20000000),
            "sig_b": make_signal("sig_b", "dev_a", 0x20000010),
            "sig_far": make_signal("sig_far", "dev_a", 0x20000100),
            "sig_fast": make_signal("sig_fast", "dev_a", 0x20000080, rate=200.0),
            "sig_other": make_signal("sig_other", "dev_b", 0x20001000, size=2),
            # 禁用：虽然地址落在 sig_a 后面，也必须整条消失。
            "sig_off": make_signal("sig_off", "dev_a", 0x20000004, enabled=False),
            # 未解析：不参与 readers，只出 warning。
            "sig_lost": make_signal(
                "sig_lost", "dev_b", 0x20001004, resolved=False),
        }
        return state

    def test_readers_group_by_device_and_rate_merge_regions(self):
        runtime = pipeline_compile.compile_pipeline(self._state())

        self.assertTrue(runtime.valid, runtime.errors)
        self.assertEqual(runtime.seq, 7)
        self.assertEqual(
            [(reader["device"], reader["rate"]) for reader in runtime.readers],
            [("dev_a", 100.0), ("dev_a", 200.0), ("dev_b", 100.0)])

        by_key = {(reader["device"], reader["rate"]): reader
                  for reader in runtime.readers}

        slow = by_key[("dev_a", 100.0)]
        self.assertEqual(slow["signals"], ["sig_a", "sig_b", "sig_far"])
        self.assertEqual(slow["regions"], [
            {"addr": 0x20000000, "words": 5},   # 0x00..0x14，跨 12 字节空隙合并
            {"addr": 0x20000100, "words": 1},   # 空隙 236 字节，独立区间
        ])

        fast = by_key[("dev_a", 200.0)]
        self.assertEqual(fast["signals"], ["sig_fast"])
        self.assertEqual(fast["regions"], [{"addr": 0x20000080, "words": 1}])

        other = by_key[("dev_b", 100.0)]
        self.assertEqual(other["signals"], ["sig_other"])
        self.assertEqual(other["regions"], [{"addr": 0x20001000, "words": 1}])

        included = {sig_id for reader in runtime.readers
                    for sig_id in reader["signals"]}
        self.assertNotIn("sig_off", included)
        self.assertNotIn("sig_lost", included)
        # 只报未解析 signal 的 warning，不影响 valid。
        self.assertEqual(issue_codes(runtime.warnings), ["unresolved"])

    def test_region_merge_gap_boundary_is_32_bytes(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.signals = {
            "sig_0": make_signal("sig_0", "dev_a", 0x20000000),
            # 与上一段末尾 0x20000004 的空隙正好 32 字节 → 合并。
            "sig_32": make_signal("sig_32", "dev_a", 0x20000024),
            # 与合并后末尾 0x20000028 的空隙 40 字节 → 断开。
            "sig_40": make_signal("sig_40", "dev_a", 0x20000050),
        }

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertTrue(runtime.valid, runtime.errors)
        self.assertEqual(len(runtime.readers), 1)
        self.assertEqual(runtime.readers[0]["regions"], [
            {"addr": 0x20000000, "words": 10},  # 0x00..0x28
            {"addr": 0x20000050, "words": 1},
        ])


# ---------------------------------------------------------------------------
# 基础校验
# ---------------------------------------------------------------------------

    def test_disabled_device_stays_out_of_readers(self):
        state = self._state()
        state.devices["dev_b"].enabled = False
        runtime = pipeline_compile.compile_pipeline(state)
        self.assertTrue(runtime.valid, runtime.errors)
        self.assertEqual([r for r in runtime.readers if r["device"] == "dev_b"], [])

class ValidationTest(unittest.TestCase):
    def test_signal_with_missing_device_is_error(self):
        state = model.PipelineState()
        state.signals = {
            "sig_ghost": make_signal("sig_ghost", "dev_ghost", 0x20000000),
        }

        errors, _warnings = pipeline_compile.validate(state)
        missing = issues_with(errors, "missing_device")
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["path"], "signals.sig_ghost.device")
        self.assertIn("dev_ghost", missing[0]["message"])

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertFalse(runtime.valid)
        # 部分结构仍然可用：端口在，但没有 mem 边。
        self.assertIn("sig_ghost:mem:in", {p["id"] for p in runtime.ports})
        self.assertFalse(any(edge["to"] == "sig_ghost:mem:in"
                             for edge in runtime.edges))

    def test_two_enabled_devices_share_serial_is_warning(self):
        state = model.PipelineState()
        state.devices = {
            "dev_a": make_device("dev_a", serial="SN-1", driver="openocd"),
            "dev_b": make_device("dev_b", serial="SN-1", driver="openocd"),
            # 禁用的设备不占用探针。
            "dev_off": make_device("dev_off", serial="SN-1", driver="openocd", enabled=False),
            # sim / attach 不占用真实探针。
            "dev_sim": make_device("dev_sim", serial="SN-1", driver="sim"),
            "dev_attach": make_device("dev_attach", serial="SN-1", driver="attach"),
        }

        errors, warnings = pipeline_compile.validate(state)
        self.assertFalse(issues_with(errors, "probe_shared"))
        shared = issues_with(warnings, "probe_shared")
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["path"], "devices.dev_b.connection.serial")
        self.assertIn("SN-1", shared[0]["message"])
        self.assertIn("dev_a", shared[0]["message"])
        # 只是 warning，不阻断 Runtime。
        self.assertTrue(pipeline_compile.compile_pipeline(state).valid)

    def test_filter_cycle_is_error_and_safely_skipped(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.signals = {"sig": make_signal("sig", "dev_a", 0x20000000)}
        state.filters = {
            "flt_a": make_filter("flt_a", ["sig", "flt_b"]),
            "flt_b": make_filter("flt_b", ["flt_a"]),
            "flt_ok": make_filter("flt_ok", ["sig"]),
        }

        errors, _warnings = pipeline_compile.validate(state)
        cycles = issues_with(errors, "filter_cycle")
        self.assertEqual(
            {item["path"] for item in cycles},
            {"filters.flt_a.inputs", "filters.flt_b.inputs"})

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertFalse(runtime.valid)
        # 环上的 filter 不编进来，不环的照常排序。
        self.assertEqual([flt["id"] for flt in runtime.filters], ["flt_ok"])

    def test_filter_input_must_exist_and_be_signal_or_filter(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.filters = {
            "flt_x": make_filter("flt_x", ["sig_nope"]),
            "flt_y": make_filter("flt_y", ["dev_a"]),
        }

        errors, _warnings = pipeline_compile.validate(state)
        missing = issues_with(errors, "filter_input_missing")
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["path"], "filters.flt_x.inputs[0]")
        wrong_kind = issues_with(errors, "filter_input_kind")
        self.assertEqual(len(wrong_kind), 1)
        self.assertEqual(wrong_kind[0]["path"], "filters.flt_y.inputs[0]")

    def test_wave_inputs_must_exist_and_be_signal_or_filter(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.waves = {
            "wav": make_wave("wav", ["sig_nope", "dev_a"]),
        }

        errors, _warnings = pipeline_compile.validate(state)
        self.assertEqual(issue_codes(errors),
                         ["wave_input_missing", "wave_input_kind"])
        self.assertEqual([item["path"] for item in errors],
                         ["waves.wav.inputs[0]", "waves.wav.inputs[1]"])

    def test_write_addr_range_alignment_and_limits(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.writes = {
            "wr_bad": make_write("wr_bad", "dev_a", 0x30000000, "u32"),
            "wr_end": make_write("wr_end", "dev_a", 0x20002000, "u32"),
            "wr_mis": make_write("wr_mis", "dev_a", 0x20000003, "u16"),
            "wr_ok": make_write("wr_ok", "dev_a", 0x20000004, "u16"),
            "wr_lim": make_write("wr_lim", "dev_a", 0x20000006, "u16",
                                 limits={"min": "0", "max": 10}),
            "wr_enc": make_write("wr_enc", "dev_a", 0x20000008, "u24"),
        }

        errors, _warnings = pipeline_compile.validate(state)
        out_of_range = issues_with(errors, "write_addr_range")
        self.assertEqual(
            {item["path"] for item in out_of_range},
            {"writes.wr_bad.addr", "writes.wr_end.addr"})

        unaligned = issues_with(errors, "write_align")
        self.assertEqual(len(unaligned), 1)
        self.assertEqual(unaligned[0]["path"], "writes.wr_mis.addr")

        limits = issues_with(errors, "bad_limits")
        self.assertEqual(len(limits), 1)
        self.assertEqual(limits[0]["path"], "writes.wr_lim.limits.min")

        self.assertEqual(
            [item["path"] for item in issues_with(errors, "bad_encode")],
            ["writes.wr_enc.encode.type"])

        # 合法 write 不产生 error。
        self.assertFalse(any(item["path"].startswith("writes.wr_ok")
                             for item in errors))
        self.assertFalse(pipeline_compile.compile_pipeline(state).valid)

    def test_unresolved_signal_warns_and_stays_out_of_readers(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.signals = {
            "sig_flag": make_signal(
                "sig_flag", "dev_a", 0x20000000, resolved=False),
            "sig_noaddr": make_signal(
                "sig_noaddr", "dev_a", None, resolved=True),
        }

        errors, warnings = pipeline_compile.validate(state)
        self.assertEqual(errors, [])
        self.assertEqual(issue_codes(warnings), ["unresolved", "unresolved"])

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertTrue(runtime.valid)      # warning 不让 Runtime 失效
        self.assertEqual(runtime.readers, [])
        self.assertEqual(len(runtime.warnings), 2)

    def test_driver_decode_duplicate_and_profile_rules(self):
        state = model.PipelineState()
        state.profiles = {"prof_ok": model.ProfileRef(id="prof_ok")}
        state.devices = {
            "dev_bad": make_device(
                "dev_bad", driver="jlink", profile="prof_gone"),
        }
        state.signals = {
            "sig_rate_low": make_signal(
                "sig_rate_low", "dev_bad", 0x20000000, rate=0.5),
            "sig_rate_high": make_signal(
                "sig_rate_high", "dev_bad", 0x20000002, rate=301.0),
            "sig_size": make_signal(
                "sig_size", "dev_bad", 0x20000004, size=3),
            "sig_bit": make_signal(
                "sig_bit", "dev_bad", 0x20000006, size=2, bit=(15, 2)),
            "sig_float": make_signal(
                "sig_float", "dev_bad", 0x20000008, size=2, float_=True),
            "sig_dup_a": make_signal("sig_dup_a", "dev_bad", 0x20000010),
            "sig_dup_b": make_signal("sig_dup_b", "dev_bad", 0x20000010),
        }
        state.filters = {
            "flt_x": make_filter(
                "flt_x", ["sig_dup_a"], [{"op": "bogus"}]),
        }

        errors, warnings = pipeline_compile.validate(state)

        self.assertEqual(len(issues_with(errors, "bad_driver")), 1)
        self.assertEqual(len(issues_with(errors, "bad_rate")), 2)
        self.assertEqual(len(issues_with(errors, "bad_size")), 1)
        self.assertEqual(len(issues_with(errors, "bad_bit")), 1)
        self.assertEqual(len(issues_with(errors, "float_size")), 1)

        self.assertEqual(len(issues_with(warnings, "duplicate_signal")), 1)
        self.assertEqual(
            issues_with(warnings, "duplicate_signal")[0]["path"],
            "signals.sig_dup_b.addr")
        self.assertEqual(len(issues_with(warnings, "profile_missing")), 1)
        self.assertEqual(len(issues_with(warnings, "unknown_op")), 1)
        self.assertEqual(
            issues_with(warnings, "unknown_op")[0]["path"],
            "filters.flt_x.ops[0]")

    def test_unknown_op_is_warning_only(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.signals = {"sig": make_signal("sig", "dev_a", 0x20000000)}
        state.filters = {
            "flt_x": make_filter(
                "flt_x", ["sig"], [{"op": "scale", "k": 2}, {"op": "bogus"}]),
        }

        errors, warnings = pipeline_compile.validate(state)
        self.assertEqual(errors, [])
        self.assertEqual(issue_codes(warnings), ["unknown_op"])

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertTrue(runtime.valid)
        self.assertEqual(len(runtime.filters), 1)


# ---------------------------------------------------------------------------
# ports / edges / 拓扑序
# ---------------------------------------------------------------------------

class RuntimeStructureTest(unittest.TestCase):
    def _state(self):
        state = model.PipelineState(seq=3)
        state.devices = {"dev_a": make_device("dev_a", serial="A")}
        state.signals = {"sig": make_signal("sig", "dev_a", 0x20000000)}
        state.filters = {
            "flt": make_filter("flt", ["sig"], [{"op": "scale", "k": 0.5}]),
        }
        state.waves = {"wav": make_wave("wav", ["flt"])}
        state.writes = {
            "wr": make_write("wr", "dev_a", 0x20000004, "u16",
                             interlock={"signal": "sig"}),
        }
        return state

    def test_typed_ports_and_edges(self):
        runtime = pipeline_compile.compile_pipeline(self._state())
        self.assertTrue(runtime.valid, runtime.errors)

        port_ids = {port["id"] for port in runtime.ports}
        self.assertEqual(port_ids, {
            "dev_a:mem:out", "dev_a:command:in",
            "sig:mem:in", "sig:value:out",
            "flt:value:in", "flt:value:out",
            "wav:value:in",
            "wr:mem:in", "wr:command:out", "wr:value:in",
        })
        for port in runtime.ports:
            self.assertEqual(set(port), {"id", "type", "owner"})
            self.assertIn(port["type"], {"mem", "value", "command"})

        edge_keys = {(edge["from"], edge["to"], edge["type"])
                     for edge in runtime.edges}
        self.assertEqual(edge_keys, {
            ("dev_a:mem:out", "sig:mem:in", "mem"),
            ("sig:value:out", "flt:value:in", "value"),
            ("flt:value:out", "wav:value:in", "value"),
            ("dev_a:mem:out", "wr:mem:in", "mem"),
            ("wr:command:out", "dev_a:command:in", "command"),
            ("sig:value:out", "wr:value:in", "value"),
        })
        for edge in runtime.edges:
            self.assertEqual(set(edge), {"from", "to", "type"})
            self.assertIn(edge["from"], port_ids)
            self.assertIn(edge["to"], port_ids)

    def test_write_value_port_only_when_interlock_is_set(self):
        state = self._state()
        state.writes["wr_plain"] = make_write(
            "wr_plain", "dev_a", 0x20000006, "u16")

        runtime = pipeline_compile.compile_pipeline(state)
        port_ids = {port["id"] for port in runtime.ports}
        self.assertIn("wr:value:in", port_ids)
        self.assertNotIn("wr_plain:value:in", port_ids)
        self.assertIn("wr_plain:mem:in", port_ids)
        self.assertIn("wr_plain:command:out", port_ids)

    def test_filters_are_topologically_ordered(self):
        state = model.PipelineState()
        state.devices = {"dev_a": make_device("dev_a")}
        state.signals = {"sig": make_signal("sig", "dev_a", 0x20000000)}
        # 故意逆序插入：leaf -> mid -> top -> sig。
        state.filters = {
            "flt_leaf": make_filter("flt_leaf", ["flt_mid"]),
            "flt_top": make_filter("flt_top", ["sig"]),
            "flt_mid": make_filter("flt_mid", ["flt_top"]),
        }

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertTrue(runtime.valid, runtime.errors)
        self.assertEqual(
            [flt["id"] for flt in runtime.filters],
            ["flt_top", "flt_mid", "flt_leaf"])
        self.assertEqual(runtime.filters[0]["inputs"], ["sig"])


# ---------------------------------------------------------------------------
# 空状态 / 序列化
# ---------------------------------------------------------------------------

class RuntimeSerializationTest(unittest.TestCase):
    def test_empty_state_is_valid_with_empty_runtime(self):
        runtime = pipeline_compile.compile_pipeline(model.PipelineState())

        self.assertTrue(runtime.valid)
        self.assertEqual(runtime.seq, 0)
        self.assertEqual(runtime.readers, [])
        self.assertEqual(runtime.filters, [])
        self.assertEqual(runtime.waves, [])
        self.assertEqual(runtime.writes, [])
        self.assertEqual(runtime.ports, [])
        self.assertEqual(runtime.edges, [])
        self.assertEqual(runtime.errors, [])
        self.assertEqual(runtime.warnings, [])
        self.assertTrue(runtime.to_dict()["valid"])

    def test_to_dict_is_plain_json_serializable(self):
        state = model.PipelineState(seq=11)
        state.devices = {"dev_a": make_device("dev_a", serial="A")}
        state.signals = {"sig": make_signal("sig", "dev_a", 0x20000000)}
        state.filters = {
            "flt": make_filter("flt", ["sig"], [{"op": "scale", "k": 0.5}]),
        }
        state.waves = {"wav": make_wave("wav", ["flt"])}
        state.writes = {
            "wr": make_write("wr", "dev_a", 0x20000004, "u16",
                             limits={"min": 0, "max": 10},
                             interlock={"signal": "sig"}),
        }

        runtime = pipeline_compile.compile_pipeline(state)
        self.assertTrue(runtime.valid, runtime.errors)
        data = runtime.to_dict()

        self.assertIsInstance(data, dict)
        self.assertEqual(set(data), {
            "seq", "readers", "filters", "waves", "writes",
            "ports", "edges", "errors", "warnings", "valid",
        })
        self.assertEqual(data["seq"], 11)

        text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        self.assertEqual(json.loads(text), data)

        # 深拷贝：改返回值不影响 Runtime 本身。
        data["readers"][0]["signals"].append("injected")
        self.assertNotIn("injected",
                         [sig for reader in runtime.readers
                          for sig in reader["signals"]])


if __name__ == "__main__":
    unittest.main()
