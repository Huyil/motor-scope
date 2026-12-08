#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pipeline 配置模型：序列化、fold、摘要。"""
import copy
import unittest

from pipeline import model


def device(node_id="dev_a", **kw):
    data = {"id": node_id, "label": "主控", "driver": "openocd",
            "connection": {"serial": "0700A31C"}, "profile": "CW32L011"}
    data.update(kw)
    return data


class ModelTest(unittest.TestCase):
    def test_roundtrip_preserves_nodes(self):
        state = model.PipelineState(seq=7)
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        model.fold_event(state, {"op": "signal.add", "id": "sig_rpm", "body": {
            "device": "dev_a", "label": "motor.rpm", "symbol": "motor.rpm",
            "addr": 0x200001A4, "decode": {"size": 4, "signed": False},
            "rate": 200, "enabled": True, "resolved": True}})
        state = model.PipelineState.from_dict(state.to_dict())
        self.assertEqual(state.seq, 7)
        self.assertIn("dev_a", state.devices)
        self.assertEqual(state.signals["sig_rpm"].addr, 0x200001A4)
        self.assertEqual(state.signals["sig_rpm"].rate, 200.0)
        self.assertEqual(state.devices["dev_a"].connection["serial"], "0700A31C")

    def test_update_deep_merges_connection(self):
        state = model.PipelineState()
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        model.fold_event(state, {"op": "device.update", "id": "dev_a",
                                 "body": {"connection": {"tcl_port": 6666},
                                          "label": "主控 v2"}})
        dev = state.devices["dev_a"]
        self.assertEqual(dev.label, "主控 v2")
        self.assertEqual(dev.connection, {"serial": "0700A31C", "tcl_port": 6666})

    def test_device_profile_and_setting(self):
        state = model.PipelineState()
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        model.fold_event(state, {"op": "device.profile", "id": "dev_a",
                                 "body": {"profile": "N32G003"}})
        self.assertEqual(state.devices["dev_a"].profile, "N32G003")
        model.fold_event(state, {"op": "setting.update",
                                 "body": {"display_rate": 60, "active_view": "v1"}})
        self.assertEqual(state.settings["display_rate"], 60)
        self.assertEqual(state.settings["active_view"], "v1")

    def test_remove_and_unknown(self):
        state = model.PipelineState()
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        model.fold_event(state, {"op": "device.remove", "id": "dev_a"})
        self.assertNotIn("dev_a", state.devices)
        with self.assertRaises(KeyError):
            model.fold_event(state, {"op": "device.update", "id": "dev_missing",
                                     "body": {"label": "x"}})
        with self.assertRaises(ValueError):
            model.fold_event(state, {"op": "bogus", "id": "x"})

    def test_add_duplicate_rejected(self):
        state = model.PipelineState()
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        with self.assertRaises(KeyError):
            model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})

    def test_summary_counts(self):
        state = model.PipelineState()
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        for i, (addr, resolved) in enumerate(((0x20000000, True), (0, False))):
            model.fold_event(state, {"op": "signal.add", "id": "sig_%d" % i, "body": {
                "device": "dev_a", "label": "s%d" % i, "symbol": "s%d" % i,
                "addr": addr, "resolved": resolved, "rate": 200}})
        model.fold_event(state, {"op": "filter.add", "id": "flt_0", "body": {
            "inputs": ["sig_0"], "ops": [{"op": "scale", "k": 0.1}], "unit": "rpm"}})
        out = model.summary(state)
        self.assertEqual(out["device"]["total"], 1)
        self.assertEqual(out["signal"]["bound"], 1)
        self.assertEqual(out["signal"]["unresolved"], 1)
        self.assertEqual(out["filter"]["total"], 1)
        self.assertEqual(out["device"]["machines"], 1)
        self.assertEqual(out["device"]["machine_ids"], ["CW32L011"])
        self.assertEqual(out["device"]["sampling"], 1)
        self.assertEqual(out["device"]["empty"], 0)

    def test_summary_distinguishes_machines_from_bindings(self):
        # 同一机型绑定多颗调试器：device 节点数 ≠ 机型数；空绑定不算“在采”
        state = model.PipelineState()
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        model.fold_event(state, {"op": "device.add", "id": "dev_b", "body": device("dev_b")})
        model.fold_event(state, {"op": "device.add", "id": "dev_c", "body": device("dev_c")})
        model.fold_event(state, {"op": "signal.add", "id": "sig_0", "body": {
            "device": "dev_a", "label": "rpm", "symbol": "rpm",
            "addr": 0x20000000, "resolved": True, "rate": 200}})
        out = model.summary(state)
        self.assertEqual(out["device"]["total"], 3, "3 条绑定")
        self.assertEqual(out["device"]["machines"], 1, "但只有 1 个机型")
        self.assertEqual(out["device"]["sampling"], 1, "只有 dev_a 真正在采")
        self.assertEqual(out["device"]["empty"], 2, "dev_b/dev_c 是空绑定")

    def test_node_id_stable(self):
        a = model.node_id("signal", "mcu1_motor.rpm")
        b = model.node_id("signal", "mcu1_motor.rpm")
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("sig_"))
        self.assertEqual(model.node_id("device", "dev_a"), "dev_a")
        self.assertNotEqual(model.node_id("signal", "mcu1_a"),
                            model.node_id("signal", "mcu2_a"))

    def test_state_is_json_safe(self):
        import json
        state = model.PipelineState(seq=1)
        model.fold_event(state, {"op": "device.add", "id": "dev_a", "body": device()})
        text = json.dumps(state.to_dict(), ensure_ascii=False)
        self.assertIn("dev_a", text)


if __name__ == "__main__":
    unittest.main()
