#!/usr/bin/env node
/* Web 基座/机型视图纯逻辑单测（不依赖 DOM）。
 *
 * 运行：node tests/js/layers.test.js
 */
'use strict';

const assert = require('assert');
const path = require('path');
const L = require(path.join(__dirname, '..', '..', 'web', 'layers.js'));

let passed = 0;
function test(name, fn) {
  try {
    fn();
    passed += 1;
    console.log('ok   - ' + name);
  } catch (e) {
    console.error('FAIL - ' + name);
    console.error(e && e.stack || e);
    process.exitCode = 1;
  }
}

function eq(a, b, msg) {
  assert.deepStrictEqual(a, b, msg);
}

test('sourceLive：仿真/在线 openocd/断线/关闭', () => {
  eq(L.sourceLive({ kind: 'sim' }), true);
  eq(L.sourceLive({ kind: 'openocd', connected: true }), true);
  eq(L.sourceLive({ kind: 'openocd', running: true }), true);
  eq(L.sourceLive({ kind: 'openocd', connected: false }), false);
  eq(L.sourceLive({ kind: 'attach', connected: true }), true);
  eq(L.sourceLive({ kind: 'attach', connected: false }), false);
  eq(L.sourceLive({ kind: 'sim', enabled: false }), false);
  eq(L.sourceLive(null), false);
});

test('anyLiveSource：多源里任一在线即可，不只看 legacy primary', () => {
  const st = {
    source: { kind: 'openocd', connected: false },
    sources: [
      { id: 'a', kind: 'openocd', connected: false },
      { id: 'b', kind: 'attach', connected: true },
    ],
  };
  eq(L.anyLiveSource(st), true);
  eq(L.anyLiveSource({ source: { kind: 'openocd', connected: false }, sources: [] }), false);
});

test('shouldFollowServer：空白页面也必须跟随在线服务端', () => {
  const st = {
    sources: [{ id: 's', kind: 'openocd', connected: true }],
    sampler: { history: 0, error: '' },
  };
  const plan = L.shouldFollowServer(st, [{ key: 's::a' }]);
  eq(plan.follow, true);
  eq(plan.active, true);
});

test('shouldFollowServer：只在历史里也跟随，没有任何东西才下发本地', () => {
  const historyOnly = { sources: [], sampler: { history: 12, error: '' } };
  eq(L.shouldFollowServer(historyOnly, [{ key: 's::a' }]).follow, true);
  const empty = { sources: [], sampler: { history: 0, error: '' } };
  eq(L.shouldFollowServer(empty, [{ key: 's::a' }]).follow, false);
  eq(L.shouldFollowServer(empty, []).follow, false);
});

test('shouldFollowServer：采样器报错时不算 active，但有历史仍跟随', () => {
  const st = {
    sources: [{ id: 's', kind: 'openocd', connected: true }],
    sampler: { history: 5, error: 'boom' },
  };
  const plan = L.shouldFollowServer(st, [{ key: 's::a' }]);
  eq(plan.active, false);
  eq(plan.follow, true);
});

test('mayPushConfig：空采样集默认禁止，显式允许才放行', () => {
  eq(L.mayPushConfig([], false), false);
  eq(L.mayPushConfig([], true), true);
  eq(L.mayPushConfig([{ key: 's::a' }], false), true);
});

test('debuggerId：serial / TCL 端点 / 仿真身份与服务端一致', () => {
  eq(L.debuggerId({ kind: 'openocd', connection: { serial: '002B0031' } }),
    'dap:002b0031');
  eq(L.debuggerId({ kind: 'attach', connection: { host: '127.0.0.1', port: 6767 } }),
    'tcl:127.0.0.1:6767');
  eq(L.debuggerId({ id: 'speed', kind: 'sim' }), 'sim:speed');
});

test('bindingOf / machineBindings：机型↔调试器分组', () => {
  const b = L.bindingOf({
    id: 'speed', profile: 'SPEED', kind: 'openocd',
    connection: { serial: 'AA' }, rate: 200, connected: true, signals: 3,
  });
  eq(b.machine, 'SPEED');
  eq(b.debugger, 'dap:aa');
  eq(b.connected, true);
  const map = L.machineBindings(
    [{ id: 'SPEED' }, { id: 'N32G003' }],
    [
      { id: 'speed', profile: 'SPEED', kind: 'openocd', connection: { serial: 'AA' } },
      { id: 'free', profile: '', kind: 'sim' },
    ],
  );
  eq(map.get('SPEED').length, 1);
  eq(map.get('N32G003').length, 0);
  eq(map.get('').length, 1);
});

