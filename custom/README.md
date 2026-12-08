# custom/ —— 自定义信号源

每个子目录是一个**自定义信号源**：自带协议、驱动和（可选）网页面板，
通过 MotorScope 的 `attach` 源接入，不需要改 `scope_server.py`。

```text
custom/
  ch906a-tool/        CH906A 电池模拟器（串口 SCPI → TCL 伪 MCU）
```

## 约定

一个自定义源最少提供：

1. 一个 TCL 端点（默认 `127.0.0.1:6767`），实现 MotorScope 用到的原语：
   `read_memory <addr> <bits> <count>`、`mww/mwh/mwb <addr> <value>`；
2. 一份寄存器表 `profiles/<型号>/signals.json`（地址 → 信号名/单位/换算）；
3. 启动脚本（`.cmd` / `.sh`），负责打开串口、起 TCL 端点、可选起网页面板。

MotorScope 侧只需要：

```bash
python scope_server.py --attach 127.0.0.1:6767
# 或在页面「新增源」里选 kind=attach、host/port 指向它
```

## 现有：CH906A

```text
custom/ch906a-tool/
  ch906a/            协议、串口、TCL 桥、网页面板
  docs/              协议与 MotorScope 集成说明
  tests/             78 个单测（不需要硬件）
  start_ch906a_scope.cmd
```

启动有两种方式：

**方式一（已集成，推荐）**：`profiles/CH906A/profile.json` 里配置了 `launch`，
MotorScope 连接 CH906A 源时**自动拉起**桥进程（没人启动时），断开/退出时自动停止：

```json
"launch": {
  "cmd": ["{python}", "-m", "ch906a", "scope", "--port", "COM21",
          "--tcl-port", "{port}", "--rate", "20"],
  "cwd": "custom/ch906a-tool",
  "timeout": 20
}
```

- `{python}` = 服务端自己的 Python，`{port}` = 源连接的 TCL 端口；
- 端口已有人监听（你自己开的窗口）时**直接接入、不接管**该进程；
- **服务启动时自动拉起**（脚本没启动也没关系），`own="boot"` 级进程在断开
  采样源时**不会停**（面板继续可用），只有 MotorScope 退出才停；
- `web_port`（如 6768）= 网页面板端口：机型卡上会出现「面板」按钮，
  `status.sources[].panel_url / panel_running` 返回地址和在线状态。
- **OpenOCD 也带 TCL**：`attach` 源可以指向任意真 OpenOCD 的 `tcl_port`；
  MotorScope 自管的 openocd 源会把它的 TCL 端点显示在机型卡和
  `status.sources[].tcl`（用 `connection.tcl_port` 可固定端口，默认随机），
  你的其它工具可以连同一个 OpenOCD 实例。

**方式二（手动）**：

```bat
cd custom\ch906a-tool
start_ch906a_scope.cmd
```

它会占用 `COM21`（可用 `CH906_PORT` 覆盖），监听 TCL `6767` 与面板 `6768`。
MotorScope 里对应 `profiles/CH906A`（SFR `0x4000_0000` 起 10 个寄存器）。

> **源必须是 `attach`（TCL 桥），不能用 `openocd`。** CH906A 是串口电池模拟器，
> 只有 `read_memory`/`mww` 这条桥协议；用 openocd + DAP 探针去读 `0x4000_0000`
> 永远读不到数据（DAP 根本不连这台设备）。
> 机型 `launch` 配了 `--tcl-port {port}` 时，迁移/新建源会使用桥默认端口
> **6767**（不是 OpenOCD 的 6666）。

> 安全：默认锁定远端测量（`SENSE` 只能为关）。没有接 Sense 四线时开启远端测量，
> 输出瞬间可能升到 21V。见 `ch906a.conf`。

## 新增一个自定义源

1. 复制 `ch906a-tool` 为 `custom/<你的源>/`；
2. 改协议与寄存器映射（`motorscope.py` 里的地址常量 + `profiles/<型号>/signals.json`）；
3. 在 `profiles/` 下建对应型号（芯片名可写自定义，`arch` 用 `cw32` 即可）；
4. 页面「新增源」→ `attach` → host/port 指向你的 TCL 端点。

不需要改 MotorScope 的核心代码；`attach` 源与真实调试器走同一条采样链路。
