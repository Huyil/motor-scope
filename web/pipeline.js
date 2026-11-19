/* Pipeline v5 只读预览抽屉.
 *
 * 不改动 app.js 的状态与渲染：只从 /api/pipeline 拉一份快照，
 * 在右侧抽屉里按 6 级展示。后续 P4 再把它换成可编辑的检视器。
 */
(function () {
  'use strict';

  const STAGES = [
    { key: 'device', num: '1', title: '设备输入', sub: '调试器 / 示波器 / 仿真' },
    { key: 'signal', num: '2', title: '信号接入', sub: '采样点：符号 / 地址 / 速率' },
    { key: 'filter', num: '3', title: '信号筛选', sub: '换算 / 滤波 / 派生' },
    { key: 'wave', num: '4', title: '波形输出', sub: '波形 / 表格' },
    { key: 'write', num: '5', title: '写入控制', sub: '写回设备的值' },
    { key: 'record', num: '6', title: '记录与观测', sub: '录制 / 变更历史' },
  ];

  let last = null;
  let open = false;
  let editable = false;
  const drafts = new Map();

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function fmtAddr(v) {
    if (v == null || v === '') return '—';
    try { return '0x' + Number(v).toString(16).toUpperCase(); } catch (e) { return String(v); }
  }

  function stageRows(data) {
    const s = (data && data.summary) || {};
    const d = s.device || {}, g = s.signal || {}, f = s.filter || {};
    const w = s.wave || {}, wr = s.write || {};
    const out = {};
    out.device = {
      n: d.total || 0,
      text: `${d.total || 0} 台 · ${d.enabled || 0} 启用` +
        (d.drivers && d.drivers.length ? ` · ${d.drivers.join(' / ')}` : ''),
      pill: (d.total || 0) ? 'ok' : 'off',
      pillText: (d.total || 0) ? '已编译' : '空',
    };
    out.signal = {
      n: g.total || 0,
      text: `${g.total || 0} 路 · ${g.bound || 0} 已绑定 · ${g.unresolved || 0} 未绑定`,
      pill: (g.unresolved || 0) ? 'warn' : ((g.total || 0) ? 'ok' : 'off'),
      pillText: (g.unresolved || 0) ? `${g.unresolved} 待处理` : ((g.total || 0) ? '已绑定' : '空'),
    };
    out.filter = {
      n: f.total || 0, text: `${f.total || 0} 个 · ${f.enabled || 0} 启用`,
      pill: (f.total || 0) ? 'ok' : 'off', pillText: (f.total || 0) ? '已编译' : '空',
    };
    out.wave = {
      n: w.total || 0, text: `${w.total || 0} 条 · ${w.enabled || 0} 启用`,
      pill: (w.total || 0) ? 'ok' : 'off', pillText: (w.total || 0) ? '已编译' : '空',
    };
    out.write = {
      n: wr.total || 0, text: `${wr.total || 0} 个 · ${wr.enabled || 0} 启用`,
      pill: (wr.total || 0) ? 'ok' : 'off', pillText: (wr.total || 0) ? '已编译' : '空',
    };
    out.record = {
      n: 0, text: '录制 / 变更历史在 P3 接入',
      pill: 'off', pillText: '未接入',
    };
    return out;
  }

  function nodeControls(kind, node) {
    if (!editable) return '';
    const id = esc(node.id);
    const checked = node.enabled === false ? '' : ' checked';
    if (kind === 'device') {
      return `<label class="pl-edit"><input type="checkbox" data-node="${id}" data-kind="device" data-field="enabled"${checked}> 启用</label>`;
    }
    if (kind === 'signal') {
      return `<label class="pl-edit">速率 <input type="number" min="1" max="300" step="1" value="${Number(node.rate) || 100}" data-node="${id}" data-kind="signal" data-field="rate"> Hz</label>` +
        `<label class="pl-edit"><input type="checkbox" data-node="${id}" data-kind="signal" data-field="enabled"${checked}> 启用</label>`;
    }
    if (kind === 'filter') {
      const ops = node.ops || [];
      const scale = (ops.find((o) => o.op === 'scale') || {}).k;
      const offset = (ops.find((o) => o.op === 'offset') || {}).b;
      return `<label class="pl-edit">比例 <input type="number" step="any" value="${scale == null ? 1 : scale}" data-node="${id}" data-kind="filter" data-field="scale"></label>` +
        `<label class="pl-edit">偏移 <input type="number" step="any" value="${offset == null ? 0 : offset}" data-node="${id}" data-kind="filter" data-field="offset"></label>` +
        `<label class="pl-edit">单位 <input type="text" value="${esc(node.unit || '')}" data-node="${id}" data-kind="filter" data-field="unit"></label>`;
    }
    if (kind === 'wave') {
      return `<label class="pl-edit">渲染 <select data-node="${id}" data-kind="wave" data-field="render">` +
        `<option value="wave"${node.render !== 'table' ? ' selected' : ''}>波形</option>` +
        `<option value="table"${node.render === 'table' ? ' selected' : ''}>表格</option></select></label>` +
        `<label class="pl-edit"><input type="checkbox" data-node="${id}" data-kind="wave" data-field="enabled"${checked}> 启用</label>`;
    }
    return '';
  }

  function detail(kind, state) {
    const rows = [];
    if (kind === 'device') {
      for (const d of Object.values(state.devices || {})) {
        const conn = d.connection || {};
        rows.push([d.label || d.id, [
          d.id, d.driver, d.profile ? 'profile=' + d.profile : '',
          conn.serial ? 'S/N ' + conn.serial : '',
          d.enabled === false ? 'disabled' : '',
        ].filter(Boolean).join(' · '), nodeControls('device', d)]);
      }
    } else if (kind === 'signal') {
      for (const s of Object.values(state.signals || {})) {
        const dev = (state.devices || {})[s.device];
        rows.push([s.label || s.symbol || s.id, [
          s.id, dev ? dev.label : s.device, fmtAddr(s.addr),
          `${s.rate || 0} Hz`, s.resolved === false ? '未绑定' : '',
        ].filter(Boolean).join(' · '), nodeControls('signal', s)]);
      }
    } else if (kind === 'filter') {
      for (const f of Object.values(state.filters || {})) {
        const ops = (f.ops || []).map((o) => o.op + (o.k != null ? '(' + o.k + ')' : '')).join(' → ');
        rows.push([f.id, [f.inputs.join(', '), ops, f.unit, 'v' + (f.version || 1)].filter(Boolean).join(' · '), nodeControls('filter', f)]);
      }
    } else if (kind === 'wave') {
      for (const w of Object.values(state.waves || {})) {
        rows.push([w.id, [w.render, w.pane, w.axis, (w.inputs || []).join(', ')].filter(Boolean).join(' · '), nodeControls('wave', w)]);
      }
    } else if (kind === 'write') {
      for (const w of Object.values(state.writes || {})) {
        rows.push([w.label || w.id, [w.id, w.device, fmtAddr(w.addr), (w.encode || {}).type || ''].filter(Boolean).join(' · '), '']);
      }
    }
    if (!rows.length) return '<div class="pl-empty">这一级还没有节点。</div>';
    return '<div class="pl-list">' + rows.map(([name, meta, ctrl]) =>
      `<div class="pl-item"><b>${esc(name)}</b><small>${esc(meta)}</small>${ctrl || ''}</div>`).join('') + '</div>';
  }

  function findNode(id) {
    const st = (last && last.state) || {};
    for (const [table, kind] of [['devices', 'device'], ['signals', 'signal'],
      ['filters', 'filter'], ['waves', 'wave'], ['writes', 'write']]) {
      if (st[table] && st[table][id]) return { kind, node: st[table][id] };
    }
    return null;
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
      bar.textContent = editable
        ? (n ? `${n} 个节点待保存` : '可编辑 · 无修改')
        : '只读（启动加 --pipeline-log 可编辑）';
    }
    if (btn) {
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
        const msg = data.code === 'conflict' || c.id
          ? `冲突：${c.id || ''}.${c.path || ''}（服务端 ${JSON.stringify(c.server)}，你 ${JSON.stringify(c.client)}）`
          : (data.error || ('HTTP ' + r.status));
        const bar = document.getElementById('plDraft');
        if (bar) bar.textContent = msg;
        return;
      }
      drafts.clear();
      render(data);
    } catch (e) {
      const bar = document.getElementById('plDraft');
      if (bar) bar.textContent = '保存失败：' + (e.message || e);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function runtimeBlock(data) {
    const rt = (data && data.runtime) || {};
    const errs = rt.errors || [], warns = rt.warnings || [];
    if (!errs.length && !warns.length) {
      return '<div class="pl-ok">编译通过，没有错误或警告。</div>';
    }
    const line = (e, kind) => `<div class="pl-diag ${kind}"><code>${esc(e.code || kind)}</code> ${esc(e.path || '')}<br>${esc(e.message || '')}</div>`;
    return (errs.length ? `<div class="pl-sec">错误 ${errs.length}</div>` + errs.slice(0, 8).map((e) => line(e, 'err')).join('') : '') +
      (warns.length ? `<div class="pl-sec">警告 ${warns.length}</div>` + warns.slice(0, 8).map((e) => line(e, 'warn')).join('') : '');
  }

  function render(data) {
    last = data;
    editable = !!(data && data.mode === 'log');
    const kicker = document.querySelector('.pl-kicker');
    if (kicker) kicker.textContent = editable ? 'PIPELINE V5 · EDIT' : 'PIPELINE V5 · READ ONLY';
    const topBtn = document.getElementById('btnPipeline');
    if (topBtn) topBtn.title = editable ? '信号链（可编辑）' : '信号链（只读预览）';
    const root = document.getElementById('plBody');
    if (!root) return;
    const rows = stageRows(data);
    const state = (data && data.state) || {};
    const mode = data && data.mode === 'log' ? '事件日志' : '实时推导';
    const seq = data && data.seq != null ? data.seq : '—';
    const valid = data && data.summary && data.summary.valid !== false;

    document.getElementById('plMeta').innerHTML =
      `<span class="pl-chip">seq ${esc(seq)}</span>` +
      `<span class="pl-chip">${esc(mode)}</span>` +
      `<span class="pl-chip ${valid ? 'ok' : 'err'}">${valid ? 'Runtime 有效' : 'Runtime 有错误'}</span>` +
      `<span class="pl-chip">${Object.keys(state.devices || {}).length} 设备 / ${Object.keys(state.signals || {}).length} 信号</span>`;

    let html = '<div class="pl-chain">';
    for (const st of STAGES) {
      const r = rows[st.key] || {};
      html += `<div class="pl-row" data-kind="${st.key}">
        <span class="pl-num">${st.num}</span>
        <div class="pl-main">
          <div class="pl-title">${st.title}<em>${st.key}</em></div>
          <div class="pl-sub">${esc(r.text || '')}</div>
        </div>
        <span class="pl-pill ${r.pill || 'off'}">${esc(r.pillText || '')}</span>
        <span class="pl-chev">›</span>
      </div>
      <div class="pl-detail" data-detail="${st.key}" hidden>${detail(st.key, state)}</div>`;
    }
    html += '</div>';
    html += '<div class="pl-sec">诊断</div>' + runtimeBlock(data);
    html += '<div class="pl-sec">快照</div><pre class="pl-json">' +
      esc(JSON.stringify({ seq: data && data.seq, summary: data && data.summary }, null, 2)) + '</pre>';
    root.innerHTML = html;
    updateDraftBar();
  }

  function setBusy(b) {
    const btn = document.getElementById('plRefresh');
    if (btn) { btn.disabled = !!b; btn.textContent = b ? '读取…' : '刷新'; }
  }

  async function load() {
    drafts.clear();
    const box = document.getElementById('plBody');
    if (box && !last) box.innerHTML = '<div class="pl-empty">读取 /api/pipeline …</div>';
    setBusy(true);
    try {
      const r = await fetch('/api/pipeline', { cache: 'no-store' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const data = await r.json();
      render(data);
    } catch (e) {
      if (box) box.innerHTML = `<div class="pl-diag err">读取 /api/pipeline 失败：${esc(e.message || e)}</div>`;
    } finally {
      setBusy(false);
    }
  }

  function openDrawer() {
    open = true;
    const el = document.getElementById('plDrawer');
    if (el) el.classList.add('open');
    load();
  }

  function closeDrawer() {
    open = false;
    const el = document.getElementById('plDrawer');
    if (el) el.classList.remove('open');
  }

  function build() {
    if (document.getElementById('plDrawer')) return;
    const actions = document.getElementById('topActions');
    if (!actions) return;

    const btn = document.createElement('button');
    btn.id = 'btnPipeline';
    btn.className = 'btn';
    btn.title = '信号链（只读预览）';
    btn.setAttribute('aria-label', '信号链');
    btn.innerHTML = '<svg viewBox="0 0 24 24"><path d="M4 6h6m4 0h6M4 12h6m4 0h6M4 18h6m4 0h6"/></svg><span class="btn-label">链路</span>';
    btn.addEventListener('click', () => (open ? closeDrawer() : openDrawer()));
    const first = actions.firstElementChild;
    actions.insertBefore(btn, first || null);

    const style = document.createElement('style');
    style.textContent = `
      .pl-drawer{position:fixed;z-index:70;top:58px;right:0;bottom:0;width:min(470px,94vw);
        background:linear-gradient(180deg,#0b1424,#0a1120);border-left:1px solid #1b2a44;
        box-shadow:-24px 0 48px rgba(0,0,0,.45);transform:translateX(102%);transition:transform .18s ease;
        display:flex;flex-direction:column;color:#dbe7f5;font-family:var(--sans,"Segoe UI","Microsoft YaHei",sans-serif)}
      .pl-drawer.open{transform:translateX(0)}
      .pl-head{display:flex;align-items:flex-start;gap:10px;padding:16px 18px 10px}
      .pl-kicker{font:10px var(--mono,Consolas,monospace);letter-spacing:.14em;color:#5c7089}
      .pl-head h2{margin:3px 0 0;font-size:17px;font-weight:600}
      .pl-actions{margin-left:auto;display:flex;gap:6px}
      .pl-actions button{background:transparent;border:1px solid #243753;color:#7f93ad;border-radius:7px;
        padding:4px 9px;font:11.5px inherit;cursor:pointer}
      .pl-actions button:hover{color:#dbe7f5;border-color:#33507a}
      .pl-meta{display:flex;gap:6px;flex-wrap:wrap;padding:0 18px 10px}
      .pl-chip{font:10.5px var(--mono,Consolas,monospace);color:#7f93ad;border:1px solid #1b2a44;
        border-radius:999px;padding:2px 8px;background:rgba(255,255,255,.02)}
      .pl-chip.ok{color:#34d399;border-color:rgba(52,211,153,.3)}
      .pl-chip.err{color:#fb4d67;border-color:rgba(251,77,103,.35)}
      .pl-body{flex:1 1 auto;overflow:auto;padding:4px 14px 24px}
      .pl-body::-webkit-scrollbar{width:8px}.pl-body::-webkit-scrollbar-thumb{background:#1a2b45;border-radius:8px}
      .pl-chain{position:relative}
      .pl-row{display:flex;align-items:center;gap:9px;padding:10px 8px;border:1px solid #1b2a44;
        border-radius:9px;margin:0 0 7px;background:rgba(16,28,48,.5);cursor:pointer;position:relative}
      .pl-row:hover{border-color:#243753;background:rgba(18,32,54,.8)}
      .pl-num{width:24px;height:24px;border-radius:50%;display:grid;place-items:center;flex:0 0 auto;
        font:11px var(--mono,Consolas,monospace);color:#7f93ad;border:1px solid #243753;background:#0a1322}
      .pl-main{flex:1 1 auto;min-width:0}
      .pl-title{font-size:12.5px;font-weight:600;color:#dbe7f5}
      .pl-title em{font:9.5px var(--mono,Consolas,monospace);font-style:normal;color:#5c7089;
        border:1px solid #1b2a44;border-radius:4px;padding:0 4px;margin-left:6px;vertical-align:1px}
      .pl-sub{margin-top:3px;color:#7f93ad;font-size:10.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
      .pl-pill{flex:0 0 auto;font-size:9.5px;padding:2px 7px;border-radius:999px;border:1px solid #1b2a44;color:#5c7089}
      .pl-pill.ok{color:#34d399;border-color:rgba(52,211,153,.3);background:rgba(52,211,153,.06)}
      .pl-pill.warn{color:#f59e0b;border-color:rgba(245,158,11,.3);background:rgba(245,158,11,.06)}
      .pl-pill.off{color:#5c7089}
      .pl-chev{color:#5c7089;font-size:15px}
      .pl-detail{margin:-2px 0 8px;padding:2px 8px 8px 42px}
      .pl-list{display:flex;flex-direction:column;gap:5px}
      .pl-item{border-left:1px solid #243753;padding:3px 0 3px 9px}
      .pl-item b{display:block;font-size:11.5px;color:#c6d8ea;font-weight:500}
      .pl-item small{display:block;margin-top:1px;font:10px var(--mono,Consolas,monospace);
        color:#5c7089;word-break:break-all}
      .pl-empty{color:#5c7089;font-size:11px;padding:6px 2px}
      .pl-sec{margin:14px 2px 6px;font:10px var(--mono,Consolas,monospace);letter-spacing:.12em;color:#5c7089}
      .pl-ok{margin:0 2px;padding:8px 10px;border:1px solid rgba(52,211,153,.22);border-radius:8px;
        background:rgba(52,211,153,.05);color:#8fd9bd;font-size:11px}
      .pl-diag{margin:0 0 6px;padding:7px 9px;border-radius:7px;border:1px solid #1b2a44;
        color:#a9bdd6;font-size:10.5px;line-height:1.6}
      .pl-diag code{font-family:var(--mono,Consolas,monospace);color:#9fd8e8}
      .pl-diag.err{border-color:rgba(251,77,103,.3);background:rgba(251,77,103,.06);color:#f0a9b5}
      .pl-diag.warn{border-color:rgba(245,158,11,.26);background:rgba(245,158,11,.05);color:#e8c88d}
      .pl-json{margin:0 2px;padding:8px 10px;border:1px solid #1b2a44;border-radius:7px;background:rgba(0,0,0,.18);
        color:#7f93ad;font:9.5px/1.55 var(--mono,Consolas,monospace);overflow:auto;max-height:180px}
      .pl-foot{display:flex;align-items:center;gap:8px;padding:10px 18px;border-top:1px solid #1b2a44;background:rgba(8,13,23,.5)}
      .pl-foot span{font-size:10.5px;color:#5c7089;flex:1 1 auto;line-height:1.5}
      .pl-foot button{background:rgba(34,211,238,.12);border:1px solid rgba(34,211,238,.45);color:#bdf0fa;border-radius:7px;padding:5px 12px;font:11.5px inherit;cursor:pointer}
      .pl-foot button:disabled{opacity:.4;cursor:default}
      .pl-edit{display:inline-flex;align-items:center;gap:4px;margin:4px 8px 0 0;font-size:10.5px;color:#7f93ad}
      .pl-edit input[type=number],.pl-edit input[type=text],.pl-edit select{width:64px;background:#0a1322;border:1px solid #243753;border-radius:5px;color:#dbe7f5;font:10.5px var(--mono,Consolas,monospace);padding:2px 4px}
      .pl-edit input[type=text]{width:52px}
      .pl-edit input[type=checkbox]{accent-color:#22d3ee}
      @media(max-width:720px){.pl-drawer{top:52px;width:100vw}}
    `;
    document.head.appendChild(style);

    const drawer = document.createElement('aside');
    drawer.id = 'plDrawer';
    drawer.className = 'pl-drawer';
    drawer.innerHTML = `
      <div class="pl-head">
        <div><div class="pl-kicker">PIPELINE V5 · READ ONLY</div><h2>信号链</h2></div>
        <div class="pl-actions">
          <button id="plRefresh">刷新</button>
          <button id="plClose" title="关闭">×</button>
        </div>
      </div>
      <div class="pl-meta" id="plMeta"></div>
      <div class="pl-body" id="plBody"></div>
      <div class="pl-foot"><span id="plDraft">只读</span><button id="plSave" disabled>保存</button></div>`;
    document.body.appendChild(drawer);

    document.getElementById('plClose').addEventListener('click', closeDrawer);
    document.getElementById('plRefresh').addEventListener('click', load);
    document.getElementById('plSave').addEventListener('click', saveDrafts);
    document.getElementById('plBody').addEventListener('change', (e) => {
      const el = e.target.closest('[data-node]');
      if (!el) return;
      const id = el.dataset.node, kind = el.dataset.kind, field = el.dataset.field;
      let value = el.type === 'checkbox' ? el.checked : el.value;
      if (field === 'rate' || field === 'scale' || field === 'offset') value = Number(value);
      setDraft(id, kind, field, value);
    });
    drawer.addEventListener('click', (e) => {
      const row = e.target.closest('.pl-row');
      if (!row) return;
      const detailEl = drawer.querySelector('.pl-detail[data-detail="' + row.dataset.kind + '"]');
      if (detailEl) detailEl.hidden = !detailEl.hidden;
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && open) closeDrawer();
    });
  }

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
