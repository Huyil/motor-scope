# MotorScope 分层架构：Web 基座 / 机型 / 调试器 / 调试参数

> 状态：分析 + 第一轮落地。目标是把「页面」「机型」「调试器」「调试参数」四层
> 的**隔离**与**联系**写死成规则，而不是继续靠页面上的 if/else 维持。
>
> 关联代码：`scope_server.py`（`SourceInstance` / `SourceManager` / `App`）、
> `web/app.js`（`switchMachine` / `restoreConfig` / SSE `hello` / `sendConfig`）、
> `profiles/<机型>/profile.json`、`runtime/workspace.json`。
> **主键与模块连接图**见 [architecture-diagram.md](architecture-diagram.md)。

## 0. 一句话结论

现在真正存在的只有两层半：**页面 = 机型 = 调试器 = 采样集** 全部挤在
`SourceInstance` 和前端 `S` 单例里。缺的是中间那层 **「绑定（Binding）」**：

```
Web 基座 (页面壳)         ← 不持有任何机型状态，只负责流、渲染、布局
   └─ 机型视图 (View)     ← 每机型一份：选了哪些信号/分组/窗口/写入模块
        └─ 绑定 (Binding) ← 机型 ↔ 调试器 + 调试参数 + 采样率
             ├─ 机型 (Machine)    ← 芯片 + 符号表 (AXF/SVD) + 默认值
             └─ 调试器 (Debugger) ← 探针身份 + 传输参数 + 进程生命周期
```

**机型绑定的是调试器（Binding），不是页面。** 页面基座可以同时挂着多个绑定；
切换机型只是把另一份「机型视图」装进同一个基座，绝不应该拆掉已有连接。

## 1. 现状与耦合点（代码证据）

| 位置 | 现在混在一起的东西 | 导致的现象 |
|---|---|---|
| `SourceInstance.__init__` | 机型 `profile_id`、调试器 `kind/connection/launch`、采样集 `signals`、速率 | 想换 AXF 就不得不动连接；想换调试器就不得不重建源 |
| `SourceManager.switch_profile()` | **先 `disconnect_source()`**，再 `_assign_profile()` | 切机型 = 断开调试器，切完要重新连接；采样必然中断 |
| `App.switch_profile()` | 只取 `manager.primary()` 的源来装新机型，忽略目标机型已经绑定的源 | 切到 B 机型会把 A 机型的源“改嫁”成 B，B 自己的源反而闲着 |
| `App` 的 `profile/catalog/arch/mcu/axf` | 全局单份，永远等于“当前源”的机型 | 多机型不能并存；任何页面都只能看一个符号表 |
| `SourceManager.apply_config()` | 浏览器推来的 `signals` 直接覆盖各源采样集；空数组=清空 | 新开一个空白页面/旧 localStorage 就能把后台正在采的通道清掉 |
| `connect_source()` | 即使已经连着，也先 `_disconnect_instance()` 再重连 | 页面点“连接”、脚本调 `/api/connect` 都会制造一次采样空洞 |
| `web/app.js::switchMachine()` | `S.rows.clear()`、`resetMachineWorkspace()`、`S.samples=[]`、重建整页 | 点机型标签像换了一个页面；波形、写入、分组全被覆盖 |
| `web/app.js` SSE `hello` | `clients<=1 && S.rows.size` 才采纳服务端采样集 | 首次打开（localStorage 为空）时不会跟随服务端，反而可能推一份默认集 |
| `web/app.js::sendConfig()` | 没有“空采样集”保护 | 任何时机只要 `S.signals=[]` 被触发，就会把服务器采样集清空 |

所以问题不是“再多加一个 tab”，而是**状态所有权**没有切开：
前端 `S` 同时是页面状态、机型状态、连接状态；后端 `App` 同时是机型注册表、
主源代理、采样配置中心。

## 2. 四层职责（必须遵守的不变量）

