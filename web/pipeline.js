/* MotorScope 信号链抽屉（真实 4 层架构视图：信号源 → 机器型号 → MCU型号 → 寄存器/信号）.
 *
 * 从 /api/pipeline 读取实时快照（含 chain + state + runtime + summary）：
 * - 链路总览：按真实绑定展示 信号源/调试器 → 机器型号 → MCU型号 → 寄存器/信号 端到端链路，
 *   支持实时数值、连接/采集健康度、安全不中断连接/断开；
 * - 分层明细：独立检视 信号源、MCU型号、机器型号、寄存器/信号（区分 SFR 寄存器与 RAM 变量）与诊断；
 * - --pipeline-log 模式下保留事件日志编辑与 /api/pipeline/append 保存。
 */
(function () {
  'use strict';

  const TABS = [
    { key: 'topology', label: '链路总览' },
    { key: 'sources', label: '信号源' },
    { key: 'mcus', label: 'MCU' },
    { key: 'machines', label: '机型' },
    { key: 'signals', label: '寄存器/信号' },
    { key: 'diag', label: '诊断' },
  ];

  const STATUS_META = {
    sampling:   { text: '在采',   cls: 'ok' },
    connected:  { text: '已连接', cls: 'info' },
    recovering: { text: '重连中', cls: 'warn' },
    error:      { text: '异常',   cls: 'err' },
    disabled:   { text: '已停用', cls: 'off' },
    idle:       { text: '待连接', cls: 'off' },
    unbound:    { text: '未绑定', cls: 'off' },
  };

  let last = null;
  let open = false;
  let editable = false;
  let activeTab = 'topology';
  let sigCategory = 'all';      // all | register | variable | unresolved
  let sigQuery = '';
  let autoRefresh = true;
  let pollTimer = 0;
  let loading = false;
  let actionHint = '';
  const pendingSourceOps = new Set();
  const drafts = new Map();

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function fmtAddr(v) {
    if (v == null || v === '') return '—';
    try {
      const n = Number(v) >>> 0;
      return '0x' + n.toString(16).toUpperCase().padStart(8, '0');
    } catch (e) {
      return String(v);
    }
  }

  function fmtVal(v, unit) {
    if (v == null || !Number.isFinite(Number(v))) return '—';
    const n = Number(v);
    const abs = Math.abs(n);
    let s;
    if (abs === 0) s = '0';
    else if (abs >= 10000) s = n.toFixed(0);
    else if (abs >= 100) s = n.toFixed(1);
    else if (abs >= 1) s = n.toFixed(2);
    else s = n.toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
    return unit ? `${s} ${unit}` : s;
  }

  function fmtBytes(n) {
    const b = Number(n) || 0;
    if (b >= 1024 * 1024) return (b / (1024 * 1024)).toFixed(1) + ' MB';
    if (b >= 1024) return (b / 1024).toFixed(1) + ' KB';
    return b + ' B';
  }

  function statusPill(status) {
    const m = STATUS_META[status] || STATUS_META.idle;
    return `<span class="pl-pill ${m.cls}">${esc(m.text)}</span>`;
  }

  function categoryBadge(cat) {
    if (cat === 'register') return '<span class="pl-tag reg">寄存器</span>';
    if (cat === 'variable') return '<span class="pl-tag var">信号</span>';
    return '<span class="pl-tag cus">自定义</span>';
  }

  function roleBadges(roles) {
    const r = roles || {};
    const out = [];
    if (r.plot) out.push('<span class="pl-role plot">波</span>');
    if (r.table) out.push('<span class="pl-role tbl">表</span>');
    if (r.write) out.push('<span class="pl-role wr">写</span>');
    if (r.support) out.push('<span class="pl-role sup">辅</span>');
    return out.join('');
  }

  function chainOf(data) {
    if (data && data.chain) return data.chain;
    return {
      sources: [], mcus: [], machines: [], signals: [], links: [],
      capture: { sampler: {}, recorder: {}, cache: {}, writes: 0 },
      counts: {},
    };
  }

  // ---- 可编辑控件（--pipeline-log 模式） ----
  function findNode(id) {
    const st = (last && last.state) || {};
    for (const [table, kind] of [['devices', 'device'], ['signals', 'signal'],
      ['filters', 'filter'], ['waves', 'wave'], ['writes', 'write']]) {
      if (st[table] && st[table][id]) return { kind, node: st[table][id] };
    }
    return null;
  }

  function nodeEditControls(sigItem) {
    if (!editable) return '';
    const st = (last && last.state) || {};
    const sigNode = (st.signals || {})[sigItem.id];
    const fltNode = sigItem.filter_id ? (st.filters || {})[sigItem.filter_id] : null;
    const wavNode = sigItem.wave_id ? (st.waves || {})[sigItem.wave_id] : null;
    const parts = [];
    if (sigNode) {
      const id = esc(sigNode.id);
      const checked = sigNode.enabled === false ? '' : ' checked';
      parts.push(
        `<label class="pl-edit">速率 <input type="number" min="1" max="300" step="1" value="${Number(sigNode.rate) || 100}" data-node="${id}" data-kind="signal" data-field="rate"> Hz</label>` +
        `<label class="pl-edit"><input type="checkbox" data-node="${id}" data-kind="signal" data-field="enabled"${checked}> 启用</label>`
      );
    }
    if (fltNode) {
      const fid = esc(fltNode.id);
      const ops = fltNode.ops || [];
      const scale = (ops.find((o) => o.op === 'scale') || {}).k;
      const offset = (ops.find((o) => o.op === 'offset') || {}).b;
      parts.push(
        `<label class="pl-edit">比例 <input type="number" step="any" value="${scale == null ? 1 : scale}" data-node="${fid}" data-kind="filter" data-field="scale"></label>` +
        `<label class="pl-edit">偏移 <input type="number" step="any" value="${offset == null ? 0 : offset}" data-node="${fid}" data-kind="filter" data-field="offset"></label>` +
        `<label class="pl-edit">单位 <input type="text" value="${esc(fltNode.unit || '')}" data-node="${fid}" data-kind="filter" data-field="unit"></label>`
      );
    }
    if (wavNode) {
      const wid = esc(wavNode.id);
      parts.push(
        `<label class="pl-edit">渲染 <select data-node="${wid}" data-kind="wave" data-field="render">` +
        `<option value="wave"${wavNode.render !== 'table' ? ' selected' : ''}>波形</option>` +
        `<option value="table"${wavNode.render === 'table' ? ' selected' : ''}>表格</option></select></label>`
      );
    }
    return parts.length ? `<div class="pl-edit-row">${parts.join('')}</div>` : '';
  }

  function setDraft(id, kind, field, value) {
    let d = drafts.get(id);
    if (!d) { d = { kind, fields: {} }; drafts.set(id, d); }
    d.fields[field] = value;
    updateDraftBar();
  }

  function updateDraftBar() {
    const bar = document.getElementById('plDraft');
    const btn = document.getElementById('plSave');
    const n = drafts.size;
    if (bar) {
      if (actionHint) {
        bar.textContent = actionHint;
      } else if (editable) {
        bar.textContent = n ? `${n} 个节点待保存（已暂停自动刷新）` : '事件日志模式 · 可编辑';
      } else {
        bar.textContent = autoRefresh ? '实时镜像（每 1.5s 刷新 · 不中断采样）' : '实时镜像（已暂停自动刷新）';
      }
    }
    if (btn) {
      btn.hidden = !editable;
      btn.disabled = !editable || !n;
      btn.textContent = n ? `保存 ${n}` : '保存';
    }
  }

  async function saveDrafts() {
    if (!editable || !drafts.size) return;
    const events = [];
    for (const [id, d] of drafts) {
      const found = findNode(id);
      if (!found) continue;
      const node = found.node;
      const body = {};
      if (d.kind === 'filter') {
        const ops = (node.ops || []).filter((o) => o.op !== 'scale' && o.op !== 'offset');
        const oldScale = (node.ops || []).find((o) => o.op === 'scale');
        const oldOffset = (node.ops || []).find((o) => o.op === 'offset');
        const scale = d.fields.scale != null ? Number(d.fields.scale) : (oldScale ? oldScale.k : 1);
        const offset = d.fields.offset != null ? Number(d.fields.offset) : (oldOffset ? oldOffset.b : 0);
        if (Number.isFinite(scale) && scale !== 1) ops.push({ op: 'scale', k: scale });
        if (Number.isFinite(offset) && offset !== 0) ops.push({ op: 'offset', b: offset });
        body.ops = ops;
        if (d.fields.unit != null) body.unit = String(d.fields.unit);
      } else {
        Object.assign(body, d.fields);
      }
      events.push({ op: d.kind + '.update', id, body });
    }
    if (!events.length) return;
    const btn = document.getElementById('plSave');
    if (btn) { btn.disabled = true; btn.textContent = '保存…'; }
    try {
      const r = await fetch('/api/pipeline/append', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ base_seq: last && last.seq, actor: 'web', events }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        const c = data.conflict || {};
        actionHint = data.code === 'conflict' || c.id
          ? `冲突：${c.id || ''}.${c.path || ''}（服务端 ${JSON.stringify(c.server)}，你 ${JSON.stringify(c.client)}）`
          : (data.error || ('HTTP ' + r.status));
        updateDraftBar();
        return;
      }
      drafts.clear();
      actionHint = '已保存 seq ' + (data.seq != null ? data.seq : '');
      render(data);
      setTimeout(() => { actionHint = ''; updateDraftBar(); }, 2500);
    } catch (e) {
      actionHint = '保存失败：' + (e.message || e);
      updateDraftBar();
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ---- 安全连接 / 断开动作（不中断其它已在线信号源） ----
  async function toggleSourceConnection(sid, currentlyConnected) {
    if (!sid || pendingSourceOps.has(sid)) return;
    pendingSourceOps.add(sid);
    actionHint = currentlyConnected ? `正在断开 ${sid}…` : `正在连接 ${sid}（不影响其它在采源）…`;
    updateDraftBar();
    renderBodyOnly();
    try {
      const url = `/api/sources/${encodeURIComponent(sid)}/${currentlyConnected ? 'disconnect' : 'connect'}`;
      const r = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      const res = await r.json().catch(() => ({}));
      if (!r.ok || res.ok === false) {
        throw new Error(res.error || ('HTTP ' + r.status));
      }
      if (res.unchanged) {
        actionHint = `${sid} 已在线（保持原会话，未中断采样）`;
      } else {
        actionHint = currentlyConnected ? `已断开 ${sid}` : `已连接 ${sid}`;
      }
    } catch (e) {
      actionHint = `${currentlyConnected ? '断开' : '连接'}失败：${e.message || e}`;
    } finally {
      pendingSourceOps.delete(sid);
      await load({ silent: true });
      setTimeout(() => {
        if (!pendingSourceOps.size) { actionHint = ''; updateDraftBar(); }
      }, 3200);
    }
  }

  // ---- 视图 1：链路总览（端到端真实拓扑） ----
  function renderLinkCard(link) {
    const dbg = link.debugger || {};
    const mach = link.machine || null;
    const mcu = link.mcu || null;
    const sigs = link.signals || { total: 0, registers: 0, variables: 0, unresolved: 0, items: [] };
    const accent = link.color || '#22d3ee';
    const busy = pendingSourceOps.has(link.source_id);
    const connBtnText = busy
      ? (dbg.connected ? '断开中…' : '连接中…')
      : (dbg.connected ? '断开' : '连接');

    // Hop 1: 信号源 / 调试器
    const metrics = [];
    if (dbg.connected) {
      metrics.push(`实测 ${Number(dbg.rate_actual || 0).toFixed(1)} / ${Number(dbg.rate || 0).toFixed(0)} Hz`);
      if (dbg.busy_ms) metrics.push(`耗时 ${Number(dbg.busy_ms).toFixed(1)} ms`);
      if (dbg.duty) metrics.push(`占空 ${Math.round(Number(dbg.duty) * 100)}%`);
      if (dbg.drops) metrics.push(`丢点 ${dbg.drops}`);
      if (dbg.recoveries) metrics.push(`恢复 ${dbg.recoveries}`);
    } else {
      metrics.push(`目标 ${Number(dbg.rate || 0).toFixed(0)} Hz`);
      if (dbg.service_running) metrics.push('桥服务在线');
    }
    const dbgMeta = [dbg.endpoint, dbg.iface, dbg.tcl ? 'TCL ' + dbg.tcl : ''].filter(Boolean).join(' · ');

    let hop1 = `<div class="pl-hop">
      <div class="pl-hop-idx">1</div>
      <div class="pl-hop-body">
        <div class="pl-hop-top">
          <span class="pl-hop-k">信号源</span>
          <b class="pl-hop-name">${esc(dbg.label || link.label)}</b>
          <span class="pl-tag kind">${esc(dbg.kind_label || dbg.kind)}</span>
          ${statusPill(link.status)}
          <button class="pl-act-btn ${dbg.connected ? 'off' : 'on'}" data-src-act="${dbg.connected ? 'disconnect' : 'connect'}" data-src-id="${esc(link.source_id)}"${busy ? ' disabled' : ''}>${connBtnText}</button>
        </div>
        <div class="pl-hop-sub">${esc(dbgMeta || '未配置端点')}</div>
        <div class="pl-hop-metrics">${metrics.map((m) => `<span>${esc(m)}</span>`).join('')}${dbg.panel_url ? `<a class="pl-link" href="${esc(dbg.panel_url)}" target="_blank" rel="noopener">面板 ↗</a>` : ''}</div>
        ${dbg.error ? `<div class="pl-hop-err">错误：${esc(dbg.error)}</div>` : ''}
        ${dbg.suspect ? `<div class="pl-hop-warn">可疑读数：${esc(dbg.suspect)}</div>` : ''}
      </div>
    </div>`;

    // Hop 2: 机器型号
    let hop2;
    if (mach) {
      const mMeta = [
        mach.axf ? 'AXF ' + mach.axf : '未绑定 AXF',
        `${(mach.counts && mach.counts.variables) || 0} 变量 / ${(mach.counts && mach.counts.peripherals) || 0} 外设`,
      ].filter(Boolean).join(' · ');
      hop2 = `<div class="pl-hop">
        <div class="pl-hop-idx">2</div>
        <div class="pl-hop-body">
          <div class="pl-hop-top">
            <span class="pl-hop-k">机器型号</span>
            <b class="pl-hop-name">${esc(mach.name || mach.id)}</b>
            ${mach.active ? '<span class="pl-tag act">当前视图</span>' : ''}
            ${link.is_primary ? '<span class="pl-tag pri">主源</span>' : ''}
          </div>
          <div class="pl-hop-sub">${esc(mMeta)}</div>
          ${mach.note ? `<div class="pl-hop-note">${esc(mach.note)}</div>` : ''}
        </div>
      </div>`;
    } else {
      hop2 = `<div class="pl-hop muted">
        <div class="pl-hop-idx">2</div>
        <div class="pl-hop-body">
          <div class="pl-hop-top"><span class="pl-hop-k">机器型号</span><b class="pl-hop-name">未绑定机型</b></div>
          <div class="pl-hop-sub">可在「机型配置」将此信号源绑定到目标机型</div>
        </div>
      </div>`;
    }

    // Hop 3: MCU 型号
    let hop3;
    if (mcu) {
      const chip = mcu.chip;
      const mcuSpecs = [
        mcu.arch_label || mcu.arch,
        mcu.core,
        mcu.target ? 'cfg ' + mcu.target : '',
        mcu.reg_source ? '寄存器表 ' + mcu.reg_source : '',
        mcu.ram || '',
      ].filter(Boolean).join(' · ');
      let chipHtml = '';
      if (chip) {
        const cls = chip.match === false ? 'warn' : (chip.match === true ? 'ok' : 'info');
        const label = chip.detected
          ? `实测 ${chip.detected}${chip.flash_kb ? ' (' + chip.flash_kb + 'KB)' : ''}`
          : (chip.cpuid_hex ? `CPUID ${chip.cpuid_hex}` : '');
        const matchText = chip.match === true ? '✓ 匹配' : (chip.match === false ? '⚠ 不一致' : '');
        if (label || chip.warning) {
          chipHtml = `<div class="pl-chip-row ${cls}">${esc(label)}${matchText ? ' · ' + esc(matchText) : ''}${chip.warning ? ' · ' + esc(chip.warning) : ''}</div>`;
        }
      }
      hop3 = `<div class="pl-hop">
        <div class="pl-hop-idx">3</div>
        <div class="pl-hop-body">
          <div class="pl-hop-top">
            <span class="pl-hop-k">MCU 型号</span>
            <b class="pl-hop-name">${esc(mcu.mcu || '未指定 MCU')}</b>
            <span class="pl-tag arch">${esc(mcu.arch_label || mcu.arch || '')}</span>
          </div>
          <div class="pl-hop-sub">${esc(mcuSpecs || '未配置 target / SVD')}</div>
          ${chipHtml}
        </div>
      </div>`;
    } else {
      hop3 = `<div class="pl-hop muted">
        <div class="pl-hop-idx">3</div>
        <div class="pl-hop-body">
          <div class="pl-hop-top"><span class="pl-hop-k">MCU 型号</span><b class="pl-hop-name">未识别 / 未指定</b></div>
          <div class="pl-hop-sub">请在机型或 MCU 型号库中配置芯片型号与 SVD/target</div>
        </div>
      </div>`;
    }

    // Hop 4: 寄存器 / 信号
    const plan = link.plan;
    const planText = plan && plan.regions
      ? ` · ${plan.regions} 读块 / ${plan.words || 0} 字` + (plan.estimate_ms ? ` (~${Number(plan.estimate_ms).toFixed(1)}ms)` : '')
      : '';
    const sigRows = (sigs.items || []).map((s) => {
      const valText = s.connected
        ? (s.stale ? '陈旧' : fmtVal(s.phys_value, s.unit))
        : '—';
      const valCls = !s.connected ? 'off' : (s.stale ? 'stale' : 'live');
      const addrType = [s.addr_hex || fmtAddr(s.addr), s.type_str].filter(Boolean).join(' · ');
      return `<div class="pl-sig-line${s.resolved ? '' : ' unres'}">
        <div class="pl-sig-l">
          ${categoryBadge(s.category)}
          <span class="pl-sig-name" title="${esc(s.desc || s.symbol)}">${esc(s.name)}</span>
          ${s.peripheral ? `<span class="pl-periph">${esc(s.peripheral)}</span>` : ''}
          ${!s.resolved ? '<span class="pl-tag err">未解析</span>' : ''}
        </div>
        <div class="pl-sig-r">
          <span class="pl-sig-val ${valCls}">${esc(valText)}</span>
          <span class="pl-sig-roles">${roleBadges(s.roles)}</span>
        </div>
        <div class="pl-sig-meta">${esc(addrType)}${s.scale !== 1 || s.offset !== 0 ? ` · ×${s.scale}${s.offset ? (s.offset > 0 ? '+' : '') + s.offset : ''}` : ''}${s.desc ? ' · ' + esc(s.desc) : ''}</div>
        ${nodeEditControls(s)}
      </div>`;
    }).join('');

    const hop4 = `<div class="pl-hop last">
      <div class="pl-hop-idx">4</div>
      <div class="pl-hop-body">
        <div class="pl-hop-top">
          <span class="pl-hop-k">寄存器 / 信号</span>
          <b class="pl-hop-name">${sigs.total} 路</b>
          ${sigs.registers ? `<span class="pl-tag reg">${sigs.registers} 寄存器</span>` : ''}
          ${sigs.variables ? `<span class="pl-tag var">${sigs.variables} 变量</span>` : ''}
          ${sigs.unresolved ? `<span class="pl-tag err">${sigs.unresolved} 未解析</span>` : ''}
        </div>
        <div class="pl-hop-sub">采样列${esc(planText)}</div>
        ${sigRows ? `<div class="pl-sig-list">${sigRows}</div>` : '<div class="pl-empty">该绑定尚未选择采样寄存器或信号。</div>'}
      </div>
    </div>`;

    return `<section class="pl-card" style="--pl-accent:${esc(accent)}">
      ${hop1}${hop2}${hop3}${hop4}
    </section>`;
  }

  function renderCaptureBar(chain) {
    const cap = chain.capture || {};
    const smp = cap.sampler || {};
    const rec = cap.recorder || {};
    const cache = cap.cache || {};
    return `<div class="pl-sec">采集与观测状态</div>
      <div class="pl-cap-grid">
        <div class="pl-cap-box">
          <div class="pl-cap-k">融合采样器 Sampler</div>
          <div class="pl-cap-v">${smp.running ? `${Number(smp.rate_actual || 0).toFixed(1)} Hz` : '空闲'}</div>
          <div class="pl-cap-s">目标 ${Number(smp.rate || 0).toFixed(0)} Hz · 样本 ${(smp.samples || 0).toLocaleString()} · 缓冲 ${smp.history_count || 0} · gen ${smp.generation || 0}</div>
        </div>
        <div class="pl-cap-box">
          <div class="pl-cap-k">录制与缓存</div>
          <div class="pl-cap-v">${rec.active ? `录制中 (${(rec.count || 0).toLocaleString()} 点)` : '未录制'}</div>
          <div class="pl-cap-s">${cache.enabled ? `缓存 ${cache.blocks || 0} 块 · ${fmtBytes(cache.bytes)} · ${cache.sessions || 0} 会话` : '旁路缓存未启用'} · 写入点 ${cap.writes || 0}</div>
        </div>
      </div>`;
  }

  function renderTopology(data) {
    const chain = chainOf(data);
    const links = chain.links || [];
    let html = '';
    if (links.length) {
      html += links.map(renderLinkCard).join('');
    } else {
      html += '<div class="pl-empty-box">当前还没有「信号源 ↔ 机器型号」活动链路。<br>请在「调试器」或「机型配置」中绑定信号源后查看。</div>';
    }

    const idleDebuggers = (chain.sources || []).filter((d) => !(d.bindings && d.bindings.length));
    if (idleDebuggers.length) {
      html += '<div class="pl-sec">空闲信号源（已注册 · 未绑定机型）</div><div class="pl-mini-list">' +
        idleDebuggers.map((d) => `<div class="pl-mini-row">
          <b>${esc(d.label)}</b>
          <span class="pl-tag kind">${esc(d.kind_label || d.kind)}</span>
          <small>${esc([d.endpoint, d.iface].filter(Boolean).join(' · '))}</small>
        </div>`).join('') + '</div>';
    }

    const unboundMachines = (chain.machines || []).filter((m) => !(m.bindings && m.bindings.length));
    if (unboundMachines.length) {
      html += '<div class="pl-sec">未绑定机器型号</div><div class="pl-mini-list">' +
        unboundMachines.map((m) => `<div class="pl-mini-row">
          <b>${esc(m.name || m.id)}</b>
          ${m.mcu ? `<span class="pl-tag arch">${esc(m.mcu)}</span>` : ''}
          <small>${esc([
            m.axf ? 'AXF ' + m.axf : '',
            `${(m.counts && m.counts.variables) || 0} 变量 / ${(m.counts && m.counts.peripherals) || 0} 外设`,
          ].filter(Boolean).join(' · '))}</small>
        </div>`).join('') + '</div>';
    }

    html += renderCaptureBar(chain);
    return html;
  }

  // ---- 视图 2：信号源明细 ----
  function renderSourcesTab(data) {
    const list = chainOf(data).sources || [];
    if (!list.length) return '<div class="pl-empty-box">没有已注册的信号源 / 调试器。</div>';
    return '<div class="pl-list">' + list.map((d) => {
      const binds = (d.bindings || []).map((b) => {
        const busy = pendingSourceOps.has(b.source_id);
        return `<div class="pl-sub-row">
          <span>${esc(b.machine_name || b.machine_id || '未绑机型')}${b.mcu ? ' · ' + esc(b.mcu) : ''} · ${b.signal_count} 路</span>
          ${statusPill(b.status)}
          <button class="pl-act-btn ${b.connected ? 'off' : 'on'}" data-src-act="${b.connected ? 'disconnect' : 'connect'}" data-src-id="${esc(b.source_id)}"${busy ? ' disabled' : ''}>${busy ? '处理中…' : (b.connected ? '断开' : '连接')}</button>
        </div>`;
      }).join('');
      const meta = [d.id, d.endpoint, d.iface, d.tcl ? 'TCL ' + d.tcl : ''].filter(Boolean).join(' · ');
      return `<div class="pl-panel-item">
        <div class="pl-hop-top">
          <b>${esc(d.label)}</b>
          <span class="pl-tag kind">${esc(d.kind_label || d.kind)}</span>
          ${statusPill(d.status)}
        </div>
        <small class="pl-mono">${esc(meta)}</small>
        ${d.connected ? `<div class="pl-hop-metrics"><span>实测 ${Number(d.rate_actual || 0).toFixed(1)} / ${Number(d.rate || 0).toFixed(0)} Hz</span><span>耗时 ${Number(d.busy_ms || 0).toFixed(1)} ms</span><span>丢点 ${d.drops || 0}</span></div>` : ''}
        ${d.error ? `<div class="pl-hop-err">${esc(d.error)}</div>` : ''}
        ${binds || '<div class="pl-empty">空闲，未绑定到任何机器型号</div>'}
      </div>`;
    }).join('') + '</div>';
  }

  // ---- 视图 3：MCU 型号明细 ----
  function renderMcusTab(data) {
    const list = chainOf(data).mcus || [];
    if (!list.length) return '<div class="pl-empty-box">MCU 型号库为空。</div>';
    return '<div class="pl-list">' + list.map((m) => {
      const meta = [
        m.arch_label || m.arch,
        m.core,
        m.target ? 'target: ' + m.target : '',
        m.reg_source ? '寄存器表: ' + m.reg_source : '无 SVD/寄存器表',
        m.peripherals_count ? `${m.peripherals_count} 外设` : '',
        m.ram,
      ].filter(Boolean).join(' · ');
      const chips = (m.detected_chips || []).map((c) => {
        const cls = c.match === false ? 'warn' : (c.match === true ? 'ok' : 'info');
        const txt = [
          c.machine_id ? `[${c.machine_id}]` : '',
          c.detected ? `实测 ${c.detected}` : (c.cpuid_hex ? `CPUID ${c.cpuid_hex}` : ''),
          c.flash_kb ? `${c.flash_kb}KB Flash` : '',
          c.match === true ? '✓ 匹配' : (c.match === false ? '⚠ 不一致' : ''),
          c.warning || '',
        ].filter(Boolean).join(' · ');
        return `<div class="pl-chip-row ${cls}">${esc(txt)}</div>`;
      }).join('');
      const used = (m.machines || []).length
        ? `<div class="pl-used">使用机型：${m.machines.map((x) => `<span class="pl-tag">${esc(x)}</span>`).join(' ')}</div>`
        : '<div class="pl-empty">暂无机器型号引用</div>';
      return `<div class="pl-panel-item">
        <div class="pl-hop-top">
          <b>${esc(m.mcu)}</b>
          <span class="pl-tag arch">${esc(m.arch_label || m.arch)}</span>
          ${m.detected_chips && m.detected_chips.length ? '<span class="pl-pill ok">硬件已识别</span>' : ''}
        </div>
        <small class="pl-mono">${esc(meta)}</small>
        ${m.note ? `<div class="pl-hop-note">${esc(m.note)}</div>` : ''}
        ${chips}
        ${used}
      </div>`;
    }).join('') + '</div>';
  }

  // ---- 视图 4：机器型号明细 ----
  function renderMachinesTab(data) {
    const list = chainOf(data).machines || [];
    if (!list.length) return '<div class="pl-empty-box">暂无机器型号配置。</div>';
    return '<div class="pl-list">' + list.map((m) => {
      const meta = [
        m.mcu ? 'MCU ' + m.mcu : '未指定 MCU',
        m.target ? 'cfg ' + m.target : '',
        m.axf ? 'AXF ' + m.axf : '无 AXF',
        m.svd ? 'SVD ' + m.svd : (m.table ? '表 ' + m.table : ''),
        `${(m.counts && m.counts.variables) || 0} 变量 / ${(m.counts && m.counts.peripherals) || 0} 外设`,
      ].filter(Boolean).join(' · ');
      const binds = (m.bindings || []).map((b) => `<div class="pl-sub-row">
        <span>${esc(b.debugger_label || b.debugger_id)} (${esc(b.endpoint)}) · ${b.register_count} 寄存器 / ${b.variable_count} 变量</span>
        ${statusPill(b.status)}
      </div>`).join('');
      return `<div class="pl-panel-item">
        <div class="pl-hop-top">
          <b>${esc(m.name || m.id)}</b>
          ${m.active ? '<span class="pl-tag act">当前视图</span>' : ''}
          ${statusPill(m.status)}
        </div>
        <small class="pl-mono">${esc(meta)}</small>
        ${m.note ? `<div class="pl-hop-note">${esc(m.note)}</div>` : ''}
        ${binds || '<div class="pl-empty">未绑定信号源</div>'}
      </div>`;
    }).join('') + '</div>';
  }

  // ---- 视图 5：寄存器 / 信号明细 ----
  function renderSignalsTab(data) {
    const all = chainOf(data).signals || [];
    const q = sigQuery.trim().toLowerCase();
    const filtered = all.filter((s) => {
      if (sigCategory === 'register' && s.category !== 'register') return false;
      if (sigCategory === 'variable' && s.category !== 'variable') return false;
      if (sigCategory === 'unresolved' && s.resolved) return false;
      if (q) {
        const hay = [s.name, s.symbol, s.addr_hex, s.peripheral, s.machine_name,
          s.mcu, s.debugger_label, s.desc, s.unit].join(' ').toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const cReg = all.filter((s) => s.category === 'register').length;
    const cVar = all.filter((s) => s.category === 'variable').length;
    const cUnres = all.filter((s) => !s.resolved).length;

    const filterBar = `<div class="pl-filter-bar">
      <div class="pl-pills">
        <button class="pl-fbtn${sigCategory === 'all' ? ' on' : ''}" data-sig-cat="all">全部 ${all.length}</button>
        <button class="pl-fbtn${sigCategory === 'register' ? ' on' : ''}" data-sig-cat="register">寄存器 ${cReg}</button>
        <button class="pl-fbtn${sigCategory === 'variable' ? ' on' : ''}" data-sig-cat="variable">变量信号 ${cVar}</button>
        <button class="pl-fbtn${sigCategory === 'unresolved' ? ' on' : ''}" data-sig-cat="unresolved">未解析 ${cUnres}</button>
      </div>
      <input id="plSigSearch" class="pl-search" type="search" placeholder="筛选名称 / 寄存器 / 地址 / MCU / 机型…" value="${esc(sigQuery)}">
    </div>`;

    if (!filtered.length) {
      return filterBar + '<div class="pl-empty-box">没有匹配的寄存器或信号。</div>';
    }
    const rows = filtered.map((s) => {
      const valText = s.connected ? (s.stale ? '陈旧' : fmtVal(s.phys_value, s.unit)) : '—';
      const valCls = !s.connected ? 'off' : (s.stale ? 'stale' : 'live');
      const pathStr = [s.debugger_label, s.machine_name, s.mcu].filter(Boolean).join(' → ');
      const meta = [
        s.addr_hex || fmtAddr(s.addr),
        s.type_str,
        `${Number(s.rate || 0).toFixed(0)} Hz`,
        s.scale !== 1 ? `×${s.scale}` : '',
        s.offset ? `${s.offset > 0 ? '+' : ''}${s.offset}` : '',
        s.unit ? `[${s.unit}]` : '',
      ].filter(Boolean).join(' · ');
      return `<div class="pl-panel-item${s.resolved ? '' : ' unres'}">
        <div class="pl-sig-line">
          <div class="pl-sig-l">
            ${categoryBadge(s.category)}
            <b class="pl-sig-name">${esc(s.name)}</b>
            ${s.peripheral ? `<span class="pl-periph">${esc(s.peripheral)}</span>` : ''}
            ${!s.resolved ? '<span class="pl-tag err">未解析</span>' : ''}
          </div>
          <div class="pl-sig-r">
            <span class="pl-sig-val ${valCls}">${esc(valText)}</span>
            <span class="pl-sig-roles">${roleBadges(s.roles)}</span>
          </div>
        </div>
        <small class="pl-mono">${esc(meta)}</small>
        <div class="pl-hop-note">${esc(pathStr)}${s.desc ? ' · ' + esc(s.desc) : ''}</div>
        ${nodeEditControls(s)}
      </div>`;
    }).join('');
    return filterBar + '<div class="pl-list">' + rows + '</div>';
  }

  // ---- 视图 6：诊断 / 编译计划 / 原始快照 ----
  function renderDiagTab(data) {
    const rt = (data && data.runtime) || {};
    const errs = rt.errors || [], warns = rt.warnings || [];
    const readers = rt.readers || [];
    const line = (e, kind) => `<div class="pl-diag ${kind}"><code>${esc(e.code || kind)}</code> ${esc(e.path || '')}<br>${esc(e.message || '')}</div>`;

    let html = renderCaptureBar(chainOf(data));
    html += '<div class="pl-sec">编译诊断</div>';
    if (!errs.length && !warns.length) {
      html += '<div class="pl-ok">信号链编译通过，没有错误或警告。</div>';
    } else {
      if (errs.length) html += `<div class="pl-sec">错误 ${errs.length}</div>` + errs.slice(0, 12).map((e) => line(e, 'err')).join('');
      if (warns.length) html += `<div class="pl-sec">警告 ${warns.length}</div>` + warns.slice(0, 12).map((e) => line(e, 'warn')).join('');
    }
    if (readers.length) {
      html += '<div class="pl-sec">合并读区间计划（Readers）</div><div class="pl-list">' +
        readers.map((r) => {
          const words = (r.regions || []).reduce((acc, x) => acc + (Number(x.words) || 0), 0);
          const regs = (r.regions || []).map((x) => `${fmtAddr(x.addr)}(${x.words}w)`).join(', ');
          return `<div class="pl-panel-item">
            <b>${esc(r.device)} @ ${Number(r.rate || 0).toFixed(0)} Hz</b>
            <small class="pl-mono">${(r.signals || []).length} 信号 · ${(r.regions || []).length} 块 / ${words} 字 · ${esc(regs)}</small>
          </div>`;
        }).join('') + '</div>';
    }
    html += '<div class="pl-sec">摘要快照</div><pre class="pl-json">' +
      esc(JSON.stringify({ seq: data && data.seq, mode: data && data.mode, counts: chainOf(data).counts, summary: data && data.summary }, null, 2)) + '</pre>';
    return html;
  }

  // ---- 渲染主入口 ----
  function renderBodyOnly() {
    const root = document.getElementById('plBody');
    if (!root || !last) return;
    // 保留滚动位置与搜索框焦点
    const prevScroll = root.scrollTop;
    const activeEl = document.activeElement;
    const keepSearch = activeEl && activeEl.id === 'plSigSearch';
    const selStart = keepSearch ? activeEl.selectionStart : null;
    const selEnd = keepSearch ? activeEl.selectionEnd : null;

    let html = '';
    if (activeTab === 'topology') html = renderTopology(last);
    else if (activeTab === 'sources') html = renderSourcesTab(last);
    else if (activeTab === 'mcus') html = renderMcusTab(last);
    else if (activeTab === 'machines') html = renderMachinesTab(last);
    else if (activeTab === 'signals') html = renderSignalsTab(last);
    else html = renderDiagTab(last);

    root.innerHTML = html;
    root.scrollTop = prevScroll;
    if (keepSearch) {
      const inp = document.getElementById('plSigSearch');
      if (inp) {
        inp.focus();
        if (selStart != null && selEnd != null) {
          try { inp.setSelectionRange(selStart, selEnd); } catch (e) {}
        }
      }
    }
  }

  function render(data) {
    last = data;
    editable = !!(data && data.mode === 'log');
    const chain = chainOf(data);
    const cnt = chain.counts || {};
    const smp = (chain.capture && chain.capture.sampler) || {};
    const rt = (data && data.runtime) || {};
    const valid = rt.valid !== false;

    const kicker = document.querySelector('.pl-kicker');
    if (kicker) kicker.textContent = editable ? 'SIGNAL CHAIN · EDIT' : 'SIGNAL CHAIN · LIVE';
    const topBtn = document.getElementById('btnPipeline');
    if (topBtn) topBtn.title = editable ? '信号链（可编辑）' : '信号链（信号源 / MCU / 机型 / 寄存器）';

    const metaEl = document.getElementById('plMeta');
    if (metaEl) {
      const online = cnt.debuggers_online || 0;
      const totalDbg = cnt.debuggers || 0;
      const errs = (rt.errors || []).length;
      const warns = (rt.warnings || []).length;
      metaEl.innerHTML =
        `<span class="pl-chip ${online ? 'ok' : ''}">信号源 ${online}/${totalDbg} 在线</span>` +
        `<span class="pl-chip">MCU ${cnt.mcus || 0}</span>` +
        `<span class="pl-chip">机型 ${cnt.machines || 0}</span>` +
        `<span class="pl-chip">寄存器 ${cnt.registers || 0} · 变量 ${cnt.variables || 0}</span>` +
        (smp.running ? `<span class="pl-chip ok">${Number(smp.rate_actual || 0).toFixed(1)} Hz</span>` : '') +
        (errs ? `<span class="pl-chip err">${errs} 错误</span>`
          : (warns ? `<span class="pl-chip warn">${warns} 告警</span>`
            : `<span class="pl-chip ${valid ? 'ok' : 'err'}">链路有效</span>`));
    }

    const tabsEl = document.getElementById('plTabs');
    if (tabsEl) {
      tabsEl.innerHTML = TABS.map((t) =>
        `<button class="pl-tab${activeTab === t.key ? ' on' : ''}" data-pl-tab="${t.key}">${esc(t.label)}</button>`
      ).join('');
    }

    renderBodyOnly();
    updateDraftBar();
  }

  function setBusy(b) {
    const btn = document.getElementById('plRefresh');
    if (btn) { btn.disabled = !!b; btn.textContent = b ? '读取…' : '刷新'; }
  }

  async function load(opts) {
    if (loading) return;
    const silent = !!(opts && opts.silent);
    if (!silent) drafts.clear();
    const box = document.getElementById('plBody');
    if (box && !last) box.innerHTML = '<div class="pl-empty-box">读取 /api/pipeline …</div>';
    loading = true;
    if (!silent) setBusy(true);
    try {
      const r = await fetch('/api/pipeline', { cache: 'no-store' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const data = await r.json();
      render(data);
    } catch (e) {
      if (!silent && box) {
        box.innerHTML = `<div class="pl-diag err">读取 /api/pipeline 失败：${esc(e.message || e)}</div>`;
      }
    } finally {
      loading = false;
      if (!silent) setBusy(false);
    }
  }

  function syncPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = 0; }
    const btn = document.getElementById('plAuto');
    if (btn) {
      btn.classList.toggle('on', autoRefresh);
      btn.textContent = autoRefresh ? '实时开' : '实时关';
    }
    if (!open || !autoRefresh) return;
    pollTimer = setInterval(() => {
      if (!open || !autoRefresh || drafts.size || pendingSourceOps.size) return;
      const ae = document.activeElement;
      if (ae && ae.closest && ae.closest('#plDrawer') && (ae.tagName === 'INPUT' || ae.tagName === 'SELECT')) return;
      load({ silent: true });
    }, 1500);
  }

  function openDrawer() {
    try { window.MSPanels?.close?.(); } catch (e) {}
    open = true;
    const el = document.getElementById('plDrawer');
    if (el) el.classList.add('open');
    load();
    syncPolling();
  }

  function closeDrawer() {
    open = false;
    const el = document.getElementById('plDrawer');
    if (el) el.classList.remove('open');
    syncPolling();
  }

  function build() {
    if (document.getElementById('plDrawer')) return;
    const actions = document.getElementById('topActions');
    if (!actions) return;

    const btn = document.createElement('button');
    btn.id = 'btnPipeline';
    btn.className = 'btn';
    btn.title = '信号链（信号源 / MCU / 机型 / 寄存器）';
    btn.setAttribute('aria-label', '信号链');
    btn.innerHTML = '<svg viewBox="0 0 24 24"><path d="M4 6h6m4 0h6M4 12h6m4 0h6M4 18h6m4 0h6"/></svg><span class="btn-label">链路</span>';
    btn.addEventListener('click', () => (open ? closeDrawer() : openDrawer()));
    const first = actions.firstElementChild;
    actions.insertBefore(btn, first || null);

    const style = document.createElement('style');
    style.textContent = `
      .pl-drawer{position:fixed;z-index:70;top:58px;right:0;bottom:0;width:min(560px,95vw);
        background:linear-gradient(180deg,#0b1424,#09101d);border-left:1px solid #1b2a44;
        box-shadow:-24px 0 48px rgba(0,0,0,.48);transform:translateX(102%);transition:transform .18s ease;
        display:flex;flex-direction:column;color:#dbe7f5;font-family:var(--sans,"Segoe UI","Microsoft YaHei",sans-serif)}
      .pl-drawer.open{transform:translateX(0)}
      .pl-head{display:flex;align-items:flex-start;gap:10px;padding:14px 16px 8px}
      .pl-kicker{font:10px var(--mono,Consolas,monospace);letter-spacing:.14em;color:#7c93b0}
      .pl-head h2{margin:2px 0 0;font-size:16.5px;font-weight:600}
      .pl-actions{margin-left:auto;display:flex;gap:6px}
      .pl-actions button{background:transparent;border:1px solid #243753;color:#9db1c9;border-radius:7px;
        padding:4px 9px;font:11px inherit;cursor:pointer}
      .pl-actions button:hover{color:#dbe7f5;border-color:#355582}
      .pl-actions button.on{color:#34d399;border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.08)}
      .pl-meta{display:flex;gap:5px;flex-wrap:wrap;padding:0 16px 9px}
      .pl-chip{font:10.5px var(--mono,Consolas,monospace);color:#9db1c9;border:1px solid #1b2a44;
        border-radius:999px;padding:2px 8px;background:rgba(255,255,255,.02)}
      .pl-chip.ok{color:#34d399;border-color:rgba(52,211,153,.32);background:rgba(52,211,153,.06)}
      .pl-chip.warn{color:#f59e0b;border-color:rgba(245,158,11,.32);background:rgba(245,158,11,.06)}
      .pl-chip.err{color:#fb4d67;border-color:rgba(251,77,103,.38);background:rgba(251,77,103,.08)}
      .pl-tabs{display:flex;gap:4px;padding:0 16px 9px;border-bottom:1px solid #16243b;flex-wrap:wrap}
      .pl-tab{background:transparent;border:1px solid transparent;color:#8fa6c2;border-radius:7px;
        padding:4px 9px;font:11.5px inherit;cursor:pointer}
      .pl-tab:hover{color:#dbe7f5;background:rgba(255,255,255,.03)}
      .pl-tab.on{color:#e6f4ff;background:rgba(34,211,238,.12);border-color:rgba(34,211,238,.36)}
      .pl-body{flex:1 1 auto;overflow:auto;padding:12px 14px 24px}
      .pl-body::-webkit-scrollbar{width:8px}.pl-body::-webkit-scrollbar-thumb{background:#1a2b45;border-radius:8px}
      .pl-card{border:1px solid #1d2f4d;border-left:3px solid var(--pl-accent,#22d3ee);border-radius:10px;
        background:rgba(13,24,42,.72);padding:10px 12px;margin-bottom:12px}
      .pl-hop{display:flex;gap:10px;position:relative;padding-bottom:10px}
      .pl-hop:not(.last)::before{content:"";position:absolute;left:10px;top:24px;bottom:0;width:1px;
        background:linear-gradient(180deg,rgba(148,175,209,.45),rgba(148,175,209,.14))}
      .pl-hop.last{padding-bottom:0}
      .pl-hop.muted{opacity:.72}
      .pl-hop-idx{width:21px;height:21px;border-radius:50%;flex:0 0 auto;display:grid;place-items:center;
        font:10.5px var(--mono,Consolas,monospace);color:#b7cbe2;border:1px solid #2b4266;background:#0a1322;margin-top:1px}
      .pl-hop-body{flex:1 1 auto;min-width:0}
      .pl-hop-top{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
      .pl-hop-k{font:10px var(--mono,Consolas,monospace);color:#7b92af;letter-spacing:.04em}
      .pl-hop-name{font-size:12.5px;font-weight:600;color:#e4effa}
      .pl-hop-sub{margin-top:2px;font:10.5px var(--mono,Consolas,monospace);color:#90a7c4;word-break:break-all}
      .pl-hop-note{margin-top:2px;font-size:10.5px;color:#7f96b3}
      .pl-hop-metrics{margin-top:4px;display:flex;gap:8px;flex-wrap:wrap;font:10.5px var(--mono,Consolas,monospace);color:#a9bfd8}
      .pl-hop-err{margin-top:5px;padding:5px 8px;border-radius:6px;border:1px solid rgba(251,77,103,.32);
        background:rgba(251,77,103,.08);color:#f5a3b2;font-size:10.5px;word-break:break-word}
      .pl-hop-warn{margin-top:5px;padding:5px 8px;border-radius:6px;border:1px solid rgba(245,158,11,.3);
        background:rgba(245,158,11,.08);color:#f1cf8e;font-size:10.5px}
      .pl-chip-row{margin-top:5px;padding:4px 7px;border-radius:6px;font:10.5px var(--mono,Consolas,monospace);border:1px solid #223654}
      .pl-chip-row.ok{color:#6ee7b7;border-color:rgba(52,211,153,.3);background:rgba(52,211,153,.06)}
      .pl-chip-row.warn{color:#fbbf24;border-color:rgba(245,158,11,.35);background:rgba(245,158,11,.08)}
      .pl-chip-row.info{color:#7dd3fc;border-color:rgba(56,189,248,.3);background:rgba(56,189,248,.06)}
      .pl-link{color:#38bdf8;text-decoration:none;font-size:10.5px}.pl-link:hover{text-decoration:underline}
      .pl-act-btn{margin-left:auto;border-radius:6px;padding:2px 8px;font:10.5px inherit;cursor:pointer;border:1px solid #2c4366}
      .pl-act-btn.on{color:#6ee7b7;border-color:rgba(52,211,153,.42);background:rgba(52,211,153,.1)}
      .pl-act-btn.on:hover{background:rgba(52,211,153,.2)}
      .pl-act-btn.off{color:#f5a3b2;border-color:rgba(251,77,103,.38);background:rgba(251,77,103,.08)}
      .pl-act-btn.off:hover{background:rgba(251,77,103,.16)}
      .pl-act-btn:disabled{opacity:.5;cursor:default}
      .pl-pill{font-size:10px;padding:1px 7px;border-radius:999px;border:1px solid #243753;color:#93a9c5}
      .pl-pill.ok{color:#34d399;border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.08)}
      .pl-pill.info{color:#38bdf8;border-color:rgba(56,189,248,.35);background:rgba(56,189,248,.08)}
      .pl-pill.warn{color:#f59e0b;border-color:rgba(245,158,11,.35);background:rgba(245,158,11,.08)}
      .pl-pill.err{color:#fb4d67;border-color:rgba(251,77,103,.4);background:rgba(251,77,103,.09)}
      .pl-pill.off{color:#8196b2}
      .pl-tag{font:9.5px var(--mono,Consolas,monospace);padding:1px 5px;border-radius:4px;border:1px solid #233652;color:#9eb3cc}
      .pl-tag.kind{color:#93c5fd;border-color:rgba(147,197,253,.28)}
      .pl-tag.arch{color:#c4b5fd;border-color:rgba(196,181,253,.3)}
      .pl-tag.act{color:#34d399;border-color:rgba(52,211,153,.32)}
      .pl-tag.pri{color:#38bdf8;border-color:rgba(56,189,248,.32)}
      .pl-tag.reg{color:#fbbf24;border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.07)}
      .pl-tag.var{color:#22d3ee;border-color:rgba(34,211,238,.32);background:rgba(34,211,238,.06)}
      .pl-tag.cus{color:#c084fc;border-color:rgba(192,132,252,.32)}
      .pl-tag.err{color:#fb4d67;border-color:rgba(251,77,103,.38);background:rgba(251,77,103,.08)}
      .pl-sig-list{margin-top:6px;display:flex;flex-direction:column;gap:5px}
      .pl-sig-line{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 8px;
        padding:5px 7px;border-radius:7px;background:rgba(8,15,28,.65);border:1px solid #192943}
      .pl-sig-line.unres{border-color:rgba(245,158,11,.35)}
      .pl-sig-l{display:flex;align-items:center;gap:5px;min-width:0;flex:1 1 auto}
      .pl-sig-name{font:11.5px var(--mono,Consolas,monospace);color:#d7e5f5;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
      .pl-periph{font:9.5px var(--mono,Consolas,monospace);color:#e2c07d;opacity:.85}
      .pl-sig-r{display:flex;align-items:center;gap:6px;flex:0 0 auto}
      .pl-sig-val{font:11.5px var(--mono,Consolas,monospace);font-weight:600}
      .pl-sig-val.live{color:#6ee7b7}.pl-sig-val.stale{color:#f59e0b}.pl-sig-val.off{color:#647a96}
      .pl-sig-roles{display:inline-flex;gap:3px}
      .pl-role{font:9.5px inherit;padding:0 4px;border-radius:3px;border:1px solid #243753;color:#9eb3cc}
      .pl-role.plot{color:#22d3ee;border-color:rgba(34,211,238,.35)}
      .pl-role.tbl{color:#93c5fd;border-color:rgba(147,197,253,.35)}
      .pl-role.wr{color:#f472b6;border-color:rgba(244,114,182,.4)}
      .pl-sig-meta{width:100%;font:10px var(--mono,Consolas,monospace);color:#7c93b0;word-break:break-all}
      .pl-sec{margin:13px 2px 6px;font:10px var(--mono,Consolas,monospace);letter-spacing:.1em;color:#7e95b3;text-transform:uppercase}
      .pl-mini-list{display:flex;flex-direction:column;gap:5px}
      .pl-mini-row{display:flex;align-items:center;gap:7px;flex-wrap:wrap;padding:6px 9px;border-radius:8px;
        border:1px solid #182740;background:rgba(14,24,42,.48);font-size:11.5px}
      .pl-mini-row small{color:#869db9;font:10px var(--mono,Consolas,monospace)}
      .pl-cap-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}
      .pl-cap-box{padding:8px 10px;border-radius:8px;border:1px solid #1b2c47;background:rgba(12,22,38,.6)}
      .pl-cap-k{font-size:10px;color:#7e95b3}
      .pl-cap-v{margin-top:2px;font:13px var(--mono,Consolas,monospace);font-weight:600;color:#dbe7f5}
      .pl-cap-s{margin-top:3px;font:10px var(--mono,Consolas,monospace);color:#869db9;line-height:1.45}
      .pl-list{display:flex;flex-direction:column;gap:7px}
      .pl-panel-item{padding:9px 10px;border-radius:9px;border:1px solid #1b2c47;background:rgba(13,24,42,.62)}
      .pl-panel-item.unres{border-color:rgba(245,158,11,.35)}
      .pl-mono{display:block;margin-top:3px;font:10px var(--mono,Consolas,monospace);color:#8ca3c0;word-break:break-all}
      .pl-sub-row{margin-top:6px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding-top:6px;
        border-top:1px dashed #1a2b44;font-size:11px;color:#bdd0e6}
      .pl-used{margin-top:5px;font-size:10.5px;color:#8fa6c2;display:flex;gap:4px;flex-wrap:wrap;align-items:center}
      .pl-filter-bar{display:flex;flex-direction:column;gap:7px;margin-bottom:9px}
      .pl-pills{display:flex;gap:5px;flex-wrap:wrap}
      .pl-fbtn{background:transparent;border:1px solid #223552;color:#93a9c5;border-radius:999px;padding:3px 9px;font:11px inherit;cursor:pointer}
      .pl-fbtn.on{color:#e6f4ff;border-color:rgba(34,211,238,.45);background:rgba(34,211,238,.14)}
      .pl-search{width:100%;box-sizing:border-box;background:#0a1322;border:1px solid #223552;border-radius:7px;
        color:#dbe7f5;padding:6px 9px;font:11.5px inherit}
      .pl-search:focus{outline:none;border-color:#22d3ee}
      .pl-empty{color:#7c93b0;font-size:11px;padding:5px 2px}
      .pl-empty-box{color:#8fa6c2;font-size:12px;line-height:1.6;padding:18px 14px;text-align:center;
        border:1px dashed #223552;border-radius:9px;background:rgba(11,20,36,.4)}
      .pl-ok{margin:0 2px;padding:8px 10px;border:1px solid rgba(52,211,153,.24);border-radius:8px;
        background:rgba(52,211,153,.05);color:#8fd9bd;font-size:11px}
      .pl-diag{margin:0 0 6px;padding:7px 9px;border-radius:7px;border:1px solid #1b2a44;
        color:#a9bdd6;font-size:10.5px;line-height:1.55}
      .pl-diag code{font-family:var(--mono,Consolas,monospace);color:#9fd8e8}
      .pl-diag.err{border-color:rgba(251,77,103,.32);background:rgba(251,77,103,.06);color:#f0a9b5}
      .pl-diag.warn{border-color:rgba(245,158,11,.28);background:rgba(245,158,11,.05);color:#e8c88d}
      .pl-json{margin:0 2px;padding:8px 10px;border:1px solid #1b2a44;border-radius:7px;background:rgba(0,0,0,.22);
        color:#9db1c9;font:9.5px/1.55 var(--mono,Consolas,monospace);overflow:auto;max-height:200px}
      .pl-foot{display:flex;align-items:center;gap:8px;padding:9px 16px;border-top:1px solid #1b2a44;background:rgba(8,13,23,.6)}
      .pl-foot span{font-size:10.5px;color:#869db9;flex:1 1 auto;line-height:1.45}
      .pl-foot button{background:rgba(34,211,238,.12);border:1px solid rgba(34,211,238,.45);color:#bdf0fa;border-radius:7px;padding:5px 12px;font:11.5px inherit;cursor:pointer}
      .pl-foot button:disabled{opacity:.4;cursor:default}
      .pl-edit-row{width:100%;display:flex;flex-wrap:wrap;gap:6px;margin-top:4px;padding-top:4px;border-top:1px dashed #1a2b44}
      .pl-edit{display:inline-flex;align-items:center;gap:4px;font-size:10.5px;color:#9db1c9}
      .pl-edit input[type=number],.pl-edit input[type=text],.pl-edit select{width:62px;background:#0a1322;border:1px solid #243753;border-radius:5px;color:#dbe7f5;font:10.5px var(--mono,Consolas,monospace);padding:2px 4px}
      .pl-edit input[type=text]{width:48px}
      .pl-edit input[type=checkbox]{accent-color:#22d3ee}
      @media(max-width:720px){.pl-drawer{top:52px;width:100vw}.pl-cap-grid{grid-template-columns:1fr}}
    `;
    document.head.appendChild(style);

    const drawer = document.createElement('aside');
    drawer.id = 'plDrawer';
    drawer.className = 'pl-drawer';
    drawer.innerHTML = `
      <div class="pl-head">
        <div><div class="pl-kicker">SIGNAL CHAIN · LIVE</div><h2>信号链</h2></div>
        <div class="pl-actions">
          <button id="plAuto" class="on" title="开启/暂停自动刷新">实时开</button>
          <button id="plRefresh">刷新</button>
          <button id="plClose" title="关闭">×</button>
        </div>
      </div>
      <div class="pl-meta" id="plMeta"></div>
      <div class="pl-tabs" id="plTabs"></div>
      <div class="pl-body" id="plBody"></div>
      <div class="pl-foot"><span id="plDraft">实时镜像</span><button id="plSave" hidden disabled>保存</button></div>`;
    document.body.appendChild(drawer);

    document.getElementById('plClose').addEventListener('click', closeDrawer);
    document.getElementById('plRefresh').addEventListener('click', () => load());
    document.getElementById('plAuto').addEventListener('click', () => {
      autoRefresh = !autoRefresh;
      syncPolling();
      updateDraftBar();
    });
    document.getElementById('plSave').addEventListener('click', saveDrafts);

    drawer.addEventListener('click', (e) => {
      const tabBtn = e.target.closest('[data-pl-tab]');
      if (tabBtn) {
        activeTab = tabBtn.dataset.plTab || 'topology';
        if (last) render(last);
        return;
      }
      const catBtn = e.target.closest('[data-sig-cat]');
      if (catBtn) {
        sigCategory = catBtn.dataset.sigCat || 'all';
        renderBodyOnly();
        return;
      }
      const actBtn = e.target.closest('[data-src-act]');
      if (actBtn) {
        const sid = actBtn.dataset.srcId;
        const act = actBtn.dataset.srcAct;
        toggleSourceConnection(sid, act === 'disconnect');
      }
    });

    document.getElementById('plBody').addEventListener('input', (e) => {
      if (e.target && e.target.id === 'plSigSearch') {
        sigQuery = e.target.value || '';
        renderBodyOnly();
      }
    });

    document.getElementById('plBody').addEventListener('change', (e) => {
      const el = e.target.closest('[data-node]');
      if (!el) return;
      const id = el.dataset.node, kind = el.dataset.kind, field = el.dataset.field;
      let value = el.type === 'checkbox' ? el.checked : el.value;
      if (field === 'rate' || field === 'scale' || field === 'offset') value = Number(value);
      setDraft(id, kind, field, value);
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && open) closeDrawer();
    });
  }

  window.MSPipeline = {
    open: openDrawer,
    close: closeDrawer,
    refresh: () => load(),
    isOpen: () => open,
  };

  function boot() {
    build();
    if (location.hash === '#pipeline') setTimeout(openDrawer, 350);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
