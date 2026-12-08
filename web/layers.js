/* MotorScope 分层模型的前端纯逻辑。
 *
 * 这里只放**不碰 DOM、不碰网络**的判定，方便用 node 直接跑单测：
 *   - 调试器身份 / 绑定摘要（与服务端 debugger_identity 对齐）
 *   - “页面连接时应该跟随服务端还是下发本地配置”
 *   - “空采样集是否允许下发”
 *
 * 真正的状态迁移仍在 app.js（受 DOM/SSE 生命周期影响），但决策规则在这里
 * 唯一化，避免页面里散落多份 if/else 再次把机型/调试器/页面绑死。
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.MSLayers = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  // 一个输入源（绑定）是否正在采样。字段兼容 /api/status 的 legacy source
  // 和 /api/sources 的 source status。
  function sourceLive(src) {
    if (!src || src.enabled === false) return false;
    const kind = String(src.kind || '');
    if (kind === 'sim') return true;
    if (kind === 'openocd') {
      if (src.connected === false) return false;
      // legacy status 用 running 表示 openocd 进程；多源 status 用 connected。
      return src.connected === true || src.running === true;
    }
    if (kind === 'attach') return src.connected !== false;
    return src.connected === true;
  }

  // 多源时代，“服务端是否正在采”不能只看 legacy primary。
  function anyLiveSource(status) {
    if (!status) return false;
    const list = Array.isArray(status.sources) ? status.sources : [];
    if (list.some(sourceLive)) return true;
    return sourceLive(status.source);
  }

  // 页面连接（SSE hello / 刷新 / 新标签）时应不应该跟随服务端采样集。
  // 只要服务端有活源或还有历史，就必须跟随；本地 rows 为空也不能反过来
  // 下发默认/空配置。
  function shouldFollowServer(status, sharedSignals, opts) {
    const shared = Array.isArray(sharedSignals) ? sharedSignals : [];
    const active = anyLiveSource(status) &&
      !(status && status.sampler && status.sampler.error);
    const history = Number((status && status.sampler && status.sampler.history) || 0) > 0;
    return {
      follow: !!(shared.length && (active || history)),
      active: !!active,
      history: !!history,
      hasShared: shared.length > 0,
    };
  }

  // 空采样集保护：新标签页/空白视图不能把后台正在采的通道清空。
  function mayPushConfig(signals, allowEmpty) {
    return !!(signals && signals.length) || !!allowEmpty;
  }

  // 调试器身份（与 scope_server.debugger_identity 对齐）。
  function debuggerId(src) {
    if (!src) return '';
    const kind = String(src.kind || 'openocd').toLowerCase();
    const conn = src.connection || {};
    if (kind === 'openocd') {
      const serial = String(conn.serial || '').trim();
      if (serial) return 'dap:' + serial.toLowerCase();
      const parts = ['openocd', 'iface', 'target']
        .map((k) => String(conn[k] || '').trim());
      return 'ocd:' + parts.join('|');
    }
    if (kind === 'attach') {
      const host = String(conn.host || '127.0.0.1').trim() || '127.0.0.1';
      const port = Number(conn.port) || 0;
      return 'tcl:' + host + ':' + port;
    }
    if (kind === 'sim') return 'sim:' + String(src.id || 'default');
    return kind + ':' + String(src.id || '');
  }

  // 绑定摘要：机型 ↔ 调试器。
  function bindingOf(src) {
    if (!src) return null;
    return {
      id: String(src.id || ''),
      machine: String(src.machine || src.profile || ''),
      debugger: String(src.debugger || debuggerId(src)),
      kind: String(src.kind || ''),
      rate: Number(src.rate) || 0,
      connected: sourceLive(src),
      signals: Number(src.signals) || 0,
    };
  }

  // 一个源属于哪个机型（兼容 machine/profile 字段）。
  function machineKey(src) {
    return String((src && (src.machine || src.profile)) || '');
  }

  // 同一机型可能绑定多颗调试器：给出这批源 id，用于“按机型批量隐藏波形”。
  // 找不到机器型归属时退化为源自身。
  function sourceIdsForMachine(sources, sid) {
    const list = Array.isArray(sources) ? sources : [];
    const key = String(sid || '');
    const src = list.find((x) => String((x && x.id) || '') === key);
    const mid = machineKey(src);
    if (!mid) return key ? [key] : [];
    const ids = list.filter((x) => machineKey(x) === mid)
      .map((x) => String(x.id));
    return ids.length ? ids : (key ? [key] : []);
  }

  // 机型卡的模型：机型 -> 绑定列表（与 source-chips 用同一份绑定数据）。
  // 这是“前后对得上”的关键：chips 平铺每个绑定，机型卡按机型分组，
  // 但两者遍历的是同一个 machineBindings 结果，谁都不会漏掉谁。
  function machineCardModel(profiles, sources, opts) {
    const o = opts || {};
    const activeMachine = String(o.activeMachine || '');
    // 注意：这里返回**原始 source 对象**（不是 bindingOf 摘要）。
    // 渲染需要 label/enabled/error/recovering/color/tcl/panel_url 等字段；
    // 用摘要会丢 label，卡片显示 id、chips 显示 label，两边就对不上。
    const byMachine = new Map();
    for (const src of sources || []) {
      if (!src) continue;
      const mid = String(src.machine || src.profile || '');
      if (!mid) continue;
      if (!byMachine.has(mid)) byMachine.set(mid, []);
      byMachine.get(mid).push(src);
    }
    const known = new Set();
    for (const m of profiles || []) {
      const id = String((m && m.id) || '');
      if (id) known.add(id);
    }
    const out = [];
    for (const prof of profiles || []) {
      const pid = String((prof && prof.id) || '');
      if (!pid) continue;
      out.push({ prof, bindings: byMachine.get(pid) || [] });
    }
    // 机型不明/未绑定机型的调试器也各占一张卡（保持可见，不静默吞掉）
    for (const src of sources || []) {
      if (!src) continue;
      const mid = String(src.machine || src.profile || '');
      if (mid && known.has(mid)) continue;
      out.push({ prof: null, bindings: [src] });
    }
    const rank = (card) => {
      if (card.prof && String(card.prof.id) === activeMachine) return 0;
      if (card.bindings.some((b) => b.connected)) return 1;
      if (card.bindings.length) return 2;
      return 3;
    };
    out.sort((a, b) => rank(a) - rank(b));
    return out;
  }

  // 机型 -> [绑定] 分组；未绑定机型的调试器归到 ''。
  function machineBindings(machines, sources) {
    const out = new Map();
    for (const m of machines || []) {
      const id = String((m && m.id) || '');
      if (id) out.set(id, []);
    }
    for (const src of sources || []) {
      const b = bindingOf(src);
      if (!b) continue;
      if (!out.has(b.machine)) out.set(b.machine, []);
      out.get(b.machine).push(b);
    }
    return out;
  }

  return {
    sourceLive,
    anyLiveSource,
    shouldFollowServer,
    mayPushConfig,
    debuggerId,
    bindingOf,
    machineBindings,
    machineCardModel,
    machineKey,
    sourceIdsForMachine,
  };
});
