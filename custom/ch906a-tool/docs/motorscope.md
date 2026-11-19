# 把 CH906A 当作 MotorScope 的 TCL 伪 MCU

MotorScope 的 **附加 TCL（attach）** 源本质是一个 OpenOCD Tcl-RPC 端点：
它按地址发 `ms_read` / `mww`，读回 32 位字或写寄存器。本工具启动一个“假 OpenOCD”，
把 CH906A 映射到一组 SFR 寄存器，并在 MotorScope 里注册一个同名型号：

```
CH906A ──USB串口──▶ ch906a scope ──TCL(0x1a 分隔)──▶ MotorScope attach 源
                     轮询 DATA? / 写 VSET/ISET/...      型号 CH906A + 寄存器表
```

- **读**：电压、电流、设定值、输出状态、功率等；
- **写**：`VSET` / `ISET` / `RES` / `CTRL`（输出、量程），像 MCU 写寄存器一样；
- `SENSE` 仍被安全策略锁定为关，不允许通过 TCL 打开；
- 另有一个网页写入面板，用“双输入一致 + 允许开关”做 VSET 的强联锁（见第 5 节）。

型号与寄存器表已直接加到：

```
D:\Code\motor-scope\profiles\CH906A\profile.json
D:\Code\motor-scope\profiles\CH906A\signals.json
D:\Code\motor-scope\profiles\index.json   # items 里新增 CH906A
```

---

## 1. 寄存器映射

### 1.1 SFR 寄存器（型号 CH906A）

| 地址 | 名称 | 读写 | 原始值单位 | MotorScope scale | 说明 |
|---|---|---|---|---|---|
| `0x40000000` | `VMEAS` | R | µV | `1e-6` → V | 实测电压 |
| `0x40000004` | `IMEAS` | R | µA | `1e-6` → A | 实测电流 |
| `0x40000008` | `VSET` | R/W | **mV** | `1e-3` → V | 电压设定（3700 = 3.7 V） |
| `0x4000000C` | `ISET` | R/W | **mA** | `1e-3` → A | 电流设定（10 = 0.01 A） |
| `0x40000010` | `CTRL` | R/W | 位域 | — | bit0 `OUT_EN`；bit1-2 `RANGE`；bit3 `SENSE` |
| `0x40000014` | `RES` | R/W | **mΩ** | `1e-3` → Ω | 内阻（80 = 0.08 Ω） |
| `0x40000018` | `STATUS` | R | 位域 | — | bit0 `OUT`；bit1 `SENSE`；bit2 `VALID` |
| `0x4000001C` | `SAMPLE` | R | 计数 | — | 采样计数 |
| `0x40000020` | `POWER` | R | µW | `1e-6` → W | 电压 × 电流 |
| `0x40000024` | `ID` | R | — | — | 固定 `0x906A`（36970） |

`CTRL` 位：

| 位 | 名称 | 说明 |
|---|---|---|
| 0 | `OUT_EN` | 0=关输出，1=开输出 |
| 1-2 | `RANGE` | 0=低量程，1=高量程，2=自动 |
| 3 | `SENSE` | 写 1 会被拒绝；读回仍为 0 |

`STATUS` 位：

| 位 | 名称 | 说明 |
|---|---|---|
| 0 | `OUT` | 实际输出状态 |
| 1 | `SENSE` | 实际远端测量状态（应恒为 0） |
| 2 | `VALID` | 采样数据是否新鲜 |

> 写入使用**原始整数**：`VSET=3700` 表示 3.7 V，`ISET=10` 表示 0.01 A，
> `RES=80` 表示 0.08 Ω。MotorScope 的写表不会自动按 scale 换算，这是 MCU 式写法的正常行为。

### 1.2 旧 RAM 伪地址（兼容）

| 地址 | 内容 |
|---|---|
| `0x20000000` | 电压（µV） |
| `0x20000004` | 电流（µA） |
| `0x20000008` | 采样计数 |
| `0x2000000C` | 数据新鲜标志 bit0 |

旧版自定义信号仍可用；新接入建议直接用 `CH906A` 型号的 SFR 寄存器。

---

## 2. MotorScope 型号 / 寄存器表

`profiles/CH906A/signals.json` 里包含：

- **14 个变量**：`CH906A.voltage`、`CH906A.current`、`CH906A.vset`、`CH906A.iset`、
  `CH906A.output`、`CH906A.range`、`CH906A.sense`、`CH906A.resistance`、
  `CH906A.output_state`、`CH906A.sense_state`、`CH906A.valid`、`CH906A.sample_count`、
  `CH906A.power`、`CH906A.device_id`；
- **1 个外设寄存器块** `CH906A`（base `0x40000000`），10 个寄存器，`CTRL`/`STATUS` 带位域；
- **默认显示** 6 路：电压、电流、VSET、ISET、输出状态、功率；
- `profile.json`：`mcu=CH906A`、`arch=cw32`、`source={}`，不依赖 AXF/ELF。

