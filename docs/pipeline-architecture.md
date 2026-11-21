# MotorScope 信号链架构（Pipeline v5）

> 状态：设计稿 · 替代 Chain v3 / Station v4
> 对象：`scope_server.py`（6006 行）/ `web/app.js`（11071 行）
> 一句话：**两份只追加的日志**——配置日志 **Pipeline** 与样本日志 **SampleStore**；
> **Runtime** 是 Pipeline 编译出的类型化数据流；波形、录制、回放都是样本日志的投影。
>
> **实现进度（2026-11-19）**：P1 只读 + P2 日志/append/可编辑抽屉 + P3 SampleStore/Recorder 已落地；
> 渲染三修（时间桶 / 断点断线 / 稳定右边界）已进 `web/app.js`。P2/P3 默认关闭，启动加
> `--pipeline-log` / `--pipeline-store`。硬件测试只允许 H7-TOOL，入口是 `tests/hw_guard.py`。

![信号链](pipeline-ui-overview.png)

---

## 0. 这版只改名字

v4 的架构保留：两份只追加日志、类型化端口、无损录制、唯一写者。这一版把命名从台架隐喻
（Station / Instrument / Shaper / Trace / Setpoint / Tape）换成**功能名**：看名字就知道它是什么。

v4 的名字问题很具体：

- `Shaper` 可能是滤波，也可能是波形整形；
- `Setpoint` 可能是控制给定，也可能是标定；
- `Tape` 可能是录制，也可能是存储介质；
- `Station` / `Rig` 要先知道“台架”这个隐喻，才知道谁是配置、谁是运行时。

### 0.1 一句话架构

```text
Pipeline 配置日志 ──fold──▶ Pipeline 状态 ──compile──▶ Runtime（类型化数据流）
                                                          │
设备 reader ──▶ SampleStore 样本日志 ◀── 游标 ── Filter ──┘
                    │
                    ├──▶ Wave（Frame 投影 → SSE）
                    ├──▶ Recorder（Recording，无损）
                    └──▶ 回放 / 导出
```

两份只追加的日志，一次 fold、一次 compile，其余都是投影。**没有第三份“当前配置”**。

### 0.2 规模判断：不是更多代码，是更少的隐式行为

| 模块 | 预估 |
|---|---|
| `pipeline/history.py`（事件、快照、fold、冲突重放） | ~250 行 |
| `pipeline/model.py`（Pipeline/Device/Signal/Filter/Wave/Write） | ~200 行 |
| `pipeline/compile.py`（类型检查、读区间合并、claims） | ~250 行 |
| `pipeline/runtime.py`（reader/filter/write 调度） | ~250 行 |
| `pipeline/store.py`（SampleBlock、环形、段文件、游标） | ~350 行 |
| `pipeline/recorder.py`（Recording、无损写、回放） | ~150 行 |
| 后端合计 | **~1500–2000 行** |

和 v3 的估算相当。区别是：这些行为现在散在 `Sampler` / `App` / `SourceManager`
里，以“隐式约定”的形式存在；v5 把它们变成可测试的模块。

**明确不做**：CRDT、actor 框架、消息队列、多进程、分布式采集。这是单机工具，
两条日志 + 一层编译足够；再往上就是给未来的自己加维护成本。

---

## 1. 命名：功能名，不用隐喻

### 1.1 词表

| 层 | 名称 | 中文 | 一句话 | 替换掉 |
|---|---|---|---|---|
| 配置 | **Pipeline** | 信号链配置 | 只追加的配置日志 + 快照 | workspace / document |
| 变更 | **History** | 变更历史 | Pipeline 的事件流 | journal |
| 运行时 | **Runtime** | 运行时 | 编译出的类型化数据流 | plan / rig |
| 机型 | **Profile** | 机型 | 芯片 + 固件 + 符号包 | profile / machine |
| 设备 | **Device** | 设备 | 调试器 / 示波器 / 仿真器 | SourceInstance / device |
| 信号 | **Signal** | 信号 | 一个采样点 | Signal / channel |
| 筛选 | **Filter** | 筛选 | 换算 / 滤波 / 派生 | filter / shaper |
| 波形 | **Wave** | 波形 | 一条波形或表格 | sink / row / trace |
| 写入 | **Write** | 写入 | 写回设备的一个值 | control / setpoint |
| 录制 | **Recorder** | 录制 | 无损块流 → 录制会话 | record / tape |
| 录制会话 | **Recording** | 录制会话 | 一次录制 | session / take |
| 采样块 | **SampleBlock** | 采样块 | 一次读取的批量值 | batch / block |
| 样本库 | **SampleStore** | 样本库 | 块 + 游标 | history / store |
| 帧 | **Frame** | 帧 | 显示投影，不落盘 | frame |

### 1.2 五条规则

1. **一词一层**：`Signal` 只指采样点，`Wave` 只指显示；不再有“channel 既指输入又指列”。
2. **名字 = 职责**：`Filter` 就是筛选，`Write` 就是写入，`Recorder` 就是录制。
3. **不按品牌、不按实现命名**：品牌是 `Device.driver` + `connection` 数据，不是类名。
4. **UI 与代码同词**：界面上的“设备 / 信号 / 筛选 / 波形 / 写入 / 录制”与类一一对应。
5. **前缀约定**：`dev_` `sig_` `flt_` `wav_` `wr_` `rec_`，一眼看出节点类型。