### L0 Web 基座（Shell）

拥有：DOM 外壳、SSE 连接、样本环形缓冲、波形/表格渲染、时间轴、面板管理、
toast/presence/share、每源速率与连接状态展示。

不拥有：符号表、已选信号、写入模块、波形分组、机型身份。

不变量：

1. 基座的生命周期 = 浏览器页面生命周期；机型视图的切换不重建基座。
2. 页面连接（SSE `hello`、刷新、新开标签）不得改变服务端采样集；只有
   **用户显式编辑**（勾选/取消通道、改速率、点“应用”）才下发 `/api/config`。
3. 页面关闭/断线不影响服务端采样与录制。

### L1 机型视图（MachineView）

拥有：该机型自己的 `rows/virtuals/write mods/wave groups/window/axis/分组颜色`，
以及“侧栏当前展示哪套符号表”。

存储：`profiles/<机型>/config.json`（服务器权威）+ 浏览器 localStorage（按客户端隔离）。

不变量：

1. 一个机型一份视图；切换视图 = 保存当前视图 + 装入目标视图，**不清空基座样本**。
2. 视图只引用自己机型绑定源的通道；不把别的源的行写进本机型配置
   （`_filter_machine_config` / `filterSnapshotForMachine` 已做，继续保留）。
3. 同一机型可以没有绑定源（`未绑定`），此时视图仍可打开、可编辑，只是不采样。

### L2 机型（Machine）

拥有：`id/name/mcu/arch/core/ram`、符号来源（`source.axf/svd/header/map/table`）、
生成后的 `signals.json`、默认通道 `defaults`、寄存器模板引用。

不拥有：连接、进程、页面、探针。

不变量：

1. 换 AXF/SVD 只改符号表，不碰调试器连接；地址变化的通道按**名字**重映射，
   找不到的名字丢弃，连接保持。
2. 机型可以被 0..N 个绑定引用；同一颗调试器同时只能服务一个绑定（现有
   `_check_probe_exclusive`）。
3. `profile.json` 里的 `target/interface` 只是**新绑定的默认调试参数**，不是
   机型的一部分；运行中的参数存在绑定上。

### L3 调试器（Debugger）

拥有：`kind`（openocd/attach/sim）、探针身份（`serial`/TCL 端点）、传输参数
（`openocd/iface/target/host/port/tcl_port`）、进程/桥的启停（`launch`）、
互斥占用、`session`、丢点/重连计数。

不拥有：机型、页面、采样集。

不变量：

1. 调试器身份稳定：`dap:<serial>` / `tcl:<host>:<port>` / `sim:<source-id>`；
   换机型不改变身份，换 serial 才换身份。
2. 连接是幂等的：相同 kind + 相同连接参数重复 connect 直接返回
   `unchanged:true`，不重建会话、不制造采样空洞。
3. 只有用户显式改传输参数（serial/iface/target/host/port）或点“重连”才允许
   重建会话；改速率/改符号/切视图都不允许。

### L4 绑定（Binding）

现有 `SourceInstance` 就是绑定，缺的是把它明确成“联系”而不是“大杂烩”：

```
Binding = {
  id:          "speed",                 # 稳定 slug
  machine:     "SPEED",                 # 机型 id（兼容字段 profile）
  debugger:    "dap:002b0031...",       # 调试器身份（派生，不写死）
  kind:        "openocd",               # 调试器类型
  connection:  {...},                   # 调试参数（探针/端点），与机型无关
  launch:      {...},                   # 调试器桥的启动方式
  rate:        200,                     # 该绑定的读取频率
  signals:     [Signal...],             # 该机型 + 该调试器的采样集
  enabled:     true,
}
```

联系规则：

- **机型 1 ── N 绑定**：一个机型可以有多颗调试器（同一固件两块板）。
- **调试器 1 ── 0/1 绑定**：一颗探针同时只能挂一个绑定（已有互斥检查）。
- 删除绑定 ≠ 删除机型；机型卡保留，可再绑新调试器。
- 删除机型前必须先解绑或迁移绑定（后续做保护，当前 `delete_profile` 仍可用）。