在 MotorScope 里：

1. “新增输入源” → **附加 TCL** → 选型号 **CH906A**（或走 `--motorscope auto` 自动建）；
2. 连接 `127.0.0.1:6767`；
3. 信号 / 寄存器表里即可选 `CH906A.*`，写表可写 `vset/iset/resistance/output/range`。

> **源类型必须是“附加 TCL”，不要选 OpenOCD。** CH906A 是伪 MCU，不接真实 SWD；
> 选 OpenOCD 会去连 H7-TOOL/目标芯片，读不到 6767 的数据。
> 如果已经误建成 OpenOCD，运行 `scope --motorscope auto` 会把同名源自动改成 attach。
>
> 新加型号不会改变当前激活机型；`profiles/index.json` 的 `active` 仍是原来的 N32G003。
> 若型号列表没刷新，刷新页面或重启 MotorScope。

---

## 3. 快速开始

前提：MotorScope 已启动（默认 <http://127.0.0.1:8765>，当前实测在 8899）。

### 3.1 先设置并打开 CH906A 输出

桥运行时会独占串口，普通 CLI 连不上；所以先设好电源：

```bat
cd /d D:\Code\tools\CH906A
python -m ch906a --port COM21 vset 3.7
python -m ch906a --port COM21 iset 0.01
python -m ch906a --port COM21 output on
```

### 3.2 启动桥并自动配置 MotorScope

```bat
python -m ch906a --port COM21 scope --motorscope auto
```

> 用 `start_ch906a_scope.cmd` 启动时会要求手动输入 **YES**；桥没有注册 Windows 服务、
> 计划任务或开机启动项，也不会被 MotorScope 自动拉起。

或指定地址：

```bat
python -m ch906a --port COM21 scope --motorscope http://127.0.0.1:8899
```

正常输出：

```text
CH906A TCL 桥：127.0.0.1:6767
采样率：20 Hz（采样只读；寄存器/面板可写）
写入面板：http://127.0.0.1:6768/
MotorScope：http://127.0.0.1:8899 已接入源 ch906a（型号 CH906A）
按 Ctrl-C 停止。
```

MotorScope 页面会出现 `CH906A` 输入源（卡片类型应为 **attach**），默认带电压、电流、
VSET、ISET、输出状态、功率；其余寄存器可在信号/寄存器表里添加。

如果手动建源：类型选 **附加 TCL**，host `127.0.0.1`、port `6767`、型号 `CH906A`。
建好后刷新页面；信号单位应为 V/A，而不是 duty/counts。

### 3.3 端口说明（为什么会变）

- **MotorScope HTTP 端口**：由启动参数决定。`start_scope.bat` 默认 **8765**；
  如果手动用 `--port 8899` 启动，就是 8899。它不是固定值。
- **TCL 桥端口**：`--tcl-port`，默认 **6767**；MotorScope 的 attach 源必须连这个端口。
- **写入面板端口**：`--web-port`，默认 **6768**；集成到 MotorScope 页面后仍使用它。
- `--motorscope auto` 只自动探测 **8765/8899**；如果 MotorScope 用了别的端口，
  用 `--motorscope http://127.0.0.1:<端口>` 指定，或设环境变量 `MOTORSCOPE_URL`。

### 3.4 结束

先 Ctrl-C 停止桥，再关输出：

```bat
python -m ch906a --port COM21 output off
```

---

## 4. 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--rate HZ` | 20 | 桥轮询 CH906A `DATA?` 的频率；受串口往返和重试限制 |
| `--tcl-port PORT` | 6767 | TCL 桥监听端口；`0` 表示自动分配 |
| `--tcl-host HOST` | 127.0.0.1 | 监听地址；默认只允许本机 |
| `--motorscope URL\|auto` | 空 | MotorScope API 地址；`auto` 尝试 8765/8899；留空只开桥 |
| `--label NAME` | CH906A | MotorScope 中显示的源名称 |
| `--web-port PORT` | 6768 | 写入面板端口；`0` 自动分配 |
| `--web-host HOST` | 127.0.0.1 | 面板监听地址（默认只允许本机） |
| `--no-web` | 关 | 不启动写入面板，只保留 TCL 桥 |

串口波特率、超时、重试仍用全局参数（`--baud` / `--timeout` / `--retries`）。

---

## 5. 网页面板：双输入 + 允许开关

`scope` 同时启动 <http://127.0.0.1:6768/>；MotorScope 页面右下角也会出现
**「CH906A 写入」** 按钮，点开就是同一个面板（内嵌 modal，不再需要单独切标签页）：

![写入面板](write-panel.png)

