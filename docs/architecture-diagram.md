# MotorScope 分层架构图：主键与模块连接

> 配套 [architecture-layers.md](architecture-layers.md)（规则）与代码：
> `scope_server.py` / `web/app.js` / `web/layers.js` / `pipeline/`。
> 本页只回答两个问题：**每层的主键是什么**、**层与层怎么连**。

## 1. 分层总览（自上而下）

```
┌────────────────────────────────────────────────────────────────────────┐
│ L0 Web 基座 (Shell)                浏览器页面，生命周期 = 标签页          │
│ 主键: clientId（tab-<ts>-<rand>，sessionStorage；?client= 可固定）       │
│ 拥有: SSE 连接 / S.samples 环形缓冲 / 渲染 / 面板与时间轴 / toast        │
│ 不拥有: 符号表 / 已选信号 / 调试器 / 机型                                │
└──────────────┬─────────────────────────────────────────────────────────┘
               │ 每个 client 独立存档
┌──────────────▼─────────────────────────────────────────────────────────┐
│ L1 机型视图 (MachineView)           每机型一份，切视图不换基座            │
│ 主键: (machine_id, client_id)                                          │
│ 拥有: rows(已选行) / virtuals / write.mods / wave.groups / 窗口与轴     │
│ 存储: profiles/<M>/config.json（服务器权威）+ localStorage@client（草稿）│
└──────────────┬─────────────────────────────────────────────────────────┘
               │ 按 machine 归档（config.json 只收本机型源的行）
┌──────────────▼─────────────────────────────────────────────────────────┐
│ L2 机型 (Machine)                   静态资料，与页面/连接无关             │
│ 主键: machine_id = profile 目录名（"LKS32-FOC"）                         │
│ 拥有: mcu/arch/ram · source{axf,svd,header,map} · defaults · target cfg │
│ 存储: profiles/<M>/profile.json + signals.json（符号目录）               │
│ 不拥有: 连接 / 进程 / 采样集 / 页面                                     │
└──────────────┬─────────────────────────────────────────────────────────┘
               │ 1 机型 ──恰好1──▶ 调试器（见 §2 基数）
┌──────────────▼─────────────────────────────────────────────────────────┐
│ L3 调试器 (Debugger)                物理资源，可被多机型指定             │
│ 主键: debugger_identity（由 kind + connection 派生，不落盘）            │
│   openocd → "dap:<usb serial>"（无 serial → "ocd:<root|iface|target>"） │
│   attach  → "tcl:<host>:<port>"                                        │
│   sim     → "sim:<source_id>"                                          │
│ 拥有: serial / openocd 根目录 / host:port / tcl_port / launch(桥启动)   │
│ 不拥有: 机型 / 采样集 / 页面                                            │
└──────────────┬─────────────────────────────────────────────────────────┘
               │ 绑定 = 机型×调试器 的联系实例
┌──────────────▼─────────────────────────────────────────────────────────┐
│ L4 绑定 (Binding) = SourceInstance   运行时实体，1机型1条                │
│ 主键: source_id（workspace 唯一 slug，如 "lks07x_project-2"）           │
│ 外键: profile_id → L2；debugger_identity → L3（派生）                   │
│ 拥有: params_by_machine{target,iface,arch} / rate / signals[] /         │
│       enabled / session / drops·recoveries / worker / backend           │
│ 存储: runtime/workspace.json（schema 2: sources[], primary, fusion_rate)│
└──────────────┬─────────────────────────────────────────────────────────┘
               │ 每条绑定自己的采样集
┌──────────────▼─────────────────────────────────────────────────────────┐
│ L5 信号/采样 (Signal)               跨源全局身份                        │
│ 主键: signal.key = "<source_id>::<local_name>"（如 "speed::motor.rpm"） │
│ 外键: source → L4；名字在 L2 的 signals.json 里解析地址                 │
│ 拥有: addr/size/signed/bit/scale/offset/unit/color/axis/valid_min·max  │
└──────────────┬─────────────────────────────────────────────────────────┘
               │ 采样集下发给融合采样器
┌──────────────▼─────────────────────────────────────────────────────────┐
│ L6 采集与输出 (Sampler / Pipeline)  只读投影 + 物理读线程                │
│ Sampler:  AggregateSource(每源 SourceWorker) → 读内存 → history 环形    │
│           → SSE "s" 批量推样本                                          │
│ Pipeline: 只读投影（pipeline/adapter.py），节点主键：                    │
│   device: dev_<sid>   signal: sig_<sid>_<local>                         │
│   filter: flt_<sid>_<local>   wave: wav_<sid>_<local>                   │
│   write:  wr_<...>                                                       │
└────────────────────────────────────────────────────────────────────────┘
```