### 2.1 绑定基数（用户规则，最终版）

```
机型 (Machine)    ──恰好 1──▶ 调试器 (Debugger)
调试器 (Debugger) ──0..N──▶ 机型（被多个机型指定）
同一调试器        ──同时只有 1 个机型在采样
```

- **1 机型 = 1 绑定**：机型已有绑定时，`add_source` 直接复用；给了新探针/端点
  身份 = 该机型**改指**新调试器（`test_add_source_repoints_machine_to_new_debugger`）。
- **1 调试器多机型**：同一 serial / TCL 端点可出现在多条绑定（各属不同机型），
  机型卡各自显示自己的引用（`test_debugger_can_be_referenced_by_multiple_machines`）。
- **唯一采样**：连接时 `_check_probe_exclusive` 拒绝同身份的第二条
  （openocd 按 serial、attach 按 host:port）；错误信息标明占用方机型
  （`test_same_endpoint_only_one_sampling`）。
- **换机型 = 交换**：把调试器切到别的机型时，两颗调试器**交换机型**
  （双方都有归属，机型不留空；`test_switch_profile_swaps_machines_between_debuggers`）。
- **自愈**：同一机型出现多条绑定（历史脏数据）在加载时按“机型与通道一致”合并；
  同端点不同机型**不**合并（合法共存）。
- **未指定机型**的空闲调试器入口：同身份只留一条。

## 3. 关键流程（目标行为）

### 3.1 点机型标签

```
用户点机型 M
  → flushProfileSave(当前机型)                   # 只写当前视图
  → POST /api/profiles/switch {id:M}             # 只改“当前视图/当前绑定”
       App: 找到 M 已绑定的源 S_M
            有 → primary = S_M（不重连、不 assign）
            无 → 优先挑“空闲调试器”建立绑定；
                 没有空闲调试器时把“当前调试器”绑到目标机型（只改这一个绑定，
                 不碰其它机型的绑定、不重连）；一个源都没有才只切视图
  → 前端 loadCatalog(S_M) + restoreConfig(M)     # 只换 L1 视图
  → loadHistory()                                # 从服务端补该视图的历史
  → 基座样本、其它绑定、面板、时间轴保持不变
```

只有目标机型的绑定**尚未连接**时，才显示“待连接”；不会因为切机型而
把已经连着的调试器断掉。

### 3.1.1 机型级调试参数与通道选择

- `target` / `iface` 属于「机型 ↔ 调试器」的绑定，不是调试器本身：
  `SourceInstance.params_by_machine[机型] = {target, iface}`。同一颗调试器换绑
  机型时，先保存旧机型当前值，再按新机型自己的存档/`profile.target` 回填，
  所以 LKS32-FOC 不会再显示 N32G003 的 `n32g003.cfg`。
- `serial` / `openocd` / `tcl_port` 是调试器级参数，换机型保持不动。
- 通道选择（哪些变量进表/波/写）是**机型资产**，存在
  `profiles/<机型>/config.json`。新建源 / 绑定机型时按这份配置恢复；
  没有配置时只用 `profile.defaults`（不再自动抓“符号表前 4 个变量”）。
- 切换机型时只恢复目标机型自己的通道；目标机型没有存档时用
  `profile.defaults`，**不会**把上一个机型的同名通道带过来（换 AXF 属于
  同机型，仍按同名通道换地址）。

### 3.2 换 AXF / 调试参数

```
换 AXF:  POST /api/catalog/axf {profile, axf}
  → 重建 signals.json
  → 对该机型的每个绑定：按名字重映射 signals（地址更新）
  → sampler.set_signals(...) 保留历史列；连接不动

换调试参数: POST /api/sources/<id> {connection:{...}}
  → 只更新绑定参数
  → 未连接：只落盘
  → 已连接且传输参数变了：显式重连（用户动作，卡片显示“正在重连”）
  → 只改 rate/label：不重连
```

