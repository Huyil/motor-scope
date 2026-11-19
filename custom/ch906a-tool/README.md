# CH906A 电池模拟器串口工具

通过 USB 串口控制 CH906A 电池模拟器（BEICH，实测固件 **V2.22.0517**），
附带一份按真机行为修正过的协议解析。

- 协议：SCPI 风格 ASCII，115200 8N1，命令以 `\n` 结束，响应以 `\r\n` 结束
- 工具：`ch906a`，支持单条命令、交互模式、周期监测、JSON 输出、无硬件模拟器
- 集成：`ch906a scope` 把电压/电流经 **TCL attach 源** 接入 MotorScope
- 型号：MotorScope 新增 `CH906A` 型号 + `0x4000_0000` 寄存器表，可像 MCU 一样读写
- 写入：同进程自带网页面板，两个电压输入一致 + 允许写入开关才放行
- 安全：默认锁定远端测量（`SENSE` 只能为关），避免未接 Sense 线时输出瞬间升到 21V
- 实测：已在 COM21 上完成设定、回读、开输出、测量、关输出全流程验证

> 只做了查询和 5 V / 0.5 A 空载上电测试；**上电前请确认负载与量程**。
> 详细协议分析见 [docs/protocol.md](docs/protocol.md)。

---

## 1. 快速开始

### 1.1 接线与准备

1. 设备断电，接好输出线；需要四线补偿时接好 Sense 线。
2. 用 USB 线连接电脑，设备管理器里确认串口号（例如 `COM21`）。
3. **关闭 CH906 上位机、串口助手等占用该 COM 口的软件**。
4. 安装依赖：

```bat
python -m pip install pyserial
```

或安装本工具（会注册 `ch906a` 命令）：

```bat
python -m pip install -e .
```

### 1.2 找到设备

```bat
python -m ch906a ports
python -m ch906a --port COM21 probe
python -m ch906a --port COM21 idn
```

正常输出：

```text
COM21	115200	CH906A;BEICH Electronic Technology Co.,Ltd;B0-28-11107;V2.22.0517
```

`probe` 会依次尝试 115200/9600/57600/38400/19200/4800；不带 `--port` 时只列串口，
加 `--all` 才会扫描全部串口（会向各串口发送 `*IDN?`，注意别扫到调试器所在的串口）。

### 1.3 看当前状态

```bat
python -m ch906a --port COM21 status
```

```text
设备      : CH906A;BEICH Electronic Technology Co.,Ltd;B0-28-11107;V2.22.0517
输出      : 关
设定电压  : 3.7000 V
设定电流  : 0.0100 A
设定内阻  : 0.0800 Ω
电流量程  : 自动量程（auto）
远端测量  : 关（安全锁定，仅允许关）
实测      : 0.0000V, +0.0000A
```

也可以把端口放进环境变量，后续省略 `--port`：

```bat
set CH906_PORT=COM21
```

---

## 2. 常用命令

| 命令 | 作用 | 示例 |
|---|---|---|
| `ports` | 列出串口 | `python -m ch906a ports` |
| `probe` | 探测端口/波特率 | `python -m ch906a --port COM21 probe` |
| `idn` | 读型号与固件版本 | `python -m ch906a --port COM21 idn` |
| `status` | 一次读全部状态 | `python -m ch906a --port COM21 status` |
| `output on/off/toggle/?` | 输出开关/翻转/查询 | `python -m ch906a --port COM21 output on` |
| `measure`（别名 `data`） | 读电压+电流 | `python -m ch906a --port COM21 measure` |
| `volt` / `curr` | 单独读电压 / 电流 | `python -m ch906a --port COM21 curr` |
| `vset [V]` | 设电压 / 查询（0~20 V） | `python -m ch906a --port COM21 vset 5` |
| `iset [A]` | 设电流 / 查询（0~10 A） | `python -m ch906a --port COM21 iset 0.5` |
| `res [Ω]` | 设内阻 / 查询（0~1 Ω） | `python -m ch906a --port COM21 res 0.08` |
| `rang low/high/auto` | 设电流量程 / 查询 | `python -m ch906a --port COM21 rang auto` |
| `sense off` / `sense` | 关闭/查询远端测量（默认锁定，`on` 会被拒绝） | `python -m ch906a --port COM21 sense off` |
| `rmtc` | 执行一次远端补偿 | `python -m ch906a --port COM21 rmtc` |
| `monitor` | 周期采样 | `python -m ch906a --port COM21 monitor --interval 1` |
| `shell` | 交互模式 | `python -m ch906a --port COM21 shell` |
| `scope` | 把电压/电流接入 MotorScope（TCL） | `python -m ch906a --port COM21 scope --motorscope auto` |
| `raw <命令>` | 发原始命令 | `python -m ch906a --port COM21 raw VSET?` |

