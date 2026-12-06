# 审查后修复设计：子代理用量并入父会话等六项

日期：2026-12-06

## 背景

第 1、2 批（token 去重、对话降噪与站内提示）实现并审查后留有六项未修，用户要求全部修掉。
第一项是功能补全，这里记下做法；其余五项是小修，只记决定。

## 1. 把独立子代理转录的用量并入父会话

### 问题

当前版本的 CLI 把子代理对话存成独立文件
`projects/<proj>/<parent>/subagents/agent-*.jsonl`（本机 111 个父会话、2344 份、4.67 GB），
主转录里没有内联 sidechain 行，所以按内联行统计的 `subagent_tokens` 恒为 0。
父转录里 Agent 工具的回传结果只有个别带 `totalTokens` / `usage`，不能当数据源。

### 目标

- 父会话的 `subagent_tokens` = 内联 sidechain 行 + 该父会话全部子代理转录的用量。
- 与主会话同样按 `message.id` 去重；重启、截断、并发追加下不多算不少算。
- 不把子代理转录当会话扫描（不建会话状态、不进会话列表），落盘体积小、轮询开销小。

### 方案取舍

- **采用**：每份子代理转录是一个"只读 usage 的来源"，挂在父会话的扫描上增量解析；
  首次遇到的文件交给已有的后台线程一次性读完。
- 不采用"打开详情时现算"：首次要同步读完几百 MB，列表页的"输出 X tok"也拿不到。
- 不采用"开启 `--scan-subagents` 再把子代理会话的 tokens 相加"：每个子代理都要建完整
  会话状态并落盘，缓存体积翻倍以上。

### 状态：`Session.agent_usage`

`dict[文件名, usage.AgentUsage]`，每份转录一个对象：

| 字段 | 含义 | 是否落盘 |
|---|---|---|
| `tokens` | 已"封口"消息的四通道合计 | 是 |
| `offset` | 最后读到、尚未封口的那条消息第一行的文件位置 | 是 |
| `open_id` / `open` | 这条未封口消息的 id 与各通道最大值 | 否 |
| `pos` | 已解析到的文件位置 | 否 |

对外数值 `total() = tokens + open`。

`AgentUsage.feed(行起点, 行终点, message_id, 四通道)` 的规则：同一 id 的后续行取最大；
出现不同 id 时上一条封口进 `tokens`，`offset` 移到新消息第一行的起点；没有可用 id 的行
自成一条消息、立即封口，`offset` 越过这一行。

**为什么不用保存 message.id**：`offset` 永远停在一条消息的起点，而这条消息的用量不在
`tokens` 里。重启后从 `offset` 重读，它被原样读回未封口状态，不多算不少算；被落盘位置
劈开的只可能是这一条消息。所以每份转录只落盘 6 个数（约 80 字节），2344 份不到 200 KB。

### 读取：`usage.scan_usage_lines`

读 `[start, limit)`，把可计的 assistant 行逐行交给回调
`feed(行起点, 行终点, message_id, 四通道)`。区域末尾的半行不交，返回它的起点作为下次的
`start`。分块读（`USAGE_RECOUNT_CHUNK_BYTES`），每块后 `pause(0.01)`；`should_stop()` 为真
返回 `RECOUNT_ABORTED`；文件打不开返回 `None`。后台首读与轮询增量共用这一个函数。

### 何时看子代理目录（`Monitor._scan_agent_usage`）

挂在父会话的 `_scan_path_locked` 上，只对主会话做：

- 父转录本轮有新增：处理完后看一次。
- 否则：父会话 `working` 时每轮看一次；其余每 `AGENT_USAGE_SCAN_SECONDS`（30 秒）看一次。

看一次就是列一次目录（Windows 上 `os.scandir` 自带文件大小，不必逐个 stat）：

- 目录里新出现的文件：登记后台任务，从头读一遍（已登记的不重复）。
- 已有状态且文件比 `pos` 长：从 `pos` 增量读到 `min(大小, pos + AGENT_USAGE_CHUNK_BYTES)`。
  窗口里没有完整行（单行比窗口还长）时把窗口放大 8 倍重读，直到有进展或读到末尾；每个父会话
  每轮的增量读取合计不超过 `AGENT_USAGE_TICK_BYTES`（4 MiB），读满即止、下一轮接着读——增量解析
  持着会话锁，不能一轮读太久。
- 文件比 `offset` 短（被截断）：丢掉状态，重新从头读。
- 目录里没了的文件：丢掉状态。

后台任务与旧缓存重算共用一条线程和队列，任务带 `"agent"` 标签。应用结果时确认会话对象
没被换掉（截断重置会换对象），在 `sess.usage_lock` 内写入。读失败的任务保持"已登记"、
不再重试，只记一行日志——持续报错的文件不该每轮刷屏，重启后会重来。

### 对外口径

`summary()` / `detail()` 的 `subagent_tokens` = `sess.subagent_tokens`（内联行）+ 全部
`AgentUsage.total()`。旧缓存重算的公式只碰内联行那个字典，不受影响。

### 首次启动

升级后第一次启动，273 个旧条目的用量重算（3.67 GB）与 2344 份子代理转录的首读（4.67 GB）
在后台顺序进行，期间子代理用量逐份补齐。线程空闲退出时另打印一行
`[usage] 已统计 N 份子代理转录的用量`。

### 不做

- 不统计子代理的消息数，不建子代理会话状态。
- 不校验子代理文件是否被原地改写（转录只追加；变短按截断处理）。
- 不按子代理个体拆分展示（第 3 批用量面板的范围）。

## 2. 其余五项（都是主控的决定）

- **重算读失败**：文件还在就重试（`USAGE_RECOUNT_ATTEMPTS = 3` 次，间隔
  `USAGE_RECOUNT_RETRY_SECONDS = 1` 秒）；文件已不存在或重试耗尽才放弃校正并推进版本。
- **跨边界消息被挤出记忆**：登记重算后到应用之前，`UsageSeen.hold` 为真、不淘汰；
  应用或放弃后恢复并裁剪到上限。
- **提示条位置**：显示期间用 `ResizeObserver` 盯着发送区与状态胶囊，尺寸一变就重算。
- **读屏重复播报**：容器保留 `aria-live="polite"`，只有新入场的提示条带 `role="status"`，
  重写回来的旧条带 `aria-hidden="true"`。
- **`fmtTok`**：≥ 1e9 用 B（两位小数）。
- 附带：重算线程的空闲时间做成常量 `USAGE_RECOUNT_IDLE_SECONDS = 10`，才能有自动化测试。

## 测试

- `tests/test_usage.py`：`AgentUsage` 的封口/重启/无 id 行/落盘回读；`scan_usage_lines` 的
  半行留置、缺文件、中止。
- `tests/test_session_state.py`：`summary()` 把子代理转录加进 `subagent_tokens`。
- `tests/test_scan_cache.py`：首读与增量跟读、重启不多算、后台线程、截断与删除、看目录的
  节奏、读失败重试、`hold`、线程空闲退出与重启。
- `tests/test_frontend_controls.js`：`ResizeObserver` 跟随、只有新入场的提示条可播报、B 单位。
- 集中测试：用独立实现对真实的 2344 份子代理转录逐份核对；隔离实例演练首读耗时与重启；
  真实浏览器核对提示条跟随与页面隐藏时的浏览器通知。