### 1.3 关键取舍

| 选择 | 理由 |
|---|---|
| `Signal` 收窄为采样点 | 现场已经说“信号”；而且 `channel` 在示波器里指输入通道，容易和显示列混 |
| `Wave` 替代 `Trace` / `Row` | 用户看到的就是“波形”；表格也是同一节点的另一种渲染 |
| `Filter` 替代 `Shaper` | 筛选/换算/滤波都在这一层，`Filter` 是最直白的总称 |
| `Write` 替代 `Setpoint` / `Control` | 这一层做的事就是“写入”，`Setpoint` 只覆盖数值给定，不覆盖开关/位域 |
| `Recorder` + `Recording` | 子系统与一次录制分开，避免 `record` 的动词/名词混淆 |
| `Pipeline` + `Runtime` | 配置与执行一对，不用先理解“台架”隐喻 |
| `Profile` 保留 | 现场已经叫“机型/工程”，保留名字；但只存机型+符号，不再存 UI 布局 |

### 1.4 模块改名表

| 现在 | Pipeline v5 | 说明 |
|---|---|---|
| `scope_server.py::App` | `pipeline/api.py` | HTTP 适配 + 动作接口 |
| `scope_server.py::Sampler` | `pipeline/runtime.py` + `pipeline/store.py` | 采样循环拆成 reader + store |
| `scope_server.py::SourceManager` | `pipeline/model.py` + `pipeline/compile.py` | 状态与编译分开 |
| `scope_server.py::SourceWorker` | `pipeline/runtime.py::DeviceReader` | 每设备一个 reader |
| `scope_server.py::Hub` | `pipeline/api.py::SseFanout` | SSE 广播 |
| `profiles.py` | `profiles.py`（保留） | 只存机型+符号；UI 布局迁到 `views/` |
| `record_cache.py` | `pipeline/store.py` + `pipeline/recorder.py` | 块存储与录制分开 |
| `ocd.py` | `pipeline/drivers/openocd.py` | TCL 客户端 + 进程；`plan_regions` 移到 `compile.py` |
| `usb_devices.py` | `pipeline/drivers/probe.py` | 探针枚举 |
| `wave_groups.py` | `pipeline/views.py` | 布局/分组 |
| `screenshot.py` | `pipeline/render.py` | 服务端出图 |
| `gen_signals.py` | `profiles/extract.py` | AXF/头文件/SVD → 符号 |
| `web/app.js` | `web/pipeline/{state,page,inspector,summary}.js` | 拆成 store + 4 个视图模块 |
| `web/index.html` / `style.css` | `web/pipeline/index.html` / `pipeline.css` | 外壳保留 |
| `runtime/workspace.json` | `runtime/pipeline.log.jsonl` | 日志替代文档 |

> `ocd.py` 里的 `TclClient`、`OcdProcess`、`find_openocd` 属于驱动；`plan_regions`
> 属于编译（读区间合并）。拆的时候按这个边界，不要把驱动和调度重新混在一起。

---

## 2. 四个平面

| 平面 | 是什么 | 唯一写者 | 读法 | 失败时 |
|---|---|---|---|---|
| **Pipeline** | 配置 | `append` | fold | 校验拒绝，不落盘 |
| **Runtime** | 执行 | 编译 | 只读快照 | 编译失败不切换，旧 Runtime 继续 |
| **SampleStore** | 事实（样本） | 设备 reader | 游标 | overrun 显式上报 |
| **Views** | 呈现（布局） | UI | 只读 | 不影响采样 |

三条硬规则：

1. **上层不能写下层**：Pipeline 不写 SampleStore，Runtime 不写 Pipeline，Wave 不改任何数据。
2. **只有 SampleStore 有数据**：Frame 是投影，CSV 是投影，表格也是投影。
3. **Views 可重建**：删掉 `views/` 不会丢一个采样点。

---

## 3. Pipeline：配置日志

### 3.1 事件

```json
{"seq": 42, "ts": "2026-11-18T22:37:05.123+08:00", "actor": "tab-A",
 "op": "signal.update", "id": "sig_rpm", "body": {"rate": 100}}
```

- `seq` 单调递增，是唯一的版本号；没有第二个 `rev`。
- 客户端提交事件时**不带 `seq`**，由 `append` 分配；带 `seq` 的只用于回放/测试。
- `actor` 是客户端 id（`tab-A` / `api` / `cli`），用于冲突提示和 History。
- `update` 的 `body` 是**部分字段**；`add` 的 `body` 是完整节点；`remove` 的 `body` 是 `{detach|cascade}`。

### 3.2 状态

```text
Pipeline {
  seq,
  profiles: {mid: ProfileRef},   // id/name/hash，符号表在 profiles/ 下
  devices:  {iid: Device},
  signals:  {cid: Signal},
  filters:  {sid: Filter},
  waves:    {tid: Wave},
  writes:   {pid: Write},
  settings:    {display_rate, epoch, active_view}
}
```