全局选项（可写在命令前或命令后）：

- `--port PORT` / `--baud N` / `--timeout SEC`
- `--config PATH`：安全策略配置文件（默认查找 `ch906a.conf`）
- `--output-settle SEC`：开输出后等待软启动，默认 1.5 秒
- `--json`：机器可读输出
- `--no-check`：跳过手册范围校验（例如设 20.5 V）
- `--no-verify`：写入后不回读（更快，但发现不了被设备钳位）
- `--demo` / `--demo-load OHM`：内置模拟器

### 交互模式

```text
CH906A> vset 5
电压已设为 5.0000
CH906A> iset 0.5
电流已设为 0.5000
CH906A> on
输出已打开
CH906A> measure
电压：5.0011 V    电流：0.000088 A
CH906A> off
输出已关闭
CH906A> quit
```

### 周期监测 / 录 CSV

```bat
python -m ch906a --port COM21 monitor --interval 0.5 --count 20 --csv log.csv
```

输出为 `时间 电压 电流` 三列，`--count` 省略则一直采到 Ctrl-C。

---

## 3. 典型操作流程

以下顺序适合给电池/板卡供电前检查：

```bat
python -m ch906a --port COM21 status

python -m ch906a --port COM21 vset 5.0
python -m ch906a --port COM21 iset 0.5
python -m ch906a --port COM21 res 0.08
python -m ch906a --port COM21 rang auto
python -m ch906a --port COM21 sense off

python -m ch906a --port COM21 output on
python -m ch906a --port COM21 measure
python -m ch906a --port COM21 monitor --interval 1
```

结束时先关输出，再拆线：

```bat
python -m ch906a --port COM21 output off
```

注意：

- 开输出前先确认 `ISET`；本机测试时它原为 `0.01 A`（10 mA），负载需要更大电流请先 `iset`。
- 工具的设定命令会**回读校验**；若显示“设备未生效/被钳位”，先查设定范围。
- 手册范围是 20 V / 10 A / 1 Ω；实测该固件会把超范围值钳位到
  21 V / 10.5 A / 1 Ω，但**不要依赖钳位**，按被测件要求设置。
- 远端测量可消除输出线压降，但**默认被安全锁禁止**；确认接好四线并解锁后，
  再用 `sense on` + `rmtc`（需硬件 V2.0+，建议在输出关闭时做）。
- 上电/断电时避免热插拔输出线。

### 3.1 远端测量安全锁（默认开启）

没有接 Sense 四线时打开远端测量，输出瞬间可能升到 21V。为此工具默认把
`SENSE` 锁死为关：

- `sense on` 会被**直接拒绝**，不会向设备发送 `SENSE 1`；
- `output on` / `output toggle` 在开输出前先读 `SENSE?`；如果为开，先发送
  `SENSE 0` 并回读确认，确认不了就拒绝开输出；
- `raw SENSE 1`、`raw ON 1` 也会被拦截，避免绕过安全路径；
- `status` 显示“安全锁定，仅允许关”；若设备已被其他程序置为开，会给出警告。

解锁方法（**确认已接好 Sense 四线、了解 21V 风险**）：

```bat
notepad ch906a.conf
```

把 `[safety]` 下的 `allow_remote_sense = false` 改成 `true`。配置文件查找顺序：

1. `--config PATH`
2. 环境变量 `CH906A_CONFIG`
3. 当前目录 `ch906a.conf`
4. 源码目录 `ch906a.conf`
5. 用户目录 `~/.ch906a.conf`

都没有时使用内置默认值（锁定）。改完后可用 `sense on` 验证；`status` 不再显示“安全锁定”。

---

## 4. 没有硬件时试用

内置模拟器按真机格式应答，可用来熟悉命令：

```bat
python -m ch906a --demo status
python -m ch906a --demo --demo-load 10 shell
```

模拟器里设备初始为 3.7 V / 0.01 A / 0.08 Ω、输出关闭；加 `--demo-load 10`
表示接 10 Ω 负载，开输出后能看到电流和压降。注意每次命令都是**独立的模拟器实例**，
设定不会跨命令保留；要在一次运行里连续操作请用 `shell`。

---

## MotorScope 集成（TCL 伪 MCU）

