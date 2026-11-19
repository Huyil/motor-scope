#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旧 UI 写路径 -> Pipeline 事件的差异同步。"""
import unittest

from pipeline import migrate, model


def state_with(rate=200, extra_filter=False):
    state = model.PipelineState(seq=0)
    state.devices["dev_a"] = model.Device(id="dev_a", label="主控", driver="sim")
    state.signals["sig_a"] = model.Signal(
        id="sig_a", device="dev_a", label="rpm", symbol="rpm",
        addr=0x20000000, rate=rate)
    if extra_filter:
        state.filters["flt_a"] = model.Filter(
            id="flt_a", inputs=["sig_a"], ops=[{"op": "scale", "k": 0.1}], unit="rpm")
    return state


class DiffTest(unittest.TestCase):
    def test_no_change(self):
        self.assertEqual(migrate.diff_events(state_with(), state_with()), [])

    def test_update_and_add(self):
        old = state_with(rate=200)
        new = state_with(rate=100, extra_filter=True)
        events = migrate.diff_events(old, new)
        self.assertEqual([e["op"] for e in events], ["signal.update", "filter.add"])
        self.assertEqual(events[0]["body"], {"rate": 100.0})

    def test_remove_order(self):
        old = state_with(extra_filter=True)
        new = model.PipelineState()
        events = migrate.diff_events(old, new)
        self.assertEqual([e["op"] for e in events],
                         ["filter.remove", "signal.remove", "device.remove"])

    def test_apply_diff_equals_new(self):
        old = state_with(rate=200)
        new = state_with(rate=100, extra_filter=True)
        events = migrate.diff_events(old, new)
        model.fold_events(old, events)
        self.assertEqual(old.to_dict()["signals"], new.to_dict()["signals"])
        self.assertEqual(old.to_dict()["filters"], new.to_dict()["filters"])

    def test_settings_patch(self):
        old = state_with()
        new = state_with()
        new.settings["display_rate"] = 30
        events = migrate.diff_events(old, new)
        self.assertEqual(events, [{"op": "setting.update", "body": {"display_rate": 30}}])


if __name__ == "__main__":
    unittest.main()