`state = fold(snapshot, log[snapshot.seq+1..])`。fold 是纯函数，不做 IO；加载、SSE 重放、测试都用同一个函数。

### 3.3 快照与压缩

```text
runtime/pipeline.snapshot.json   # {seq, state}
runtime/pipeline.log.jsonl       # 最近 1000 条；加载时只回放 seq > snapshot.seq
```

- 每 200 条事件或 1 MB 写一次快照；**日志额外保留最近 1000 条**（含快照已覆盖的），
  这样最近 1000 次修改仍能做冲突检测。
- 加载时只回放 `seq > snapshot.seq` 的事件；早于日志保留窗口的 `base_seq` 返回 `stale_client`，客户端整份重载。
- 快照用 tmp + `os.replace`，损坏时回退到“上一条快照 + 全量日志”。

### 3.4 撤销

撤销不是删除事件，而是**追加反向事件**：

```http
POST /api/pipeline/undo  {"seq": 41, "actor": "tab-A"}
```

`signal.update` 的反向是“把旧值再 update 一次”；`add` 的反向是 `remove`。
撤销也走 `append` 的冲突检测：如果目标事件之后同一字段又被别人改过，撤销返回 409，
不静默覆盖。这样 History 里能看到“改错了 → 撤回”，而不是一段历史凭空消失。

### 3.5 校验

`append` 之前：

| 检查 | 级别 |
|---|---|
| schema / 必填字段 | error |
| 引用的 profile / device / signal / filter 存在 | error |
| 端口类型匹配（Signal 要 mem，Filter/Wave 要 num） | error |
| Filter 依赖无环 | error |
| 同一探针 serial 被两个 enabled `openocd` Device 使用 | warning（P2 连接态明确后升级 error） |
| 地址对齐、size ∈ {1,2,4}、位域范围 | error |
| Write 地址在 RAM/SFR 允许区间 | error |
| 符号在 Profile 里存在 | warning（允许 unresolved） |
| 同一设备上 addr+decode 重复 | warning |

error 拒绝 append（422）；warning 只标黄。**符号丢失不删配置**——固件重编译是常态。

### 3.6 事件目录

| op | id | body 关键字段 |
|---|---|---|
| `device.add` | `dev_*` | label、driver、connection、profile、enabled |
| `device.update` | `dev_*` | 同上，部分字段 |
| `device.remove` | `dev_*` | `{detach, cascade}` |
| `signal.add` | `sig_*` | device、symbol、addr、decode、rate |
| `signal.update` / `signal.bind` | `sig_*` | rate / `{symbol, addr}` |
| `filter.add` / `update` / `remove` | `flt_*` | inputs、ops、unit |
| `wave.add` / `update` / `remove` | `wav_*` | inputs、render、pane、axis |
| `write.add` / `update` / `remove` | `wr_*` | device、addr、encode、limits、interlock |
| `device.profile` | `dev_*` | `{profile}`（换机型） |
| `setting.update` | — | `{display_rate, active_view}` |

---

## 4. Runtime：类型化数据流

### 4.1 端口类型

| 类型 | 产出 | 消费 | 含义 |
|---|---|---|---|
| `mem` | Device | Signal、Write | 目标地址空间 |
| `value` | Signal、Filter | Filter、Wave、Write | 数值流（一个信号或筛选输出） |
| `command` | Write | Device | 写命令 |

连接规则在编译期检查，非法接线**写不进 Pipeline**：

- Signal 必须且只能接一个 `mem`；
- Filter 的每个输入必须是 `value`，输出一个 `value`；
- Wave 的输入是 1..N 个 `value`；
- Write 的 `device` 必须是 `mem` 的持有者，`interlock` 可选一个 `value`。

### 4.2 编译

```text
compile(Pipeline) -> Runtime {
  seq,
  ports:    [{id, type, owner}],
  edges:    [{from, to, type}],
  readers:  [{device, rate, signals, regions}],
  filters:  [拓扑序],
  writers:  [writes],
  waves:    [...],
  recorder: {...}
}
```

编译做四件事：

1. **解析引用、检查类型、判环**；
2. **合并读区间**：按 `(device, rate)` 分组，把地址按 `(addr, size)` 排序合并成块，
   沿用现有的 `ocd.plan_regions` 和探针代价标定；
3. **钳制速率**：`rate ≤ driver.max_rate`，RISC-V 的 50 Hz 上限按设备生效；
4. **计算探针占用**：`serial → dev_*`，重复直接编译失败。

### 4.3 示例

```text
Runtime(seq 42)
  readers:
    dev_mcu1 @200Hz → sig_rpm, sig_iqa, sig_vdc
    dev_mcu2 @100Hz → sig_temp
  filters:
    flt_rpm  = scale(sig_rpm, 0.1)              # rpm
    flt_iqa  = ema(scale(sig_iqa, 0.01), 20ms)  # A
    flt_pwr  = mul(flt_vdc, flt_iqa)             # W
  writers:
    wr_speed → dev_mcu1 @ 0x2000_00A0
  waves:
    wav_main ← flt_rpm, flt_iqa
  recorder:
    rec_main ← raw + flt_*
```

### 4.4 原子切换