MotorScope 的“附加 TCL”源就是一个 OpenOCD Tcl-RPC 端点；本工具启动一个
“假 OpenOCD”，把 CH906A 映射成 SFR 寄存器，并在 MotorScope 里注册
**CH906A 型号 + 寄存器表**（`D:\Code\motor-scope\profiles\CH906A`）：

> **源类型必须选“附加 TCL”，不要选 OpenOCD**；CH906A 是伪 MCU，不接真实 SWD。
> 误建成 OpenOCD 时，`scope --motorscope auto` 会把同名源自动改成 attach。

| 寄存器 | 地址 | 读写 | 原始单位 |
|---|---|---|---|
| `VMEAS` | `0x40000000` | R | µV |
| `IMEAS` | `0x40000004` | R | µA |
| `VSET` | `0x40000008` | R/W | **mV** |
| `ISET` | `0x4000000C` | R/W | **mA** |
| `CTRL` | `0x40000010` | R/W | 位域：输出/量程/SENSE |
| `RES` | `0x40000014` | R/W | **mΩ** |
| `STATUS` | `0x40000018` | R | 输出/远端/有效位 |
| `POWER` | `0x40000020` | R | µW |

MotorScope 写表输入的是**原始整数**：`VSET=3700` = 3.7 V，`ISET=10` = 0.01 A，
`RES=80` = 0.08 Ω。`SENSE` 写 1 会被拒绝；开输出会先强制关闭 SENSE。

快速开始：

```bat
:: 1）先设置并打开输出（桥运行后会独占串口）
python -m ch906a --port COM21 vset 3.7
python -m ch906a --port COM21 iset 0.01
python -m ch906a --port COM21 output on

:: 2）启动桥并自动接入 MotorScope（auto 会试 8765/8899）
python -m ch906a --port COM21 scope --motorscope auto
```

MotorScope 页面会出现 `CH906A` 源，默认带电压、电流、VSET、ISET、输出状态、功率；
寄存器表里还有 14 个变量 / 10 个寄存器，可直接像 MCU 一样读写。

同一个命令还会启动本地写入面板 <http://127.0.0.1:6768/>；MotorScope 页面右下角会多出
**「CH906A 写入」** 按钮，点开直接内嵌该面板（不用再单独开 6768 标签页）：

![写入面板](docs/write-panel.png)

1. “电压输入 A / B”分别提交，两路必须都在 0~20 V 且数值一致；
2. 再翻转“允许写入”开关（15 秒有效）；
3. 才能点“写入电压”；写入后开关自动复位，改输入也会撤销允许。

联锁由服务端强制，直接调 API 也无法绕过；面板只改 `VSET`，不动输出/量程/远端测量。
MotorScope 的通用写表是 MCU 式原始寄存器写，不经过这个双输入互锁；要强联锁请用面板。
不需要面板可加 `--no-web`；换端口用 `--web-port 6769`。

也可直接双击/运行 [start_ch906a_scope.cmd](start_ch906a_scope.cmd)（默认 COM21，
可用 `CH906_PORT` 覆盖）；脚本会要求输入 **YES** 才启动，防止误触。
桥运行期间串口被独占，普通 CLI 命令会提示端口被占用；Ctrl-C 停止桥后即可恢复。
详细参数、手动 API 配置和故障排查见 [docs/motorscope.md](docs/motorscope.md)。

---

## 5. 实测到的线路特性（重要）

这台设备 + USB 串口适配器在实际测试中表现出以下特点，工具已处理：

| 现象 | 说明 | 工具对策 |
|---|---|---|
| 空闲时约 90 Hz 的 `0x00` 字节流 | 总线空闲/适配器方向切换产生 | 读取时丢弃 NUL 等非打印字节 |
| 偶发响应首字节丢失或位翻转 | 出现 `1.000` 代替 `21.000`、`B` 代替 `0` | 格式严格校验 + 自动重试 + 回读 |
| 数值响应固定 6 字符 | 如 `3.7000`、`21.000` | 按 6 字符定宽校验，截断即重试 |
| 设置命令无任何应答 | `VSET 5` 发完即结束 | 不等待应答，随后回读设定值 |
| 没有错误码/错误队列 | 非法命令可能被静默忽略，查询可能返回 `0` | 工具先校验范围，再回读确认 |
| `DATA?` 带单位且自适应 | `data 3.7010V,+0.0102mA` | 解析 V/mV、A/mA/uA 并统一成 V/A |
| `ON 1` 后约 1.2 s 电压才建立 | `ON?` 立即变 1，期间 `VOLT?`/`DATA?` 仍为 0 | `output on` 默认等 1.5 s 再返回 |

