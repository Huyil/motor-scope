#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pipeline.migrate：state -> 第一批事件、seed 幂等、回放。"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from pipeline import migrate  # noqa: E402
from pipeline.history import PipelineHistory  # noqa: E402
from pipeline.model import (  # noqa: E402
    Device,
    Filter,
    PipelineState,
    ProfileRef,
    Signal,
    Wave,
    Write,
)

KIND_FIELDS = (
    ("device", "devices"),
    ("signal", "signals"),
    ("filter", "filters"),
    ("wave", "waves"),
    ("write", "writes"),
)


def build_state(seq=0):
    """2 device / 3 signal / 1 filter / 1 wave / 1 write / settings."""
    state = PipelineState(seq=seq)
    state.devices["dev_mcu1"] = Device(
        id="dev_mcu1", label="主控 1", driver="openocd",
        connection={"serial": "0700A31C", "tcl_port": 6666},
        profile="CW32L011", enabled=True, color="#4c8dff")
    state.devices["dev_mcu2"] = Device(
        id="dev_mcu2", label="主控 2", driver="sim",
        connection={"port": 9000}, profile="", enabled=False)
    state.signals["sig_rpm"] = Signal(
        id="sig_rpm", device="dev_mcu1", label="motor.rpm", symbol="motor.rpm",
        addr=0x200001A4, decode={"size": 4, "signed": False, "float": False},
        rate=200.0, enabled=True, resolved=True)
    state.signals["sig_cur"] = Signal(
        id="sig_cur", device="dev_mcu1", label="motor.cur", symbol="motor.cur",
        addr=0x200001A8, decode={"size": 2, "signed": True, "float": False},
        rate=200.0, enabled=True, resolved=True)
    state.signals["sig_temp"] = Signal(
        id="sig_temp", device="dev_mcu2", label="board.temp",
        symbol="board.temp", addr=None,
        decode={"size": 4, "signed": False, "float": True},
        rate=10.0, enabled=False, resolved=False)
    state.filters["flt_rpm"] = Filter(
        id="flt_rpm", inputs=["sig_rpm"],
        ops=[{"op": "scale", "k": 0.1}, {"op": "offset", "b": -5.0}],
        unit="rpm", enabled=True, version=2)
    state.waves["wav_rpm"] = Wave(
        id="wav_rpm", inputs=["flt_rpm"], render="wave", pane="p1",
        axis="left", enabled=True)
    state.writes["wr_target"] = Write(
        id="wr_target", device="dev_mcu1", label="target.current",
        addr=0x40000000, encode={"type": "u16"},
        limits={"min": 0, "max": 1000}, interlock={"with": ["sig_cur"]},
        enabled=True)
    state.settings = {"display_rate": 30, "active_view": "v1", "theme": "dark"}
    return state