### 3.3 用户打开/连接 Web

```
页面 boot:
  → 读 /api/status + /api/sources + /api/profiles
  → 若服务端有已连接绑定（任何源）：
        采纳服务端 /api/config 的采样集（即使本地 localStorage 为空）
        不调用 sendConfig()
  → 若无任何采样集，才用本机型 defaults 建视图，并等用户确认后再下发
  → SSE hello 只做“跟随”，不做“覆盖”
```

## 4. API / 模型变更

### 4.1 已落地（本轮）

| 变更 | 位置 | 兼容性 |
|---|---|---|
| `SourceInstance.status()` 增加 `machine` / `debugger` / `binding` | `scope_server.py` | 只增字段 |
| `to_workspace()` 写 `machine` / `debugger`，加载时 `machine` 可当 `profile` | 同上 | workspace schema 仍为 2 |
| `switch_profile()` 不再默认断开，按名字重映射采样集 | `SourceManager` | 新增 `reconnect` 参数，默认 `False` |
| `App.switch_profile()` 优先选目标机型已绑定的源，不再“改嫁”主源 | `App` | 返回增加 `still_connected` |
| `connect_source()` 幂等（同 kind+同连接参数直接返回 `unchanged`） | `SourceManager` | 新增 `force` 参数 |
| `/api/config` 支持 `attach:true`，空白页面只读不写 | `App.apply_config` | 空数组语义保留 |
| 前端 `sendConfig()` 空采样集保护 | `web/app.js` | — |
| 前端 `switchMachine()` 不再清空样本/写入/分组，切视图不动连接 | `web/app.js` | — |
| SSE `hello` 在服务端有在线绑定时采纳其采样集（即使本地为空） | `web/app.js` | — |
| `GET /api/machines`、`POST /api/machines/<id>/bind|unbind|symbols` | `scope_server.py` | 新接口 |
| `POST /api/sources/<id>/params` 只改调试参数 | `scope_server.py` | 新接口 |
| 前端纯逻辑模块 `web/layers.js`（node 可测） | `web/layers.js` | 新文件 |
| 机型配置面板增加“绑定/解绑/编辑调试参数” | `web/index.html` / `web/app.js` | — |
| 每机型独立 `target/iface`（`params_by_machine`） | `SourceInstance` | workspace 只增字段 |
| 新建源恢复机型 `config.json` 的通道选择，不再抓前 4 个变量 | `SourceManager.add_source` | 行为修正 |

### 4.1.1 去重与清理规则（本轮补充）

现场曾经堆出 13 个绑定、11 个 openocd，其中 9 个是同一机型的空壳；还有一个
`lks07x_Project-2` 是同一份 AXF（md5 一致）被再次导入建出的重复机型。规则补齐：

- **机型去重按内容**：`_save_import_file` 按 sha256 复用 `imports/` 里的同名文件；
  `_find_profile_by_axf_bytes` 在 `import_catalog(target="new")` 与
  `/api/sources/import` 里查重，命中就复用机型（要副本走 `profiles/create`）。
- **绑定去重按“机型 + 无探针身份”**：`add_source` 对同 kind、未连接、无
  serial/host/port、且没有用户通道的绑定直接复用；给了 serial/端点才算另一颗调试器。
- **attach（TCL 桥）按端点去重**：`host:port` 就是这台桥的调试器身份，与 openocd
  的 `serial` 同等对待。同一端点再建绑定 → 复用（`reused:true`），不再堆出
  “TCL 源 / TCL 源-2”；默认标签用「机型名 · TCL」而不是无归属的“TCL 源”。
- **空壳清理**：`is_empty_shell`（无通道 + 无探针身份）可在 `runtime/workspace.json`
  上一次性清理；清理前先备份 `workspace.json.bak-<时间>`。