- 新 Runtime 编译在副本上完成，校验通过后在 **tick 边界**替换指针；正在飞行的读请求用旧 Runtime 完成。
- 编译失败（例如机器符号缺失）**不切换**，旧 Runtime 继续跑；Pipeline 里的事件仍然有效，
  Runtime 上标 `degraded` 并给出原因。
- 这样“改错一个信号”不会让整条采样链停摆，也不会回滚用户的配置。

---

## 5. SampleStore：事实日志

### 5.1 SampleBlock

```json
{"device": "dev_mcu1", "seq": 881,
 "t0_ms": 12873.0, "dt_us": 5000,
 "signals": ["sig_rpm", "sig_iqa"],
 "values": [[12034, -118], [12040, -120]]}
```

- 一台设备一个块流；`seq` 在设备内单调。
- `values` 是原始字（raw），解码/标定在读取时做。
- 慢设备（15 Hz 示波器）自然产生稀疏块，不需要“保持上次值”伪装成满帧。

### 5.2 环形缓冲 + 段文件

```text
内存：ring[4096] 每台设备
磁盘：.recordings/<rec>/<device>/000001.blk
      .recordings/<rec>/derived/<filter>/000001.blk
```

- 环形缓冲服务实时 Wave 与 Write 互锁（只要最新值）。
- 段文件服务 Recorder 与回放；复用现有 `record_cache` 的块压缩格式，改成按设备分文件。
- 段文件只追加，不重写；Recording 结束后只读。

### 5.3 游标与 overrun

```text
cursor = {consumer, device, next_seq}
read_since(cursor, limit) -> [SampleBlock]
```

- Filter 每个输入一个游标；Recorder 每台设备一个游标；Wave 用 `latest`，不用游标。
- 如果 `next_seq < ring.oldest`：**overrun**。跳过丢失段，记一条告警，UI 在波形/录制上显示
  “丢块 N”，绝不静默补齐。
- 录制优先于显示：Recorder 跟不上时先降显示帧率，不降录制。

### 5.4 Frame 是投影

```json
{"t": 12873.4, "fseq": 9981,
 "v": {"sig_rpm": [12034, 12034], "flt_rpm": [null, 1203.4]},
 "stale": ["sig_temp"]}
```

- 合成器按显示时钟（默认 60 fps）从 SampleStore 取每个 series 的最新值，拼成稀疏帧。
- `fseq` 是帧序号，和 Pipeline 的 `seq` 不是一回事；混用会让日志对不上。
- `stale` = 采样年龄超过 `3 / rate` 的信号；UI 标灰，不伪装成新数据。
- **Frame 不落盘**。历史查询直接读 SampleStore 块，所以回看是原始精度，不是 60 fps 的抽稀结果。

### 5.5 为什么不再用 fusion

v3 的 fusion 是“一个线程按显示时钟拉所有源的最新值”。它适合画图，不适合录制：

- 显示 60 fps、采样 200 Hz → 每 3~4 个样本只取 1 个；
- 多消费者（显示/录制/派生/触发）速度不同，fusion 只能服务最快或最慢的那个；
- 回放只能回到 fusion 的采样点，回不到原始块。

SampleStore + 游标把“采样”和“消费”解耦：想快就快，想全就全，互不拖累。

---

## 6. Recorder：无损录制

### 6.1 Recording

```json
{"id": "rec_20261118_2201", "pipeline_seq": 42, "runtime_seq": 42,
 "started_at": "2026-11-18T22:01:12+08:00",
 "signals": [{"id": "sig_rpm", "name": "motor.rpm", "decode": {"size": 4}}],
 "filters": [{"id": "flt_rpm", "version": 3, "ops": [{"op": "scale", "k": 0.1}]}]}
```

- 开始时冻结：Pipeline seq、Runtime seq、信号 schema、Filter 版本（每次参数变更递增）。
- 布局不在 Recording 里：回看时用当前 View 渲染 Recording 的块，布局变化不影响数据。
- 之后 UI 再怎么改配置，这个 Recording 的 meta 不改写。
- 回看时用 Recording 内的 schema 渲染，不受当前 Pipeline 影响。

### 6.2 无损

- Recorder 订阅每台设备的 SampleBlock 流，顺序写段文件；不经过 Frame。
- 派生的 `flt_*` 也按块写入（带 Filter 版本），回放时不需要重跑滤波。
- 跟不上时显式 `overrun`；不静默丢。

### 6.3 回放

```text
打开 Recording → ReplayRuntime（readers 换成段文件游标）→ 同一个 Wave 渲染
```

- 回放不连接任何设备，不改 Pipeline。
- 按时间 seek = 找段文件里的块偏移，不重采样。
- 可导出为新的 Recording（裁剪），原 Recording 不变。

### 6.4 导出

- CSV：一列一个 Signal，缺块留空，不插值。
- 单位/标定取 Recording 里冻结的 Filter 版本；不取当前配置。
- 截图按当前 Wave 渲染，但数据来自 Recording 的块。

---

## 7. 控制面

### 7.1 唯一配置写入口

```http
POST /api/pipeline/append
{
  "base_seq": 42,
  "actor": "tab-A",
  "events": [
    {"op": "signal.update", "id": "sig_rpm", "body": {"rate": 100}}
  ]
}
```

成功：