class _Boom:
    """to_dict 会抛异常的坏节点."""

    def to_dict(self):
        raise RuntimeError("坏节点")


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "runtime")

    def new_history(self):
        return PipelineHistory(self.root)

    # ------------------------------------------------------------ state_to_events

    def test_state_to_events_order_and_body(self):
        state = build_state()
        events = migrate.state_to_events(state)

        self.assertEqual(len(events), 9)
        self.assertEqual([event["op"] for event in events], [
            "device.add", "device.add",
            "signal.add", "signal.add", "signal.add",
            "filter.add", "wave.add", "write.add",
            "setting.update",
        ])

        # 每个节点一条 add：id 是状态表的键，body 是 to_dict() 去掉 id。
        expected = []
        for kind, field in KIND_FIELDS:
            for key, node in getattr(state, field).items():
                body = node.to_dict()
                body.pop("id")
                expected.append({"op": kind + ".add", "id": key, "body": body})
        self.assertEqual(events[:-1], expected)

        for event in events[:-1]:
            self.assertEqual(set(event), {"op", "id", "body"})
            self.assertNotIn("id", event["body"])
            self.assertTrue(event["id"])
        self.assertEqual(events[-1], {"op": "setting.update",
                                      "body": dict(state.settings)})

    def test_no_profile_events(self):
        state = build_state()
        state.profiles["CW32L011"] = ProfileRef(
            id="CW32L011", name="CW32L011", hash="abc123")
        events = migrate.state_to_events(state)

        self.assertEqual(len(events), 9)
        self.assertFalse([event for event in events
                          if "profile" in event["op"]])
        self.assertFalse([event for event in events if "profiles" in event])
        device = next(event for event in events if event["id"] == "dev_mcu1")
        self.assertEqual(device["body"]["profile"], "CW32L011")

    def test_empty_settings_emits_no_setting_event(self):
        state = PipelineState(settings={})
        state.devices["dev_a"] = Device(id="dev_a")
        events = migrate.state_to_events(state)
        self.assertEqual([event["op"] for event in events], ["device.add"])

    def test_state_to_events_is_pure(self):
        state = build_state()
        before = state.to_dict()
        events = migrate.state_to_events(state)
        self.assertEqual(state.to_dict(), before)
        events[0]["body"]["label"] = "被改坏"
        self.assertEqual(state.to_dict(), before)

    # ------------------------------------------------------------ events_to_state

    def test_roundtrip_matches_state(self):
        state = build_state(seq=7)
        rebuilt = migrate.events_to_state(migrate.state_to_events(state))
        expected = state.to_dict()
        actual = rebuilt.to_dict()
        expected.pop("seq")
        actual.pop("seq")
        self.assertEqual(actual, expected)

    def test_events_to_state_sorts_by_seq(self):
        # 倒序传入：不按 seq 排序的话 device.update 会先于 add 而 KeyError。
        events = [
            {"op": "device.update", "id": "dev_a",
             "body": {"label": "v2"}, "seq": 2},
            {"op": "device.add", "id": "dev_a",
             "body": {"label": "v1", "driver": "openocd"}, "seq": 1},
        ]
        state = migrate.events_to_state(events)
        self.assertEqual(state.devices["dev_a"].label, "v2")
        self.assertEqual(state.seq, 2)

    def test_events_to_state_skips_non_dict(self):
        state = migrate.events_to_state(
            [None, "x", {"op": "setting.update", "body": {"theme": "dark"}}])
        self.assertEqual(state.settings, {"theme": "dark"})

    def test_events_to_state_replays_history(self):
        state = build_state()
        history = self.new_history()
        migrate.seed_history(history, state)
        rebuilt = migrate.events_to_state(history.history())
        self.assertEqual(rebuilt.to_dict(), history.state.to_dict())

    # ------------------------------------------------------------ seed_history

    def test_seed_history_writes_and_is_idempotent(self):
        state = build_state()
        events = migrate.state_to_events(state)
        history = self.new_history()

        result = migrate.seed_history(history, state)
        self.assertTrue(result["ok"])
        self.assertFalse(result.get("skipped"))
        self.assertEqual(result["seeded"], len(events))
        self.assertEqual(result["seq"], len(events))
        self.assertEqual(history.seq, len(events))
        self.assertEqual(len(history.history()), len(events))
        self.assertEqual({event["actor"] for event in history.history()},
                         {"migrate"})
        self.assertEqual(history.state.to_dict()["devices"],
                         state.to_dict()["devices"])

        # 再 seed 一次：历史非空，直接跳过，不重复写。
        again = migrate.seed_history(history, state)
        self.assertEqual(again, {"ok": True, "skipped": True,
                                 "reason": "history_not_empty",
                                 "seq": len(events)})
        self.assertEqual(history.seq, len(events))
        self.assertEqual(len(history.history()), len(events))

    def test_seed_empty_state_skipped(self):
        history = self.new_history()
        result = migrate.seed_history(history, PipelineState(settings={}))
        self.assertEqual(result, {"ok": True, "skipped": True,
                                  "reason": "empty_state", "seq": 0})
        self.assertEqual(history.seq, 0)
        self.assertEqual(history.history(), [])

    def test_seed_settings_only_state(self):
        history = self.new_history()
        result = migrate.seed_history(
            history, PipelineState(settings={"display_rate": 30}))
        self.assertEqual(result["seeded"], 1)
        self.assertEqual(history.seq, 1)
        self.assertEqual(history.state.settings["display_rate"], 30)

    def test_seed_actor(self):
        history = self.new_history()
        migrate.seed_history(history, build_state(), actor="cli")
        self.assertEqual({event["actor"] for event in history.history()},
                         {"cli"})

    # ------------------------------------------------------------ append / reload

    def test_events_accepted_by_append(self):
        state = build_state()
        events = migrate.state_to_events(state)
        history = self.new_history()

        result = history.append(events, base_seq=0, actor="migrate")
        self.assertTrue(result["ok"])
        self.assertEqual(result["seq"], len(events))
        self.assertEqual([event["seq"] for event in result["events"]],
                         list(range(1, len(events) + 1)))
        self.assertEqual(history.state.to_dict()["signals"],
                         state.to_dict()["signals"])

    def test_seed_survives_reload(self):
        state = build_state()
        history = self.new_history()
        migrate.seed_history(history, state)
        before = history.state.to_dict()

        history.reload()
        self.assertEqual(history.load_errors, [])
        self.assertEqual(history.state.to_dict(), before)
        self.assertEqual(history.seq, len(migrate.state_to_events(state)))

    # ------------------------------------------------------------ 坏节点

    def test_bad_nodes_do_not_crash(self):
        state = PipelineState(settings={})
        state.devices["dev_dict"] = {"id": "dev_dict", "label": "dict 节点"}
        state.signals["sig_none"] = None
        state.filters["flt_plain"] = object()
        state.waves["wav_boom"] = _Boom()
        state.writes["wr_mismatch"] = Write(id="wr_other", device="dev_dict")

        events = migrate.state_to_events(state)
        self.assertEqual([event["op"] for event in events],
                         ["device.add", "signal.add", "filter.add",
                          "wave.add", "write.add"])
        by_id = {event["id"]: event for event in events}
        self.assertEqual(by_id["dev_dict"]["body"], {"label": "dict 节点"})
        self.assertEqual(by_id["sig_none"]["body"], {})
        self.assertEqual(by_id["flt_plain"]["body"], {})
        self.assertEqual(by_id["wav_boom"]["body"], {})
        # id 以状态表的键为准，body 里不再带 id。
        self.assertEqual(by_id["wr_mismatch"]["id"], "wr_mismatch")
        self.assertNotIn("id", by_id["wr_mismatch"]["body"])
        self.assertEqual(by_id["wr_mismatch"]["body"]["device"], "dev_dict")

        # 坏节点退化成空 body 后仍能被 append 接受（按 dataclass 默认值）。
        history = self.new_history()
        result = history.append(events, base_seq=0, actor="migrate")
        self.assertTrue(result["ok"])
        self.assertEqual(history.seq, len(events))

    def test_non_mapping_table_ignored(self):
        state = PipelineState(settings={})
        state.devices = ["not", "a", "table"]
        state.signals = None
        self.assertEqual(migrate.state_to_events(state), [])


if __name__ == "__main__":
    unittest.main()