- **Pipeline 口径**：`summary.device` 增加 `machines / machine_ids / sampling / empty`，
  UI 显示“N 个机型 · M 个绑定 · K 个在采”，不再把绑定数叫“N 台”。

### 4.1.2 面板归属（本轮修正）

之前「当前源连接」一个面板同时承担“调试器参数”和“机型 target”，3 个入口都
指向它，用户看到的就是一个混着 `n32g003.cfg` 的老旧页面。现在按层拆开：

| 面板 | 拥有 | 入口 |
|---|---|---|
| **调试器**（`panelSource`） | 连接方式 / interface（物理接口）/ 序列号 / OpenOCD 发行版 / 读取频率 / 当前绑定机型（可换绑，不断开） | 顶栏连接胶囊、机型卡「调试器」、机型面板「编辑调试器」 |
| **机型配置**（`panelProject`） | 架构 / **target cfg** / interface 默认值 / AXF / SVD / MCU | 机型卡「机型」（未绑定时） |
| **新增信号**（`panelSourceAdd`） | 选机型 + 可选调试器（**不再有 target**） | 顶栏 `+ 新增源` |

规则：
- 页面**不再发送** `payload.target`；服务端按绑定的机型
  （`params_by_machine` → `profile.target` → `auto_target_cfg(mcu)`）决定 cfg。
- `POST /api/profiles/params {profile, arch|target|interface|mcu}`：只改机型属性，
  所有绑定该机型的调试器下次连接用新 cfg，**不重连**当前会话。
- 调试器面板的「当前绑定机型」下拉 = `POST /api/sources/<id>/profile`，
  只换符号/地址，不断开。

### 4.1.3 同一实体、同一投影（本轮修正）

现场症状：`TCL 源` 在 source-chip 行里看得到，在机型卡里看不到。根因不是数据，
而是**两处视图对“绑定”做了不同投影**：

- `renderSourceChips`：平铺，每个绑定一枚 chip（显示自己的 label）；
- `renderMachineCards`（旧）：按机型分组，但一张卡只渲染 `bindings[0]` 的名字
  和一套按钮——第二个绑定只变成 meta 里的“2 个绑定”，名字永远不出现。

规则：**绑定（L4）是 UI 的展示单元，所有视图必须遍历同一份
`machineBindings()` 结果**：

- 机型卡 = 机型 + 完整绑定列表（`machineCardModel`，一个绑定一行：名字 /
  调试器身份 / 状态 / 自己的按钮），chips 平铺同一批绑定并标注归属机型；
- 分组逻辑唯一实现在 `web/layers.js`（node 可测），`app.js` 只做渲染；
- 不允许任何视图“只取第一个绑定”或“静默吞掉”绑定。

### 4.1.4 浏览 ≠ 切换（本轮修正）

现场症状：点机型卡 → 整页抖动、卡片重排、波形/时间轴/已选择被改动。
根因是卡片点击走了两条“重”路径：

- 绑定行 → `selectSource` → `POST /api/sources/active` → 服务端切“当前机型”
  → SSE 广播 → `applyStatus` 改 `S.profiles.active` → 机型卡按当前机型**重排**
  （抖动）、`adoptedProfileKey` 重置、整套机型视图联动；
- 卡片空白 → `switchMachine`（整套视图切换：通道/波形/写入全换）。

规则：**浏览符号表和切换机型工作视图是两个不同的操作**：

| 操作 | 范围 | 副作用 |
|---|---|---|
| 浏览（点卡片绑定行 / 源筛选行） | 只切左侧目录（变量/外设/自定义）看哪个机型的符号表 | **纯本地**：不发服务器、不动已选择/波形/时间轴/采样集/卡片顺序 |
| 切换机型工作视图（机型配置面板里的机型列表） | 换整套视图：通道配置/写入/分组 | 显式动作，走 `switchMachine`（保存旧视图 → 装入新视图） |