若仍遇到通信问题，见第 7 节。

---

## 6. 协议要点（与 PDF 的差异）

协议本体是 SCPI 风格 ASCII，详见 [docs/protocol.md](docs/protocol.md)。最关键的差异：

| 项目 | PDF V1.2 | 实测 V2.22.0517 |
|---|---|---|
| 行尾 | `<NL>` (0x0A) | 响应为 `\r\n` |
| `DATA?` | `<NR2>,<NR2>` | `data 3.7010V,+0.0102mA`（带 `data` 前缀和单位） |
| 数值回读 | `<NR2>` | 6 字符定宽，如 `3.7000` / `21.000` |
| 设置命令应答 | 未说明 | 无应答 |
| 量程命令语法 | PDF 误写成 `RES <NR1>` | 实际是 `RANG <NR1>` |
| `MIN`/`MAX` | 支持 `<Nrf+>` | 该固件不识别，静默忽略 |
| 超范围值 | 0~20 V / 0~10 A / 0~1 Ω | 不报错，实测钳位到 21 V / 10.5 A / 1 Ω |
| 错误上报 | 无 | 无（未知查询可能返回 `0`） |
| 大小写 | 未说明 | 不敏感（`vset?` 可用） |
| 多命令 | 未说明 | 支持 `;` 串联（`VSET 4;ISET 0.2`） |

---

## 7. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `打开串口失败` / `拒绝访问` | 端口被上位机/串口助手占用 | 关闭占用程序，或换 USB 口 |
| `未指定串口` | 本机有多个串口 | 加 `--port COMxx`，或设 `CH906_PORT` |
| `在 1.0s 内无响应` | 端口/波特率不对、设备未上电、线序错 | 先 `probe`，确认 115200；查 USB 线 |
| 返回乱码/`@H906A...` | 线路干扰/首字节丢失 | 工具会自动重试；持续出现请缩短 USB 线、检查接地 |
| `查询 ... 结果不一致` | 干扰较强 | 降低采样频率、换屏蔽线；必要时增大 `--retries` |
| `设备未生效/被钳位` | 超范围，或设备未接受命令 | 查 `status` 回读值；按范围重设 |
| `idn` 能通但测量为 0 | 输出未开、软启动未完成或负载没接 | `output on` 已等 1.5 s；若改过 `--output-settle`，请自行延时；查接线 |
| `sense on` 被拒绝 | 安全策略默认锁定 | 确认已接 Sense 四线后，编辑 `ch906a.conf` 的 `allow_remote_sense` |
| `output on` 提示强制关闭 SENSE | 设备原处于远端测量开 | 正常保护动作；检查接线后再决定是否解锁 |
| 中文输出乱码 | 控制台代码页不是 UTF-8 | 用 `ch906a.cmd`，或先执行 `chcp 65001` |

退出码：`0` 成功，`2` 参数/协议错误，`3` 串口通信错误，`130` 用户中断。

---

## 8. 文件结构与测试

```text
ch906a/
  protocol.py   命令构造、响应解析、范围校验
  transport.py  pyserial 传输、NUL 过滤、按行收帧、波特率探测
  client.py     查询重试、设定回读校验、status 汇总
  simulator.py  无硬件模拟器
  motorscope.py TCL 桥 + MotorScope API 客户端
  webpanel.py   双输入联锁写入面板
  netutil.py    端口占用探测（避免 Windows 双监听）
  config.py     安全策略（远端测量锁定）
  cli.py        命令行/交互模式
tests/
  test_protocol.py  协议编解码
  test_client.py    重试、回读、模拟器、CLI
  test_serial.py    pty 串口链路（Linux）
  test_safety.py    安全锁、配置加载、raw 拦截
  test_motorscope.py TCL 伪地址、桥协议、MotorScope 配置流程
  test_webpanel.py  双输入一致、arm 超时、commit 只写一次、HTTP 400
docs/protocol.md   协议解析与实测勘误
docs/motorscope.md MotorScope TCL 接入说明
ch906a.conf        安全策略配置（默认锁定远端测量）
start_ch906a_scope.cmd  一键启动 CH906A -> MotorScope 桥
```

MotorScope 侧的型号/寄存器表（本机）：`D:\Code\motor-scope\profiles\CH906A`
（`profile.json` + `signals.json`，并已加入 `profiles/index.json`）。

运行测试：

```bash
python -m unittest discover -s tests -v
```

Windows 下可双击/命令行使用 [ch906a.cmd](ch906a.cmd)，它会切到 UTF-8 并调用
`python -m ch906a`。