```json
{"ok": true, "seq": 43, "runtime": {"seq": 43, "valid": true}}
```

冲突：

```json
{"ok": false, "code": "conflict", "seq": 42,
 "conflict": {"id": "sig_rpm", "path": "rate",
              "server": 100, "client": 200, "by": "tab-B", "event_seq": 41},
 "state": {"...": "当前 fold 后的状态"}}
```

### 7.2 冲突检测：重放日志

- `base_seq == seq` → 直接追加。
- 否则重放 `(base_seq, seq]` 的事件，收集同一 `id` 上被改过的字段路径；
  与新事件的路径求交集。空交集 → 自动合并；有交集 → 409。
- 两个客户端改不同节点/不同字段，永不冲突。
- `base_seq` 早于日志保留窗口 → 409 `stale_client`，整份重载。
- 不需要单独的 journal 文件：**History 就是日志本身**。

### 7.3 动作不是事件

| 动作 | 接口 | 进哪本账 |
|---|---|---|
| 连接 / 断开 / 重连设备 | `POST /api/devices/<id>/connect` 等 | `actions.jsonl` |
| 写内存 / 复位 | `POST /api/writes/<id>/write`、`/api/devices/<id>/reset` | `actions.jsonl` |
| 开始 / 停止录制 | `POST /api/recordings/start` / `/stop` | `actions.jsonl` |

动作只改运行时状态，**不增加 Pipeline seq**。否则点一次“连接”就制造一次配置修订，
两个客户端会莫名其妙地 409。

### 7.4 Write 写路径

```text
Wave/UI → Write → 写队列（每设备一条）→ Runtime reader（同一把传输锁）
          → 写入 → 读回校验 → actions.jsonl
```

- 写目标由 Write 节点固定，请求不能改投；兼容接口 `/api/write` 必须带 `device`，
  缺了 400，离线 409，**绝不回退到别的设备**。
- 互锁（`interlock.signal` / `min` / `max`）在服务端再校验一次，不依赖 UI。
- 限幅、步进、地址区间在编译期和写入时各校验一次。
- 写队列与采样共用设备锁：写优先一个 tick，写完继续读，不会和 TCL socket 抢。

### 7.5 探针占用

`compile()` 计算 `claims: serial → dev_*`。当前快照不知道“此刻谁连着”，所以重复占用先记
`probe_shared` warning，不阻断 Runtime；P2 由连接态接管后升级为 error。`sim` / `attach` 不占用探针。

```json
{"ok": false, "code": "invalid",
 "errors": [{"path": "devices.dev_mcu2.connection.serial",
             "code": "probe_busy", "owners": ["dev_mcu1"],
             "message": "S/N 0700A31C 已被 dev_mcu1 占用"}]}
```

冲突在“改配置”时暴露，而不是在“点连接”时炸。

---

## 8. 持久化：所有权矩阵

| 数据 | 文件 | 唯一写者 | 读法 | 生命周期 |
|---|---|---|---|---|
| 配置事件 | `runtime/pipeline.log.jsonl` | `append` | fold / History | 滚动 + 快照 |
| 配置快照 | `runtime/pipeline.snapshot.json` | 压缩器 | 启动加载 | 每 200 事件 |
| 动作审计 | `runtime/actions.jsonl` | 动作接口 | 审计 | 滚动 |
| 机型 | `profiles/<mid>/profile.json` | 导入向导 | 只读引用 | 长期 |
| 符号 | `profiles/<mid>/symbols.json` | 符号重建 | 只读引用 | 可重建 |
| 视图 | `views/<vid>.json` | UI | 前端 | 长期，独立 version |
| 录制会话 | `.recordings/<rec>/` | Recorder（开始时写一次） | 只读 | 按保留策略淘汰 |
| UI 偏好 | localStorage | 浏览器 | 浏览器 | 可丢 |

```text
runtime/
  pipeline.log.jsonl
  pipeline.snapshot.json
  actions.jsonl
profiles/<mid>/
  profile.json          # 芯片 + 固件 + 符号源 + 连接默认值
  symbols.json
views/
  view_main.json
.recordings/
  rec_20261118_2201/
    meta.json
    dev_mcu1/000001.blk
    derived/flt_rpm/000001.blk
```

**迁移是一次性的，不是双写。** `--migrate-pipeline` 读旧文件，生成第一批事件，旧文件改名 `.legacy`。
迁移后不再读旧文件；不做“读时自动迁移”，那正是现在多个写者的来源。

---

