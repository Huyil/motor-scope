#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读适配器：把现有 SourceManager 读成 Pipeline 文档。"""
import unittest

from pipeline import adapter


class FakeSignal:
    def __init__(self, sid, name=None, addr=0x20000000, size=4, signed=False,
                 scale=1.0, offset=0.0, unit="", axis="left", is_float=False,
                 shift=0, width=0, visible=True, key=None):
        self.id = sid
        self.name = name or sid
        self.addr = addr
        self.size = size
        self.signed = signed
        self.scale = scale
        self.offset = offset
        self.unit = unit
        self.axis = axis
        self.is_float = is_float
        self.shift = shift
        self.width = width
        self.visible = visible
        self.key = key or (sid + "::" + self.name)


class FakeSource:
    def __init__(self, sid, label, kind="openocd", rate=100.0, profile=None,
                 connection=None, signals=None, color="#22d3ee"):
        self.id = sid
        self.label = label
        self.kind = kind
        self.rate = rate
        self.profile_id = (profile or {}).get("id", "")
        self.profile = profile or {}
        self.connection = connection or {}
        self.signals = signals or []
        self.color = color


class FakeManager:
    def __init__(self, sources):
        self.sources = {s.id: s for s in sources}


class FakeApp:
    def __init__(self, flags=None):
        self.signal_flags = flags or {}


def build_manager():
    mcu1 = FakeSource(
        "mcu1", "主控 CW32", rate=200, color="#22d3ee",
        profile={"id": "CW32L011", "name": "CW32L011"},
        connection={"serial": "0700A31C", "tcl_port": 6666},
        signals=[
            FakeSignal("motor.rpm", addr=0x200001A4, size=4, scale=0.1,
                       unit="rpm", key="mcu1::motor.rpm"),
            FakeSignal("motor.iq_a", addr=0x200001A8, size=2, signed=True,
                       unit="A", key="mcu1::motor.iq_a"),
        ])
    mcu2 = FakeSource(
        "mcu2", "从机 N32G003", rate=100, color="#a78bfa",
        profile={"id": "N32G003", "name": "N32G003"},
        connection={"serial": "8C2104F2"},
        signals=[
            FakeSignal("n32.temp", addr=0x20000040, size=2, unit="C",
                       axis="right", key="mcu2::n32.temp"),
            FakeSignal("n32.fault", addr=0, size=4, key="mcu2::n32.fault"),
        ])
    return FakeManager([mcu1, mcu2])


class AdapterTest(unittest.TestCase):
    def test_devices_signals_filters_waves(self):
        state = adapter.from_manager(build_manager(), FakeApp())
        self.assertEqual(len(state.devices), 2)
        self.assertEqual(len(state.signals), 4)
        # 每个有 scale/offset/unit 的信号都有一个 filter（rpm / iq_a / temp）
        self.assertEqual(len(state.filters), 3)
        self.assertEqual(len(state.waves), 4)

        rpm = next(s for s in state.signals.values() if s.label == "motor.rpm")
        self.assertEqual(rpm.device, "dev_mcu1")
        self.assertEqual(rpm.addr, 0x200001A4)
        self.assertEqual(rpm.rate, 200.0)
        self.assertTrue(rpm.resolved)
        self.assertEqual(rpm.decode["size"], 4)

        flt = next(iter(state.filters.values()))
        self.assertEqual(flt.inputs, [rpm.id])
        self.assertEqual(flt.unit, "rpm")
        self.assertTrue(any(op["op"] == "scale" and abs(op["k"] - 0.1) < 1e-9
                            for op in flt.ops))
        wave = next(w for w in state.waves.values() if w.inputs == [flt.id])
        self.assertEqual(wave.render, "wave")

        fault = next(s for s in state.signals.values() if s.label == "n32.fault")
        self.assertFalse(fault.resolved)
        self.assertIsNone(fault.addr)

        self.assertEqual(state.profiles["CW32L011"].name, "CW32L011")
        self.assertEqual(state.devices["dev_mcu1"].connection["tcl_port"], 6666)
        self.assertEqual(state.seq, 0)

    def test_signal_flags_control_wave(self):
        app = FakeApp({"mcu2::n32.temp": {"plot": False, "table": True}})
        state = adapter.from_manager(build_manager(), app)
        temp = next(s for s in state.signals.values() if s.label == "n32.temp")
        temp_filter = next(f for f in state.filters.values() if temp.id in f.inputs)
        wave = next(w for w in state.waves.values() if temp_filter.id in w.inputs)
        self.assertEqual(wave.render, "table")

        app2 = FakeApp({"mcu2::n32.temp": {"plot": False, "table": False}})
        state2 = adapter.from_manager(build_manager(), app2)
        temp2 = next(s for s in state2.signals.values() if s.label == "n32.temp")
        temp_filter2 = next(f for f in state2.filters.values() if temp2.id in f.inputs)
        self.assertFalse(any(temp2.id in w.inputs or temp_filter2.id in w.inputs
                             for w in state2.waves.values()))

    def test_disabled_source_maps_to_disabled_device(self):
        mgr = build_manager()
        mgr.sources["mcu2"].enabled = False
        state = adapter.from_manager(mgr, FakeApp())
        self.assertFalse(state.devices["dev_mcu2"].enabled)
        self.assertTrue(state.devices["dev_mcu1"].enabled)

    def test_empty_manager(self):
        state = adapter.from_manager(None, FakeApp())
        self.assertEqual(state.seq, 0)
        self.assertEqual(state.devices, {})
        self.assertEqual(state.signals, {})

    def test_legacy_projection(self):
        state = adapter.from_manager(build_manager(), FakeApp())
        rows = adapter.to_legacy_signals(state)
        self.assertEqual(len(rows), 4)
        by_name = {r["name"]: r for r in rows}
        self.assertEqual(by_name["motor.rpm"]["addr"], 0x200001A4)
        self.assertEqual(by_name["motor.iq_a"]["size"], 2)
        self.assertTrue(by_name["motor.iq_a"]["signed"])
        self.assertEqual(by_name["motor.rpm"]["source"], "dev_mcu1")


if __name__ == "__main__":
    unittest.main()
