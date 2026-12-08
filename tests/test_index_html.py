#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""web/index.html 结构校验：标签必须配对，且骨架层级不能错。

现场踩过：手改 float-panel 时漏了一个 ``</label>`` / 多了一个 ``</div>``，
浏览器把后面所有内容挤到 ``#layout`` 外面，表现为“sidebar 不在最左边”。
这类错误 JS 语法检查发现不了，所以在单测里用 HTML 解析器守住。
"""
from __future__ import annotations

import os
import unittest
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INDEX = os.path.join(ROOT, "web", "index.html")

VOID = {"meta", "link", "input", "br", "img", "hr", "source", "path",
        "circle", "rect", "svg", "wbr", "col", "area", "base", "embed",
        "param", "track", "polyline", "line"}


class _Checker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list = []
        self.errors: list = []
        self.tree: dict = {}

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        a = dict(attrs)
        ident = a.get("id")
        if ident:
            # (父链 tag 名, 自身出现行)，用于断言骨架层级与顺序
            self.tree[ident] = ([t for t, _ in self.stack], self.getpos()[0])
        self.stack.append((tag, self.getpos()))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self.errors.append(
                    "</%s> at %s 关掉了未闭合的 %s"
                    % (tag, self.getpos(), [t for t, _ in self.stack[i + 1:]]))
                del self.stack[i:]
                return
        self.errors.append("多余的 </%s> at %s" % (tag, self.getpos()))


def _parse():
    c = _Checker()
    with open(INDEX, encoding="utf-8") as f:
        c.feed(f.read())
    return c


class IndexHtmlStructureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.c = _parse()

    def test_all_tags_balanced(self):
        self.assertEqual(self.c.errors, [], "\n".join(self.c.errors))
        self.assertEqual(self.c.stack, [], "有未闭合标签: %s" % self.c.stack)

    def test_skeleton_layout(self):
        tree = self.c.tree
        for key in ("topbar", "layout", "sidebar", "main"):
            self.assertIn(key, tree, "缺少 #%s" % key)
        parents = {k: tree[k][0] for k in tree}
        pos = {k: tree[k][1] for k in tree}
        # sidebar 与 main 必须是 #layout 的直接子元素（否则 sidebar 不在最左）
        self.assertEqual(parents["layout"][-1:], ["div"], "#layout 应在 #app 内")
        self.assertEqual(parents["sidebar"][-2:], ["div", "div"],
                         "sidebar 父链应为 #app > #layout > #sidebar")
        self.assertEqual(parents["main"][-2:], ["div", "div"],
                         "main 父链应为 #app > #layout > #main")
        # 出现顺序：topbar < layout < sidebar < main
        self.assertLess(pos["topbar"], pos["layout"])
        self.assertLess(pos["layout"], pos["sidebar"])
        self.assertLess(pos["sidebar"], pos["main"])

    def test_float_panels_are_siblings_inside_main(self):
        tree = self.c.tree
        for pid in ("panelProject", "panelSource", "panelSourceAdd",
                    "panelSample", "panelAnalysis"):
            self.assertIn(pid, tree, "缺少面板 %s" % pid)
            parents = tree[pid][0]
            self.assertEqual(parents[-3:], ["div", "div", "main"],
                             "%s 必须是 #layout > #main 的直接子元素，实际父链 %s"
                             % (pid, parents))

    def test_machine_card_structure(self):
        with open(INDEX, encoding="utf-8") as f:
            pass  # 卡片是 JS 渲染，结构由 JS 源码保证（下方断言）
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertNotIn("mc-bind-tag", js, "绑定栏不应再有名字标签")
        self.assertIn('data-mc-act="machine"', js, "机型面板必须由独立「机型」按钮打开")
        self.assertIn("togglePanel('project')", js)

    def test_topbar_has_no_conn_pill_or_rate_mini(self):
        # 按需求移除：顶栏连接胶囊与采样率小模块（调试器入口在机型卡/机型面板）
        with open(INDEX, encoding="utf-8") as f:
            html = f.read()
        for gone in ("connPill", "connText", "connDev", "connRate",
                     "rateMini", "rateMiniHz", "rateMiniPts"):
            self.assertNotIn('id="%s"' % gone, html, "顶栏不应再有 %s" % gone)

    def test_machine_panel_two_columns(self):
        with open(INDEX, encoding="utf-8") as f:
            html = f.read()
        self.assertIn('machine-split', html)
        self.assertIn('id="machineList"', html)
        self.assertIn('class="machine-list"', html)
        # 面板里不再用卡片网格（主页的 #machineCards 保留）
        self.assertNotIn('id="machineList" class="machine-grid"', html)

    def test_debugger_panel_has_no_target(self):
        with open(INDEX, encoding="utf-8") as f:
            html = f.read()
        # target 属于机型：调试器面板里不能再出现 target 下拉
        self.assertNotIn('id="inpTarget"', html)
        self.assertNotIn('id="srcAddTarget"', html)
        self.assertIn('id="inpMachineTarget"', html, "target 应在机型配置面板")
        # 调试器面板自己的元素
        start = html.index('id="panelSource"')
        end = html.index("</section>", start)
        panel = html[start:end]
        self.assertIn('id="inpIface"', panel)
        self.assertIn('id="dbgSerial"', panel)
        # 调试器面板不再提供“绑定机型”入口（只能机型绑定调试器）
        self.assertNotIn('id="dbgMachine"', panel)
        self.assertIn('id="dbgBound"', panel, "应只读显示被哪些机型绑定")
        # 调试器编辑器里不允许有 target 下拉（target 属于机型 / MCU 型号库）；
        # MCU 型号库的 target cfg 是合法配置项，单独检查 dbgEditor 范围。
        import re
        start_ed = panel.index('id="dbgEditor"')
        end_ed = panel.index('id="mcuEditor"', start_ed)
        editor = panel[start_ed:end_ed]
        target_selects = re.findall(r'<select[^>]*id="([^"]*)"', editor)
        self.assertFalse([i for i in target_selects if "target" in i.lower()],
                         "调试器编辑器不应有 target 下拉: %s" % target_selects)
        self.assertIn('id="mcuTarget"', panel, "MCU 型号库应有 target cfg")


if __name__ == "__main__":
    unittest.main()