## 9. API

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/pipeline` | `{seq, state, runtime}` |
| `POST` | `/api/pipeline/append` | 唯一配置写入口 |
| `GET` | `/api/pipeline/history` | `?since=` History |
| `POST` | `/api/pipeline/append` | 唯一配置写入口（需 `--pipeline-log`） |
| `POST` | `/api/pipeline/undo` | 追加反向事件（需 `--pipeline-log`） |
| `GET` | `/api/samples/blocks` | `?device=&since=&limit=` 原始块（需 `--pipeline-store`） |
| `GET` | `/api/recordings` | 录制列表 / 当前状态（需 `--pipeline-store`） |
| `POST` | `/api/recordings/start` · `/stop` | 开始 / 停止录制 |
| `GET` | `/api/recordings/<id>` | 回放：meta + 每设备块 |
| `POST` | `/api/pipeline/undo` | 追加反向事件 |
| `GET` | `/api/samples/blocks` | `?device=&since=` 原始块 |
| `GET` | `/api/frames` | `?since=` 补帧（SSE 断线） |
| `POST` | `/api/devices/<id>/connect` | 动作 |
| `POST` | `/api/writes/<id>/apply` | 动作，目标由 Write 节点固定 |
| `POST` | `/api/recordings/start` · `/stop` | 动作 |
| `GET` | `/api/recordings` · `/api/recordings/<id>` | 录制会话列表 / 回放 |
| `GET` | `/api/views` · `PUT /api/views/<id>` | 布局 |

SSE：

```text
event: pipeline  data: {seq, actor, events}
event: frame    data: {t, fseq, v:{series:[raw,val]}, stale:[...]}
event: device data: {id, state, error, rate}
event: overrun  data: {recording?, device, dropped}
```

兼容层（P2–P4）：

| 旧接口 | 行为 |
|---|---|
| `GET /api/status` / `/api/config` | 保留形状，追加 `pipeline_seq` / `runtime_seq` |
| `POST /api/config` | 适配器：diff → 事件 → `append`；仍是单写者 |
| `GET /api/history` | 由 SampleStore 块投影成旧列数组；保留一个版本 |
| `/api/read` / `/api/write` / `/api/reset` | 必须带 `device`；缺失 400，未知/离线 409 |
| `/api/sources/*` | P2 起是 `device` 的别名；P5 删除 |

---

## 10. 前端

### 10.1 页面

![检视器](pipeline-ui-drawer.png)

![只读抽屉（左侧为波形页占位）](pipeline-drawer-preview.png)

![可编辑抽屉（真实波形页）](pipeline-live-edit.png)

- 左：6 级信号链，每行 `编号 + 标题 + 摘要 + 状态 + ›`。
- 右：检视器，三个 tab：**基本 / 高级 / 诊断**；保存 = `append(base_seq, events)`。
- 顶栏：`seq`、设备/信号计数、冲突状态。
- 冲突：顶部横条，提供“查看差异并重放 / 采用服务端 / 先放着”。

每行摘要来自服务端 `state` 的同一个投影函数；界面不自己算计数。

### 10.2 状态模型

```js
S = {
  state: {...},                 // fold 后的 Pipeline（唯一真值）
  seq: 42,
  runtime: {...},               // 编译结果（只读）
  store: {cursor, overrun},     // 样本游标
  view: {...},                  // 布局（独立 version）
  drafts: Map<nodeId, patch>,   // 未提交的编辑
  actor: "tab-A"
}
```

- `rows()` / `signals()` / `index` 都是 selector：从 `state.signals` 派生，不再是真值。
- 只有 `drafts` 是本地可变状态；保存成功后清空，并采用服务端返回的 `state`。
- SSE `pipeline` 到达时：`drafts` 为空 → 直接替换；非空 → 提示“配置已在别处更新”，不静默覆盖。
- localStorage 只存 `actor`、抽屉宽度、上次打开的级。

### 10.3 三种异常

| 状态 | 表现 | 动作 |
|---|---|---|
| `unresolved`（符号丢失/引用失效） | 行内红 chip + 原因 | 重新绑定 / 手填地址，不删配置 |
| `stale` / `overrun`（数据旧/丢块） | 数值灰、行尾 `陈旧 1.2s` / `丢块 3` | 显示设备状态，不静默补 |
| `conflict`（409） | 顶部横条 + 字段 diff | 重放 / 采用服务端 |

![冲突](pipeline-ui-conflict.png)

### 10.4 渲染：固定窗口，按时间映射

浏览器侧不需要跟着 200 Hz 重画；它只需要**按时间**把样本放到固定宽度的窗口里。

```text
x = (t - window_start) / window_ms * canvas_width
```

四条规则：

1. **窗口时长固定，画布宽度固定**：默认 20 s；点数随速率变化，宽度不变。
   禁止用样本序号当 x（`x = i / count * width`），否则速率一变波形就伸缩。
2. **按时间桶抽稀**：每像素列取该时间桶内的 min/max，保留尖峰；
   不要按样本数分桶，否则 200 Hz 段和 15 Hz 段的包络密度不一致。
3. **断点要断线**：相邻样本间隔 > 3× 中位采样间隔 → 断开路径并画灰/红带；
   不跨断点连线，否则 1 s 的掉线会画成一条“趋势”。
4. **右边界用显示时钟**：不要用最后一个样本的 `lastT` 当窗口右端；
   数据晚到就晚画，整条波形不横跳。慢源保持上一点并标 `stale`，不伪造新点。

性能预算（12 通道）：

| 场景 | 点数 | 做法 |
|---|---|---|
| 20 s @ 200 Hz | 48k | 每像素 min/max，约 2×1300 点/通道 |
| 400 s 历史 | 960k | 时间桶抽稀 + 只在 dirty 时重绘 |
| 200 Hz 实时 | 每帧 ~3.3 个新点/通道 | 60 fps 合并绘制，不按样本触发重绘 |

> 已落地：`tracePoints` 改为按时间桶抽稀、断点处切段不连线、右边界改用 `liveEndMs()` 显示时钟；
> `XOf(t)` 与 `rawEnvelope` 保持原样。

> 可交互验证：[`render-200hz-demo.html`](render-200hz-demo.html)（200 Hz + 抖动 + 1.2 s 断点 + 15 Hz 慢源；
> 切换 200/100/50/20 Hz，窗口宽度始终 20 s）。

---

### 10.5 硬件测试边界

自动化测试默认不碰硬件；需要上板时**只允许 H7-TOOL**：

```bash
MOTORSCOPE_HW=1 MOTORSCOPE_PROBE=h7tool python -m unittest discover -s tests -p 'test_hw_*.py' -v
```

`tests/hw_guard.require_h7tool()` 会跳过未设置 `MOTORSCOPE_HW=1` 的用例，也会跳过
WCH-LinkE / J-Link / ST-Link / 通用 CMSIS-DAP——这些探针没有经过这块电机板的安全验证。
本里程碑（P1）全部是纯单元测试，没有连接任何调试器。

---

### 10.6 现在怎么跑

```bash
# 只读链路（默认，不改变现有行为）
python scope_server.py --sim-connect

# 可编辑链路 + 事件日志
python scope_server.py --sim-connect --pipeline-log

# 再加 SampleStore / Recorder（无损块流）
python scope_server.py --sim-connect --pipeline-log --pipeline-store
```

硬件测试（只允许 H7-TOOL）：

```bash
MOTORSCOPE_HW=1 MOTORSCOPE_PROBE=h7tool \
  python -m unittest discover -s tests -p 'test_hw_*.py' -v
```

---

## 11. 迁移路线

原则：**绞杀者模式**，新模块并行上线，开关控制，每阶段可回滚。

| 阶段 | 内容 | 验收 | 回滚 |
|---|---|---|---|
| **P0 观测**（1–2d） | 给所有写路径打点：谁、写了哪份文件、seq/摘要；跑绿现有测试；录一天真实操作 | 能还原任意一次覆盖的前后现场 | 无行为变化 |
| **P1 日志影子**（2–3d）✅ | `pipeline/history.py` + `model.py` 从旧状态构建第一批事件；`GET /api/pipeline` 只读；旧状态每变一次就 shadow-fold，diff 报警 | 连续操作 30 min，shadow diff 恒为空 | 关闭 `/api/pipeline` |
| **P2 控制面接管**（3–4d）◐ | `append`/`undo`/日志/可编辑抽屉已上线；旧写端点保留并镜像成事件（`sync_pipeline_from_runtime`）；`_save_legacy_primary` / `_sync_app_primary` 留到 P5 删 | 两标签页改不同设备不冲突；同字段 409；重启 seq 连续；迁移一次成功 | 保留 legacy 镜像一个版本（只写不读） |
| **P3 SampleStore + Recorder**（3–5d）◐ | 模块/API/worker 接线完成（`--pipeline-store`）；默认关闭，旧 `record_cache` 仍是主录制；Frame 投影待接 | 录制块数 = 采样块数；200 Hz 下 0 丢块；回放精度到块 | 开关切回旧 history |
| **P4 前端信号链**（4–6d） | 新页面 + 检视器；`S.rows` 改 selector；localStorage 只留偏好；删回显逻辑 | 每行摘要与 `/api/pipeline` 一致；换浏览器/刷新一致 | 旧页面保留一个版本 |
| **P5 清理**（2–3d） | 删 `App` 单例、`Sampler`、`SourceManager`、旧 config 端点 | 全测试绿；`grep` 不到“主源回退”；文档同步 | git revert |

第一批 PR 建议只做两件低风险的事：

1. **读写复位必须带 `device`**：缺了 400，删掉主源回退。纯安全修复，不改数据结构。
2. **停止 `save_profile_config → record_cache.set_config` 的会话改写**：Recording 的 meta 只在开始时写。

---

## 12. 验收场景

1. 两台设备都有 `motor.rpm`：各自 Signal，互不覆盖；删一台，另一台波形不变。
2. 启动时机型 A active、旧 workspace 的 primary 是 B：不再把 A 装到 B；两台各按自己的机型显示。
3. 两个标签页：A 改 mcu1 速率、B 改 mcu2 速率，都成功；同改 mcu1 速率 → 后写 409 + diff。
4. 拔掉 mcu2：波形变 stale/红，采样继续、SampleStore 不断；重连从当前时刻续，不补假点。
5. 写请求不带 device → 400；带离线 device → 409，绝不落到别的设备。
6. 固件重编译符号丢失：Signal 变 `unresolved`，配置保留；重新绑定后地址更新，旧块仍可读。
7. 改标定：无状态 Filter 按新参数重投影旧块，不重采样；有状态 Filter 从变更点起新 version。
8. 回看 Recording：用 Recording 内冻结的 schema 渲染，不受当前 Pipeline 修改影响。
9. 采样中 append：新 Runtime 在 tick 边界生效，不丢块、不中断设备。
10. 断开全部：Pipeline seq 不变，只有状态变 `waiting`。

---

## 13. 需要拍板的决策

| # | 决策 | 建议 | 影响 |
|---|---|---|---|
| 1 | 是否接受“两份只追加日志” | **接受**：配置日志 + 样本日志 | 换来唯一写者、撤销、无损录制 |
| 2 | 标定/滤波放服务端还是前端 | **服务端**（一份实现；录制/告警/派生共用） | 改标定走一次 append；多客户端一致 |
| 3 | 录制是否改为订阅 SampleBlock | **是** | 无损；显示帧率不再影响数据 |
| 4 | UI 布局是否从 `profiles/<mid>/config.json` 迁到 `views/` | **是** | 切机型不再带布局；迁移一次 |
| 5 | 多标签并发编辑 | **要**：`base_seq` + 日志重放 | 再也不会静默互相覆盖 |
| 6 | `primary` 是否删除行为语义 | **删除**，只留 UI 的“当前查看” | 读/写不再有隐式目标 |

---

## 附录 A：旧字段 → 新字段

| 现在 | Pipeline v5 | 说明 |
|---|---|---|
| `SourceInstance` | `Device` | 连接 + 机型 + 状态 |
| `SourceInstance.profile_id` | `Device.profile` | 符号包与硬件解耦 |
| `Signal` | `Signal` | 取点：symbol/addr/decode/rate |
| `Signal.scale/offset/unit` | `Filter` | 纯投影，不写回 Signal |
| `signal_flags`（表/波/写） | `Wave` / `Write` | 开关变成显式节点 |
| `wave.groups` | `View` | 布局与采样解耦 |
| `sampler.signals`（列顺序） | `Frame.v`（稀疏映射） | 不再有“第 i 列” |
| `history` 行数组 | `SampleStore` 的 SampleBlock | 按 Signal 查询，不重排 |
| `record_cache` 会话 | `Recording` | 冻结 schema + 块 |
| `profiles/<pid>/` | `profiles/<mid>/` | 只留机型与符号 |
| `S.rows` / `S.signals` / `S.index` | `select(state, view)` | 派生，不落盘 |
| `rev` / `journal` | `seq` / `History` | 一套机制 |

## 附录 B：事件 Schema（节选）

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "type": "object",
  "required": ["seq", "ts", "actor", "op"],
  "properties": {
    "seq": { "type": "integer", "minimum": 1 },
    "ts": { "type": "string", "format": "date-time" },
    "actor": { "type": "string" },
    "op": {
      "enum": [
        "device.add", "device.update", "device.remove",
        "signal.add", "signal.update", "signal.bind", "signal.remove",
        "filter.add", "filter.update", "filter.remove",
        "wave.add", "wave.update", "wave.remove",
        "write.add", "write.update", "write.remove",
        "device.profile", "setting.update"
      ]
    },
    "id": { "type": "string", "pattern": "^(dev|sig|flt|wav|wr|rec)_[a-z0-9]{3,16}$" },
    "body": { "type": "object" }
  }
}
```

## 附录 C：术语

| 术语 | 含义 |
|---|---|
| **Pipeline** | 只追加的配置日志；配置的唯一真值 |
| **History** | Pipeline 事件的可读视图（谁、何时、改了什么） |
| **Runtime** | Pipeline 编译出的类型化数据流；只读快照 |
| **Profile** | 机型：芯片 + 固件 + 符号包 |
| **Device** | 一台调试器/示波器/仿真器 |
| **Signal** | 设备上的一个取点（symbol/addr/decode/rate） |
| **Filter** | 标定/滤波/派生，纯函数或流式算子 |
| **Wave** | 一条波形或表格 |
| **Write** | 写回设备的一个值 |
| **Recorder / Recording** | 录制子系统 / 一次录制会话 |
| **SampleBlock** | 一台设备一次读取的批量值 |
| **SampleStore** | 只追加的样本事实；环形 + 段文件 |
| **Frame** | 显示投影，不落盘 |
| **seq** | Pipeline 的事件序号，唯一的配置版本号 |

## 附录 D：信号源模块（sources/）

每种连接方式一个独立模块，注册进包级注册表，`scope_server` 与前端都不再
switch(kind)：

```
sources/
  base.py          SourceKind 基类 + ConnectionSpec/LaunchSpec + register()
  hid_debugger.py  openocd：CMSIS-DAP/DAPLink，服务自己起 openocd.exe
  attach.py        attach：外部 TCL 端点（CH906A 等自定义调试器）
  sim.py           sim：仿真，不碰硬件
```

约定：

* 每模块声明自己的连接字段（`ConnectionSpec`）与硬件启动（`LaunchSpec`），
  实现 `open()`/`teardown()`；模块之间不互相 import。
* 新增一种调试器 = 新建 `sources/<kind>.py` + `@register`，服务端
  `SOURCE_KINDS`、`/api/sources/kinds`、前端"连接方式"下拉自动跟上。
* 连接参数只保留本 kind 声明的字段（`ConnectionSpec.normalize`），杂键不落盘。
* 一颗物理探针同时只归一个源（`SourceManager._check_probe_exclusive`）。
* `GET /api/sources/kinds` 返回注册表描述表（字段/默认值/是否需要机型），
  前端专用面板（openocd/attach）之外的新 kind 自动渲染通用字段表。