test('sourceIdsForMachine：同机型多颗调试器一起批量开关', () => {
  const sources = [
    { id: 's1', machine: 'SPEED', kind: 'openocd' },
    { id: 's2', machine: 'SPEED', kind: 'sim' },
    { id: 's3', machine: 'LKS32-FOC', kind: 'openocd' },
    { id: 'free', profile: '', kind: 'sim' },
  ];
  eq(L.machineKey(sources[0]), 'SPEED');
  eq(L.sourceIdsForMachine(sources, 's1'), ['s1', 's2']);
  eq(L.sourceIdsForMachine(sources, 's2'), ['s1', 's2']);
  eq(L.sourceIdsForMachine(sources, 's3'), ['s3']);
  eq(L.sourceIdsForMachine(sources, 'free'), ['free']);
  eq(L.sourceIdsForMachine(sources, 'missing'), ['missing']);
});

test('machineCardModel：同机型多绑定时每个绑定都出现在卡里（与 chips 一致）', () => {
  // 现场问题：CH906A 有两条绑定（ch906a + tcl"），source-chips 平铺都显示，
  // 机型卡却只渲染第一个 → "TCL 源"一边有一边没有。
  const profiles = [{ id: 'CH906A', name: 'CH906A', mcu: 'CH906A', variables: 14 }];
  const sources = [
    { id: 'ch906a', label: 'CH906A', kind: 'attach', machine: 'CH906A',
      connected: true, connection: { host: '127.0.0.1', port: 6767 } },
    { id: 'tcl', label: 'TCL 源', kind: 'attach', machine: 'CH906A',
      connected: false, connection: { host: '127.0.0.1', port: 6767 } },
    { id: 'lks', label: 'lks07x', kind: 'openocd', machine: 'lks07x_Project' },
  ];
  const cards = L.machineCardModel(profiles, sources, { activeMachine: 'CH906A' });
  eq(cards.length, 2, '一个登记机型 + 一个未登记机型');
  const ch = cards.find((c) => c.prof && c.prof.id === 'CH906A');
  eq(ch.bindings.map((b) => b.id), ['ch906a', 'tcl'], '两条绑定都在卡里');
  const lks = cards.find((c) => !c.prof);
  eq(lks.bindings.map((b) => b.id), ['lks'], '未登记机型的调试器单独一张卡');
});

test('machineCardModel：绑定是原始对象（label/enabled/error 保留，与 chips 同名）', () => {
  // 回归：曾用 bindingOf 摘要，丢掉 label → 卡片显示 id、chips 显示 label，
  // 两边“不同名”。渲染需要原始 source 的全部字段。
  const profiles = [{ id: 'CH906A' }];
  const sources = [
    { id: 'ch906a', label: 'CH906A', kind: 'attach', machine: 'CH906A',
      enabled: false, error: '', connected: false, color: '#f59e0b' },
    { id: 'tcl', label: 'TCL 源', kind: 'attach', machine: 'CH906A',
      enabled: true, error: 'boom', connected: true },
  ];
  const cards = L.machineCardModel(profiles, sources, {});
  const labels = cards[0].bindings.map((b) => b.label);
  eq(labels, ['CH906A', 'TCL 源'], '卡片上的名字必须与 chips 一致');
  eq(cards[0].bindings[0].enabled, false, '原始字段保留（enabled）');
  eq(cards[0].bindings[1].error, 'boom');
});

test('machineCardModel：无绑定机型也占一张卡（不静默消失）', () => {
  const profiles = [{ id: 'A' }, { id: 'B' }];
  const sources = [{ id: 's1', label: 's1', machine: 'A' }];
  const cards = L.machineCardModel(profiles, sources, { activeMachine: 'B' });
  const byId = Object.fromEntries(cards.map((c) => [c.prof.id, c]));
  eq(byId.A.bindings.length, 1);
  eq(byId.B.bindings.length, 0, 'B 没有绑定也要有卡（提示未绑定）');
  // 当前机型 B 排最前
  eq(cards[0].prof.id, 'B');
});

console.log('\n' + passed + ' js tests passed');