> 内嵌面板地址默认 `http://127.0.0.1:6768/`；如果改了 `--web-port`，在
> MotorScope 页面里设置 `window.CH906A_PANEL_URL = 'http://127.0.0.1:新端口/'` 再刷新，
> 或者直接用“单独打开”链接。

规则（服务端强制）：

1. 电压输入 A、B 分别提交（`POST /api/voltage/a`、`/api/voltage/b`）；
2. 两路必须都在 0~20 V 且一致（≤1 µV）；
3. 再翻转“允许写入”开关（`POST /api/arm`，15 秒有效）；
4. 才能 `POST /api/commit` 写 `VSET` 并回读；
5. 写入后开关自动复位；改动任一输入会自动撤销允许。

示例：

```bash
BASE=http://127.0.0.1:6768
curl -s -X POST $BASE/api/voltage/a -H 'Content-Type: application/json' -d '{"voltage":5.0}'
curl -s -X POST $BASE/api/voltage/b -H 'Content-Type: application/json' -d '{"voltage":5.0}'
curl -s -X POST $BASE/api/arm
curl -s -X POST $BASE/api/commit
# {"ok":true,"target":5.0,"voltage":5.0}
```

> 这个面板的联锁只约束**面板自身**的 VSET 写入。MotorScope 的通用写表是
> MCU 式原始寄存器写，直接写 `VSET` 时不经过这两输入互锁；需要强联锁时用面板，
> 或不要给写表添加 `CH906A.vset`。

---

## 6. 在 MotorScope 里读写（类 MCU）

### 6.1 读

- 信号表/波形里添加 `CH906A.voltage` 等，按 `scale/unit` 显示物理量；
- 寄存器表里可直接看 `VMEAS`/`STATUS`/`ID` 等原始值；
- 例：`VMEAS=3701200` × 1e-6 = 3.7012 V。

### 6.2 写

1. 在 MotorScope 里把目标信号加入“写”卡片（写表有自己的“允许写入”解锁）；
2. 输入**原始整数**：
   - `CH906A.vset`：3700 = 3.700 V，5000 = 5.000 V；
   - `CH906A.iset`：10 = 0.010 A，100 = 0.100 A；
   - `CH906A.resistance`：80 = 0.080 Ω；
   - `CH906A.output`（位域）：1=开输出，0=关输出；
   - `CH906A.range`（位域）：0=低，1=高，2=自动；
3. 写入后 MotorScope 会回读；`verified=false` 表示桥没接受该值（越界、只读或 SENSE 位）。

REST 示例：

```bash
# 读 ID
curl -s -X POST http://127.0.0.1:8899/api/read \
  -H 'Content-Type: application/json' \
  -d '{"source":"ch906a","addr":1073741860,"size":4}'

# 写 VSET = 5000 mV
curl -s -X POST http://127.0.0.1:8899/api/write \
  -H 'Content-Type: application/json' \
  -d '{"source":"ch906a","addr":1073741832,"size":4,"value":5000}'
# {"ok":true,"readback":5000,"verified":true}

# 位域开输出（只改 bit0，保留量程位）
curl -s -X POST http://127.0.0.1:8899/api/write \
  -H 'Content-Type: application/json' \
  -d '{"source":"ch906a","addr":1073741840,"size":4,"value":1,"bit":[0,1]}'
```

### 6.3 桥端安全

- `VSET`：0~20 V；`ISET`：0~10 A；`RES`：0~1 Ω；越界会被客户端拒绝，回读不一致；
- 开输出走 `ON 1`，会先确认并强制关闭 `SENSE`；
- `CTRL.SENSE` 写 1 会被拒绝，`SENSE` 保持 0，回读为 0（`verified=false` 是预期的）；
- `STATUS`/`ID`/`SAMPLE`/`POWER`/`VMEAS`/`IMEAS` 只读，写入不会生效；
- 开输出有约 1.2 s 软启动，桥端写操作会等待完成后再回读。

---

## 7. 手动配置（不用自动配置时）

```bash
# 新建 attach 源，直接绑定 CH906A 型号
curl -s -X POST http://127.0.0.1:8899/api/sources \
  -H 'Content-Type: application/json' -d '{
    "label": "CH906A",
    "kind": "attach",
    "rate": 20,
    "profile": "CH906A",
    "connection": {"host": "127.0.0.1", "port": 6767}
  }'

# 连接
curl -s -X POST http://127.0.0.1:8899/api/sources/ch906a/connect \
  -H 'Content-Type: application/json' \
  -d '{"mode":"attach","host":"127.0.0.1","port":6767}'
```

旧的自定义信号方式仍可用（不依赖型号）：

```json
"signals": [
  {"id":"voltage","name":"CH906A 电压","addr":536870912,"size":4,"signed":true,"scale":1e-6,"unit":"V"},
  {"id":"current","name":"CH906A 电流","addr":536870916,"size":4,"signed":true,"scale":1e-6,"unit":"A"}
]
```