## 2. 实体关系（基数）

```
  ┌──────────┐  恰好 1            0..N ┌──────────┐
  │ 机型 M    │───────────────────────▶│ 调试器 D  │
  │ (L2)     │                        │ (L3)     │
  └────┬─────┘                        └────┬─────┘
       │ 1                                  │ 0..N（被多机型指定）
       │                                    │
       ▼ 恰好 1 条绑定                       ▼
  ┌────────────────────────────────────────────┐
  │ 绑定 B (L4)  主键 source_id                 │
  │  machine = M（唯一）                        │
  │  debugger = D（可共享）                     │
  │  ◆ 同一 D 同时只有 1 个 B 在采样            │
  └────┬───────────────────────────────────────┘
       │ 1
       ▼ 0..N
  ┌────────────┐     key 唯一 = (source, local_name)
  │ 信号 S (L5) │──────────────────────────────▶ 解析地址于 M.signals.json
  └────┬───────┘
       │ 进入采样集（表/波/支撑任一开）
       ▼
  ┌────────────┐
  │ 采样输出    │ history 行 = [t_ms, [S1..Sn 值]]（列序 = /api/config.signals）
  └────────────┘
```

换机型 = **交换**：`switch_profile(D1, M2)` 且 M2 原在 D2 上 → D1↔M2、D2↔M1，双方都有归属。

## 3. 主键速查表

| 层 | 实体 | 主键 | 生成/存储位置 |
|---|---|---|---|
| L0 | 浏览器标签 | `clientId` | `tab-<ts>-<rand>`（sessionStorage）；`localStorage ms.cfg.v2@<client>` |
| L1 | 机型视图 | `(machine_id, client_id)` | `profiles/<M>/config.json` + localStorage 草稿 |
| L2 | 机型 | `machine_id` | `profiles/<M>/`；`index.json` 记 active |
| L3 | 调试器 | `debugger_identity` | 派生：`scope_server.debugger_identity()` / `web/layers.js debuggerId()`（两端一致，有测试对齐） |
| L4 | 绑定 | `source_id` | `_source_slug()`（小写 slug ≤24）；`runtime/workspace.json` |
| L4 | 连接会话 | `session`（hex） | 每次连接/断开更换；写值须回传 |
| L5 | 信号 | `source_id::local_name` | `Signal.__init__`；前端 `srcKey()` 同构 |
| L5 | 通道选择 | 机型 config 的 rows | `profiles/<M>/config.json`（只收本机型源的行） |
| L6 | pipeline 节点 | `dev_/sig_/flt_/wav_/wr_<slug>` | `pipeline/model.py node_id()`，seed 稳定 |
| L6 | 历史会话 | `session uid` | `.record-cache/session-*` |

## 3.1 调试器注册表（L3 独立存储）

调试器不再只存在于绑定里，而是独立注册表 `runtime/debuggers.json`：

```
{"schema":1,"debuggers":[
  {"id":"dap:002b...","label":"主探针","kind":"openocd",
   "connection":{"serial":"002B...","iface":"cmsis-dap-v1.cfg"},
   "launch":{}},
  {"id":"tcl:127.0.0.1:6767","label":"CH906A 桥","kind":"attach",
   "connection":{"host":"127.0.0.1","port":6767},"launch":{...}}
]}
```

