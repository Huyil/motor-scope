# 顶栏 / 输入卡片 / AXF 提示（UI 重做）

> 状态：已落地（`feat/pipeline-v5`）
> 目标：顶栏只放全局动作；每个信号输入一张卡；同一信号源只允许一个输入“启动”；
> 连接前提示 AXF 是否被改过；CH906A 从浮动按钮收进自定义信号源。

![输入卡片](ui-input-cards.png)

## 1. 顶栏：只留全局动作

| 保留 | 原因 |
|---|---|
| 链路 | 打开 Pipeline 配置抽屉（全局） |
| 同步 | 从服务器拉配置/历史（全局） |
| 暂停 | 冻结显示（全局） |
| 新增源 | 新建输入源（全局） |
| 波形 / 截图 | 显示与导出（全局） |

移走：

- **连接 / 断开** → 源条上的「连接/断开」；
- **复位** → 源条上的「复位」（按源下发 `POST /api/reset {source}`）；
- **CH906A 写入** 浮动按钮 → 源条/输入卡片上的「写入」，打开同一个面板。

`connPill` 仍是全局状态；仿真/TCL 源不再显示上一次的 H7-TOOL 名称。

## 2. 源条 + 输入卡片

```text
[源条]  N32G003 openocd 待连接 | SPEED openocd 待连接 | CH906A 自定义 在线    [断开][复位][编辑][写入][×]
[卡片]  [N32G003 motor.Scfg.vol 待启动] [N32G003 over.current 待启动] ... [CH906A voltage 待切换] [CH906A current 运行中]
```

- **源条**：每个源一个 chip；右侧动作只作用于当前源。
- **输入卡片**：每个信号输入一张卡，显示源名、信号名、当前值/单位、速率、状态。
- **同源互斥**：`S.activeInput[sourceId]` 只保存一个 row id；启动另一张卡会替换，
  前一张变成「待切换」。不同源可以各自有一个启动项。
- **启动**：如果源未连接，先走连接流程（含 AXF 提示）；连接成功后聚焦该信号
  （`S.focusId`），波形高亮对应通道。采样集不变，仍可同时看多路波形。
- **停止**：清掉该源的 activeInput，卡片回到「待启动」。
- 卡片横向滚动；启动的卡片会自动 `scrollIntoView`。

## 3. CH906A：从浮动按钮到自定义源

- 删除右下角 `CH906A 写入` 浮动按钮。
- 源条把 CH906A 标成「自定义」；「写入」按钮在源条和每张 CH906A 卡片上。
- 点击「写入」打开原来的面板（iframe，6768），不再需要单独找浮动按钮。
- 面板仍是外部进程；下一步可以把 Vset/Iset/使能做成原生控件，直接走 `/api/write`。

## 4. AXF 修改提示

连接前（源条「连接」或卡片「启动」）先查 `/api/catalog/source?profile=<id>`：

- 后端比较 `signals.json.meta.axf_mtime/axf_size` 与当前 AXF 的 mtime/size；
- 变了就弹窗：文件、符号生成时间、文件修改时间；
- 三个选择：**更新符号并连接** / **忽略并连接** / **取消**；
- 更新走 `POST /api/catalog/axf {profile, axf}`，重建后 `loadCatalog` 再连接；
- 忽略则直接用旧符号连接。

![AXF 提示](ui-axf-prompt.png)

## 5. 代码位置

| 位置 | 内容 |
|---|---|
| `web/index.html` | 顶栏去掉连接/复位；`#sourceBar` + `#inputCards` |
| `web/style.css` | `.source-bar` / `.src-chip` / `.input-card` / `.axf-modal` |
| `web/app.js` | `renderSourceBar` / `renderInputCards` / `activateInput` / `startInput` / `resetOneSource` / `askAxfModified` |
| `scope_server.py` | `catalog_source_info` 增加 `modified/axf_mtime/current_mtime`；`reset_target(payload)` 支持 `source` |

## 6. 还没做

- CH906A 写入面板仍是 iframe；原生 Vset/Iset/使能控件待做。
- 输入卡片的“启动”目前是连接 + 聚焦，不改变采样集；如果希望“只采当前输入”，
  需要把 `S.signals` 收窄到每个源一个信号（会改变多波形行为，需确认）。
- 卡片拖拽排序、分组、每卡独立颜色待做。
