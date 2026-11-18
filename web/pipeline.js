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

  function detail(kind, state) {
    const rows = [];
    if (kind === 'device') {
      for (const d of Object.values(state.devices || {})) {
        const conn = d.connection || {};
        rows.push([d.label || d.id, [
          d.id, d.driver, d.profile ? 'profile=' + d.profile : '',
          conn.serial ? 'S/N ' + conn.serial : '',
          d.enabled === false ? 'disabled' : '',
        ].filter(Boolean).join(' · ')]);
      }
    } else if (kind === 'signal') {
      for (const s of Object.values(state.signals || {})) {
        const dev = (state.devices || {})[s.device];
        rows.push([s.label || s.symbol || s.id, [
          s.id, dev ? dev.label : s.device, fmtAddr(s.addr),
          `${s.rate || 0} Hz`, s.resolved === false ? '未绑定' : '',
        ].filter(Boolean).join(' · ')]);
      }
    } else if (kind === 'filter') {
      for (const f of Object.values(state.filters || {})) {
        const ops = (f.ops || []).map((o) => o.op + (o.k != null ? '(' + o.k + ')' : '')).join(' → ');
        rows.push([f.id, [f.inputs.join(', '), ops, f.unit, 'v' + (f.version || 1)].filter(Boolean).join(' · ')]);
      }
    } else if (kind === 'wave') {
      for (const w of Object.values(state.waves || {})) {
        rows.push([w.id, [w.render, w.pane, w.axis, (w.inputs || []).join(', ')].filter(Boolean).join(' · ')]);
      }
    } else if (kind === 'write') {
      for (const w of Object.values(state.writes || {})) {
        rows.push([w.label || w.id, [w.id, w.device, fmtAddr(w.addr), (w.encode || {}).type || ''].filter(Boolean).join(' · ')]);
      }
    }
    if (!rows.length) return '<div class="pl-empty">这一级还没有节点。</div>';
    return '<div class="pl-list">' + rows.map(([name, meta]) =>
      `<div class="pl-item"><b>${esc(name)}</b><small>${esc(meta)}</small></div>`).join('') + '</div>';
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
  }

  function setBusy(b) {
    const btn = document.getElementById('plRefresh');
    if (btn) { btn.disabled = !!b; btn.textContent = b ? '读取…' : '刷新'; }
  }

  async function load() {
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
      <div class="pl-body" id="plBody"></div>`;
    document.body.appendChild(drawer);

    document.getElementById('plClose').addEventListener('click', closeDrawer);
    document.getElementById('plRefresh').addEventListener('click', load);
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