- 主键 `debugger_id`（`dap:<serial>` / `tcl:<host>:<port>` / `sim:<sid>`）；
- 机型只保存“绑定到哪个 debugger”，不保存调试器参数；
- 同一调试器可被多个机型指定，但同时只有 1 个采样运行；
- API：`GET/POST /api/debuggers`、`DELETE /api/debuggers/<id>`、
  `POST /api/debuggers/<id>/test`、`POST /api/machines/<id>/bind {debugger}`。
- 调试器面板是「左列表 + 右编辑」两栏；**只有机型能发起绑定**，调试器侧只只读显示
  被哪些机型绑定。

## 3.1.1 MCU 型号库

`runtime/mcus.json` 保存每个 MCU 型号的 **SVD / 外设 JSON + OpenOCD target cfg**
（`id, mcu, arch, target, svd, table, note`）。机型引用型号后由
`POST /api/mcus/<id>/apply {profile}` 套用，机型侧只剩 MCU 型号 + AXF + 绑定调试器。

## 3.2 寄存器表（SVD/JSON）是独立配置

机型的可读最小集 = **MCU 型号 + AXF（变量/地址）+ 已绑定调试器**；
SVD/JSON 寄存器表只补“外设”页，可单独导入/替换（`target=update` 且不带 AXF），
不会改变 AXF 变量与地址。UI：机型配置 →「寄存器表 / 外设（SVD / JSON）」，
支持文件导入与路径覆盖两种方式。

## 4. 模块连接图（谁调谁）

```
浏览器 (web/)                                服务端 (scope_server.py)
═══════════════════════════════════════════════════════════════════════════
 app.js                                      Handler(路由)
 ├─ machineCards ──▶ layers.js               │ /api/sources            → SourceManager
 │   .machineCardModel(profiles,sources)     │ /api/sources/<id>/connect → connect_source
 │   （唯一分组实现，chips/卡片/绑定下拉共用） │ /api/sources/<id>/params  → apply_debug_params
 │                                           │ /api/machines            → machines_payload
 ├─ sourceChips ──┐                          │ /api/machines/<id>/bind  → bind_machine
 │   同一份 machineBindings ──┘               │ /api/profiles/switch     → App.switch_profile
 │                                           │ /api/profiles/params     → update_machine_params
 ├─ selectSource(本地浏览)                    │ /api/config              → apply_config（采样集）
 │   └─▶ loadCatalog ─▶ /api/catalog?source= │ /api/catalog?source=     → inst.catalog
 │       buildIndex(key= sid::name)          │
 │                                           │                    SourceManager
 ├─ 机型按钮 ─▶ switchMachine                 │  ┌─ add_source（机型唯一/改指/空闲复用）
 │   └─▶ /api/profiles/switch                │  ├─ switch_profile（机型交换、不重连）
 │       pick_source_for_machine             │  ├─ connect_source（幂等 + 探针互斥）
 │       （空闲调试器优先，不抢别机型）        │  ├─ _check_probe_exclusive（同身份1采样）
 │                                           │  └─ _apply_signals → Sampler
 ├─ 连接按钮 ─▶ /api/sources/<id>/connect     │
 │                                           │  SourceInstance(绑定)
 ├─ 通道开关 ─▶ afterSignalsChanged           │   ├─ params_by_machine{target,iface}
 │   └─▶ /api/config（空集默认忽略）          │   ├─ signals[] (Signal)
 │                                           │   └─ worker/backend（OpenOcd/TCL 桥）
 ├─ 机型面板 target ─▶ /api/profiles/params   │
 │   └▶ 机型属性改 target，绑定下次连接生效    │  Sampler → AggregateSource
 │                                           │   └─ 每绑定 SourceWorker（独立速率）
 └─ SSE /api/stream ◀════════════════════════│        hub.publish("s"|"config"|"sources")
     hello/config/sources/s（样本）           │
═══════════════════════════════════════════════════════════════════════════
 pipeline.js（信号链抽屉）──▶ /api/pipeline ─▶ pipeline/adapter.from_manager
 （只读投影 dev_/sig_/flt_/wav_）              （Binding→device，Signal→signal/wave）
 layers.js（纯逻辑，node 可测）                pipeline/model.summary
 sourceLive/anyLiveSource/mayPushConfig       （machines/sampling/empty 口径）
 machineCardModel/machineBindings
 debuggerId（与 server 一致）
```