删除源：

```bash
curl -s -X DELETE http://127.0.0.1:8899/api/sources/ch906a
```

---

## 8. 安全与限制

- `SENSE` 仍锁定为关；不要通过其它工具绕过；
- 桥只允许 RAM/外设寄存器范围内的地址；MotorScope 写 API 自身也限制 `0x2000_0000` / `0x4000_0000` 区；
- TCL 写寄存器会直接影响 CH906A 输出，操作前确认负载安全；
- 写入面板默认只监听 `127.0.0.1`，没有鉴权，不要用 `--web-host 0.0.0.0` 暴露到不可信网络；
- 桥运行期间独占串口，普通 `ch906a status` 等命令会提示端口被占用；
- 采样是 20 Hz 轮询，适合趋势/设定值，不适合高频纹波；
- `--rate` 受串口往返和重试限制，建议 10~30 Hz。

---

## 9. 故障排查

| 现象 | 处理 |
|---|---|
| 型号列表没有 CH906A | 确认 `profiles/CH906A` 和 `index.json`；刷新页面/重启 MotorScope |
| CH906A 卡片显示 `openocd` 而不是 `attach` | 建源时选错了类型；运行 `scope --motorscope auto` 自动转换，或删除后按“附加 TCL”重建 |
| 有源、有波形列，但数值是 0 / 不动 | 6767 上没桥；先运行 `scope`，看卡片 `connected` 和错误信息 |
| 电压显示成几百万、单位是 duty | 信号用了前端默认 scale/unit；刷新页面，或重新跑 `scope --motorscope auto` 修正配置 |
| 源建了但没有信号 | 确认 `profile=CH906A` 且 `signals.json` 可读；或手动添加 `CH906A.*` |
| 读到的设定值是 0 | 桥启动时 `sync()` 失败；看桥日志，`status` 确认设备通信 |
| 写 VSET 回读 0 / verified=false | 地址或原始单位错；VSET 是 `0x40000008`，单位 mV |
| 写输出后立即读电压为 0 | 输出软启动约 1.2 s；等 1.5 s 再读 |
| 写 SENSE 位 verified=false | 预期行为：安全策略拒绝打开 SENSE |
| MotorScope 连不上 6767 | 端口被占用/桥未启动；`netstat` 检查，换 `--tcl-port` |
| 写入面板 6768 打不开 | 端口被占用；`--web-port 6769`，或 `--no-web` |
| MotorScope 右下角没有「CH906A 写入」按钮 | 页面缓存了旧 app.js；Ctrl-F5 强制刷新 |
| MotorScope 端口不是 8765/8899 | 用 `--motorscope http://127.0.0.1:<端口>`，或设 `MOTORSCOPE_URL` |
| 写入面板改了 A/B 但按钮不可用 | 两路必须一致；翻“允许写入”开关；15 秒内提交 |
| 停止桥后源报错 | 正常；重新启动桥或删除源 |
| 读数突然冻结、一直是旧值 | 桥日志出现 `PermissionError 13`（串口句柄失效/USB 重枚举）。新版本会每 2 秒自动重连；若 COM 号变了，用新的 `--port` 重启 |
| 电流/功率与设备面板不一致 | 先确认 `STATUS.VALID` 位为 1；冻结时它是 0。设备面板显示 3.6 W 时，正确原始值约为 `V=11.696V / I=0.3119A / P=3.648W` |

---

## 10. 实现位置

- TCL 桥 / 采样 / SFR 映射 / 寄存器写：`ch906a/motorscope.py`
- 网页面板与双输入联锁：`ch906a/webpanel.py`
- CLI：`ch906a scope`（`ch906a/cli.py`）
- MotorScope 型号与寄存器表：
  - `D:\Code\motor-scope\profiles\CH906A\profile.json`
  - `D:\Code\motor-scope\profiles\CH906A\signals.json`
  - `D:\Code\motor-scope\profiles\index.json`
- 测试：`tests/test_motorscope.py`、`tests/test_webpanel.py`（共 78 项）

真机实测（COM21，固件 V2.22.0517，MotorScope 8899）：

```text
读 ID      36970 (0x906A)
读 VSET    3700  → 3.700 V
读 ISET    10    → 0.010 A
读 CTRL    4     → range=auto, output=off
写 VSET    5000  → readback 5000, verified
开输出      CTRL bit0=1 → STATUS=5, VMEAS≈5.0012 V
写 SENSE    bit3=1 → verified=false，CTRL 仍为 5，SENSE 保持 0
恢复        3.7 V / 0.01 A / 0.08 Ω / auto / 输出关
```

网页面板联锁实测：A=B=5.0 → arm → commit 回读 5.0；重复 commit 400；
A=5.1/B=5.0 时 arm 400；测试后已恢复 3.7 V。
