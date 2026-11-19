# CH906A 完整联调测试（真实硬件）

> 日期：2026-11-19
> 设备：CH906A；BEICH；B0-28-11107；固件 **V2.22.0517**，COM21
> 前提：**输出已断开**，允许自由调整开关与设定值
> 链路：Windows Python 3.13 → `custom/ch906a-tool`（TCL 6767 + 面板 6768）
> → MotorScope（`--pipeline-log --pipeline-store`）

![真实 CH906A 接入](ui-ch906a-real.png)

## 1. 串口 / 协议

| 项 | 结果 |
|---|---|
| `idn` | `CH906A;BEICH…;V2.22.0517` ✅ |
| `status` | 输出关、11.8 V / 10.5 A、0.08 Ω、low/auto、SENSE 关 ✅ |
| 端口释放 | 停桥后 COM21 可再次打开 ✅ |

## 2. TCL / MotorScope 接入

- 新增 `ch906a-real`（kind=`attach`, profile=`CH906A`, 127.0.0.1:6767）
- 连接成功，6 路默认信号，实际 **19.7 Hz**（目标 20 Hz）
- 直接读寄存器与工具 `status` 对齐：

| 地址 | 值 | 含义 |
|---|---|---|
| `0x40000000` | 11,796,000 | 11.796 V（工具 11.795 V）✅ |
| `0x40000008` | 11,800 | VSET 11.8 V ✅ |
| `0x4000000C` | 10,500 | ISET 10.5 A ✅ |
| `0x40000024` | 36,970 (0x906A) | 设备 ID ✅ |

## 3. 写入 / 控制

| 操作 | 结果 |
|---|---|
| VSET → 5000 mV | `verified=true`, 回读 5000 ✅ |
| ISET → 500 mA | `verified=true`, 回读 500 ✅ |
| 开输出（CTRL bit0） | `verified=true`，STATUS=5，VMEAS=5,001,400 µV ✅ |
| 量程 high → auto | 回读 1 → 2 ✅ |
| 写 SENSE=1 | `verified=false`，CTRL 保持，SENSE 仍 0 ✅（安全策略） |
| 关输出 | STATUS=4，VMEAS=0 ✅ |

## 4. 采样 / 历史 / 关闭源

- 20 Hz 采样，历史行值与寄存器一致：`[voltage, current, vset, iset, output, power]`
- 关闭源：1 秒内历史条数 **delta=0**，旧历史仍在；重新启用后继续增长 ✅
- Pipeline 设备 `enabled=false`，readers 不再包含该设备 ✅

## 5. Pipeline / 录制

| 项 | 结果 |
|---|---|
| `/api/pipeline` | mode=log，seq=77，4 设备，valid ✅ |
| `append`（signal.rate 20→25） | seq=78，readers 拆成 20/25 Hz ✅ |
| `undo` | seq=79，rate 回 20，readers 合并回 1 个 ✅ |
| `recordings/start·stop` | `rec_20261119_110751`，**62 blocks / 61 pumps / 0 overrun** ✅ |
| 每设备 JSONL | 首块 `values=[[3002000],[0],[3000],[500],[1],[0]]` ✅ |
| `/api/samples/blocks` | 返回 6 列原始块 ✅ |

## 6. UI

- 机型卡片：CH906A 卡片显示 `源 · CH906A-REAL 已连接`，写入按钮在卡内 ✅
- 顶栏：`200 Hz · 284 点` 小模块 ✅
- 波形：CH906A-REAL 六路真实值（voltage/current/vset/iset/output/power）✅
- **重置当前显示波形**：时间轴收窄到 1.4 s，历史隐藏 ✅
- **恢复历史波形**：恢复 26 s 窗口，toast「已恢复历史波形」✅
- CH906A 面板 `http://127.0.0.1:6768/` HTTP 200，标题「CH906A 电压写入」✅

## 7. 本次发现并修复的问题

1. **局部 `/api/config` 清空其它源**：旧 localStorage / 另一个标签页只带
   N32G003 行时，会把 CH906A-REAL 的 6 路信号清空（重启后“信号丢光”）。
   已改为只更新 payload 中实际出现的源，采样集取并集。
2. **Pipeline 不反映源关闭**：`adapter.from_manager` 现在映射 `enabled`；
   `compile` 把关闭设备的信号排除出 readers。
3. 移除重复的 `ch906a` 仿真源（同 profile 两张卡只能显示第一个源）。

## 8. 测试结果

- MotorScope：**350 tests OK**
- CH906A 工具：**78 tests OK**
- 结束状态：输出**关**，VSET **5.000 V**，ISET **0.500 A**，auto 量程，SENSE 关
- 测试用服务与桥均已停止，COM21 已释放

## 9. 已知限制

- 一个机型绑定多个源时，机型卡只显示第一个源（本次已删除重复源规避）；
  后续可在卡内加源切换。
- 点机型卡切机型会把 **primary 源**切到该 profile；多源场景下如果 primary
  不是目标源，会看到它的信号被换掉（本次切回 N32G003 已恢复）。