## 5. 关键数据流

**① 点机型卡（浏览）**
```
card click → selectSource(sid)【纯本地】
  → S.catalogs[sid] 或 GET /api/catalog?source=sid
  → buildIndex()（key = sid::name）
  → catalogBody（变量/外设/自定义）
  ✗ 不发 /api/sources/active（那会触发整页联动）
  ✗ 不动 rows / 波形 / 时间轴 / 采样集
```

**② 点「机型」按钮（编辑该机型）**
```
switchMachine(pid) → POST /api/profiles/switch
  → pick_source_for_machine(pid)：绑定优先，空闲调试器次之，不抢别机型
  → manager.switch_profile（机型唯一：与占用方交换）
  → _assign_profile：符号表 + 通道按机型 config 恢复 + params_by_machine 回填 target
  → 前端 restoreConfig（L1 视图）+ applyBasePrefs（基座偏好复原）
```

**③ 点「连接」**
```
POST /api/sources/<id>/connect
  → 幂等：同 kind + 同连接参数 → unchanged（不重建会话）
  → _check_probe_exclusive：同 serial / 同 host:port 已在采 → 拒绝并提示占用方
  → kind.open()：起 openocd.exe / 连 TCL 桥
  → SourceWorker 启动（该绑定独立速率）
  → SSE sources 广播（全端同步）
```

**④ 通道开关（进/出采样集）**
```
row.plot/table 切换 → afterSignalsChanged
  → sendConfig（空采样集默认保护，不发）
  → POST /api/config → apply_config（只更新 payload 出现的源）
  → sampler.set_signals：按 key 重排历史（保留旧通道，新通道补 null）
  → SSE config 广播 + "s" 样本流
```

**⑤ 按机型批量隐藏波形**
```
绑定行/机型分组头 ◉ → setSelectedSourcePlot
  → machineSourceIds(sid)（同机型全部绑定 + AVG 虚拟行）
  → 只改 row.plot（表/写不动）→ afterSignalsChanged → ④
```

## 6. 一致性保证（谁守护哪条不变量）

| 不变量 | 守护点 | 测试 |
|---|---|---|
| 机型↔调试器基数（1:1 / N:1） | `add_source` 复用+改指；`switch_profile` 交换 | `test_one_machine_one_debugger_binding` 等 |
| 同调试器唯一采样 | `_check_probe_exclusive`（serial/host:port） | `test_same_endpoint_only_one_sampling` |
| 页面连接不清空采样 | `apply_config` 空集忽略 + 前端 mayPushConfig | `test_empty_config_does_not_wipe...` |
| 连接幂等 | `connect_sig` 签名比对 | `test_connect_is_idempotent` |
| 切机型不重连 | `switch_profile(reconnect=False)` 默认 | `test_switch_machine_keeps_debugger_connection` |
| 每机型独立 target | `params_by_machine` + `update_machine_params` | `test_machine_target_params_are_independent` |
| 两端 debugger 身份一致 | server `debugger_identity` ≡ js `debuggerId` | `tests/js/layers.test.js` |
| 卡片/chips 同一投影 | `machineCardModel` 唯一实现 | `machineCardModel` JS 测试 |
| HTML 骨架（sidebar 最左） | `tests/test_index_html.py` | `test_skeleton_layout` |
