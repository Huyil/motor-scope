#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""切换通道集合时历史数据按信号身份重排，而不是整段清空。"""
import os
import sys
import unittest
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import scope_server  # noqa: E402


def sig(name, addr=0x20000000, size=4):
    return scope_server.Signal({"id": name, "addr": addr, "size": size})


class RemapHelperTest(unittest.TestCase):
    def test_new_channel_gets_none_and_order_follows_new_signals(self):
        a, b = sig("a"), sig("b")
        c = sig("c", 0x20000010)
        rows = [[1.0, [10, 20]], [2.0, [11, 21]]]
        out = scope_server._remap_history_rows(rows, [a, b], [c, b])
        self.assertEqual(out, [[1.0, [None, 20]], [2.0, [None, 21]]])

    def test_reorder_keeps_values(self):
        a, b = sig("a"), sig("b")
        rows = [[1.0, [10, 20]]]
        out = scope_server._remap_history_rows(rows, [a, b], [b, a])
        self.assertEqual(out, [[1.0, [20, 10]]])

    def test_same_key_but_new_address_not_reused(self):
        a = sig("a")
        rows = [[1.0, [10]]]
        out = scope_server._remap_history_rows(rows, [a], [sig("a", 0x20000010)])
        self.assertEqual(out, [[1.0, [None]]])

    def test_empty_rows(self):
        self.assertEqual(scope_server._remap_history_rows([], [sig("a")], [sig("b")]), [])

    def test_empty_new_signals(self):
        out = scope_server._remap_history_rows([[1.0, [10]]], [sig("a")], [])
        self.assertEqual(out, [[1.0, []]])


class SamplerSetSignalsTest(unittest.TestCase):
    def test_set_signals_preserves_history(self):
        a, b = sig("a"), sig("b")
        c = sig("c", 0x20000010)
        sampler = scope_server.Sampler(scope_server.Hub())
        sampler.signals = [a, b]
        sampler._sig_key = tuple(scope_server._signal_slot_key(s) for s in (a, b))
        sampler.history = deque([[1.0, [10, 20]], [2.0, [11, 21]]])
        before = sampler.generation
        sampler.set_signals([c, b], 100.0)
        self.assertEqual(list(sampler.history),
                         [[1.0, [None, 20]], [2.0, [None, 21]]])
        self.assertGreater(sampler.generation, before)

    def test_set_signals_clears_when_no_channels(self):
        a = sig("a")
        sampler = scope_server.Sampler(scope_server.Hub())
        sampler.signals = [a]
        sampler._sig_key = (scope_server._signal_slot_key(a),)
        sampler.history = deque([[1.0, [10]]])
        sampler.set_signals([], 100.0)
        self.assertEqual(list(sampler.history), [])


if __name__ == "__main__":
    unittest.main()