实现：`selectSource` 去掉了 `POST /api/sources/active`（那是抖动的源头），
只做 `loadCatalog + buildIndex + renderCatalog`；`S.primarySource`
只由服务器状态驱动。机型卡高亮 = 正在浏览的机型（不会同时高亮两张）。

另：`machineCardModel` 之前返回 `bindingOf` 摘要（**丢 label**），卡片显示 id、
chips 显示 label，“两边不同名”。现在返回**原始 source 对象**。

### 4.2 已落地接口

```
GET  /api/machines                     # 机型 + 每个绑定的摘要 + 空闲调试器
POST /api/machines/<id>/bind           # {source} 或 {kind, connection, label}
POST /api/machines/<id>/unbind         # {source}，调试器保留
POST /api/machines/<id>/symbols        # {axf, svd, ...} 只换符号，不重连
POST /api/sources/<id>/params          # {connection, launch, rate, reconnect:bool}
POST /api/profiles/params              # {profile, arch|target|interface|mcu} 只改机型属性
```

### 4.3 下一阶段（结构）

- workspace schema 3 正式迁移（当前 schema 2 已写 `machine/debugger`，旧版本忽略）；
- 机型配置面板物理拆成「符号（AXF/SVD）」与「调试参数（探针/端点）」两张表单；
- 顶栏增加独立的“机型视图”标签，调试器列表与机型视图分离；
- 可选：`POST /api/sources/<id>/attach` 的页面“仅订阅”语义。

存储演进（workspace schema 3）：

```json
{
  "schema": 3,
  "primary": "speed",
  "sources": [{
    "id": "speed",
    "machine": "SPEED",
    "debugger": "dap:002b...",
    "connection": { "serial": "...", "iface": "...", "target": "..." },
    "launch": {},
    "rate": 200,
    "signals": []
  }]
}
```

`schema: 2` 继续可读：`profile` → `machine`、`debugger` 找不到就按连接参数派生。

## 5. 落地顺序（每步都可独立回滚）

1. **止损失（本轮）**：切机型不重连、连接幂等、空配置不覆盖、页面跟随服务端。
2. **视图隔离（本轮）**：`switchMachine` 只换 L1 视图，不清基座样本/写入/分组。
3. **联系显式化（本轮）**：`debugger` 字段、`/api/machines`、绑定/解绑 API。
4. **UI 重组（部分本轮）**：机型面板已加绑定/解绑/调试参数入口；
   顶栏独立“机型视图”标签与两张物理表单单下一轮。
5. **存储迁移**：workspace schema 3，保留 schema 2 读取与一次性迁移。
6. **回归**：每步都补 `tests/test_layers_*.py`，并把 `docs/README/API` 同步。

## 6. 验收清单

- [x] 切机型后原调试器仍 `connected`，`session` 不变；`started_at_ms` 不回零。
- [x] 切机型后历史样本不被清空；通道按名字重映射，缺失通道补 `null`。
- [x] 对已连接源重复 `POST /api/sources/<id>/connect` 返回 `unchanged`，无新会话。
- [x] 空白页面/空 `signals` 的 `/api/config` 不会清空服务端采样集（需显式）。
- [x] 点机型标签只换视图：`S.samples`、写入模块、波形分组不被重置。
- [x] 目标机型未绑定：优先空闲调试器，否则只把当前调试器改绑，不动其它绑定、不重连。
- [x] `/api/machines` 与绑定/解绑/调试参数 API。
- [x] 机型配置面板增加绑定/解绑/编辑调试参数（符号仍在同一面板的 AXF/SVD 区）。
- [ ] 机型配置面板物理拆成“符号”与“调试参数”两张表单（下一阶段）。
- [ ] workspace schema 3 迁移（下一阶段；当前 schema 2 已写入 machine/debugger 字段，旧版本可忽略）。
