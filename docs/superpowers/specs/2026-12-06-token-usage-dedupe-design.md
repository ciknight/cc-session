# token 用量按消息去重设计

日期：2026-12-06

## 背景与目标

Claude Code 把同一条 assistant 消息按 content block 写成多行转录，每行都带一份相同的
`message.usage`。`Monitor.handle_line` 对每行直接累加，带来三个问题：

- **`Session.tokens` 虚高。** 本机最近 12 个转录实测：21,260 行 usage 只对应 7,201 个
  `message.id`，输入与缓存读约 3 倍、输出约 5 倍。全量 33.9 万行 usage 里，同一个 id
  重现的最大行间隔是 10，重现时的数值从不变化。
- **`Session.assistant_msgs` 同样按行计**，会话详情"消息 N/M"的 M 虚高。
- **sidechain（子代理）行的用量混进父会话的 `tokens`。**

只改累加逻辑不够：扫描缓存只解析新增字节，已缓存会话会永远停在旧值上。本机
`scan-cache.json` 现有 285 个条目全部是旧格式。

目标：

1. `tokens` 与 `assistant_msgs` 准确。
2. 子代理用量单独可见。
3. 已缓存会话的旧值一次性校正，且不作废扫描缓存。

## 方案取舍

- **采用：解析时按 `message.id` 去重，另起后台线程一次性重算旧缓存。** 现有扫描节奏、
  事件推送与列表都不受影响。
- 不采用"提升扫描缓存版本、全量重放"：每轮 4 MiB 的预算下，3.67 GB 转录要回放
  十几分钟，期间会话列表不全、状态不准，而且每个升级的人都会遇到一次。
- 不采用"把用量统计整体搬进独立的用量库，`tokens` 改成投影"：更彻底，但那是用量面板
  那一批的范围，本批不扩大。

## 后端

### 去重算术只有一个实现（新模块 `claude_sessions/usage.py`）

解析路径与重算路径共用同一组纯函数，保证两边算出来的数一致：

- `usage_record(obj)`：一条转录行若是可计的 assistant 行，返回
  `(message_id 或 None, 四通道数值, 是否 sidechain 行)`，否则返回 `None`。
  可计的条件：`type == "assistant"`、不是 `isApiErrorMessage`、`message.model` 不是
  `<synthetic…`。没有 `usage` 的 assistant 行仍然计消息数，四通道按 0。
- 累加器：保存"最近若干个 id → 各通道已计入的数值"，遇到新 id 计入一条消息，
  遇到重复 id 不计消息数，只在某通道比已记录的大时补差值。

### Session（`claude_sessions/session.py`）

新增字段：

- `subagent_tokens`：四通道字典，初值 0。sidechain 行的用量记在这里，`tokens` 只算主对话。
- `usage_seen`：有序字典，`message.id → [input, output, cache_read, cache_creation, side]`，
  只保留最近 `config.USAGE_SEEN_LIMIT`（32）个。记 side 是为了让旧缓存重算知道一条
  消息被计进了哪个字典。
- `usage_v`：用量字段的版本。新建的会话直接是 `config.USAGE_VERSION`（2）；从没有
  `usage_v` 的旧缓存恢复时为 1，表示 `tokens`/`assistant_msgs` 还是旧的虚高值。
- `usage_lock`：`threading.Lock`，不序列化。轮询线程与重算线程都会写用量字段。

为什么是 32：实测最大重现间隔是 10 行，32 有 3 倍余量。扫描缓存每 5 秒脏了就整体重写，
目前 4.6 MB；每个条目多存 32 个 id 约 2.6 KB，285 个会话合计不到 1 MB。存 256 个
会让文件翻倍，不值得。

`cache_state()` 增加 `subagent_tokens`、`usage_seen`（列表形式）与 `usage_v`；
`restore_cache()` 宽松恢复，格式不对的 `usage_seen` 条目丢弃。
`summary()` 增加 `"subagent_tokens"`，detail 与 webhook 载荷随之带上。

### 解析（`claude_sessions/core.py` 的 assistant 分支）

- 归属用 `side = sidechain and not sess.is_subagent`。子代理自身的转录每一行都是
  sidechain，它自己的详情页仍把用量记在 `tokens` 里，与现状一致。
- 第一次见到的 id（或行里没有可用的 id）：主链行 `assistant_msgs += 1`，四通道累加进
  `tokens` 或 `subagent_tokens`，id 入 `usage_seen`。
- 重复的 id：不计消息数；某通道比记录的大时只补差值并更新记录。
- 没有可用 id 的行各算一次。真实转录都有 id（全量 33.9 万行无一缺失），这样现有
  单测里不带 id 的辅助函数不必改。
- 以上读写都在 `sess.usage_lock` 内。

`context_tokens` 不动：它取最新一行，本来就不受重复影响。

### 旧缓存迁移（后台一次性重算）

- **登记**：`_restore_or_new` 恢复出的会话若 `usage_v != USAGE_VERSION`，登记一个重算
  任务：`(会话, 路径, limit = 缓存 offset, 基线快照)`。基线快照是恢复那一刻的
  `tokens`、`subagent_tokens`、`assistant_msgs`。
- **执行**：守护线程按登记顺序逐个处理，第一次登记时才启动。分块读 `[0, limit)`，
  只对含 `"usage"` 的行做 JSON 解析，用同一套算术累计，得到主链与子代理用量、消息数，
  以及区域内最后 32 个 id。每读 8 MiB 让出 10 毫秒，不长时间占住 GIL。
- **应用**：在 `mon.lock` 内确认 `self.sessions[key] is sess`（截断重置会把会话换成
  新对象，此时丢弃结果）且仍是旧版本，然后在 `sess.usage_lock` 内计算：
  - `新值 = 重算值 + (当前值 - 基线) - 跨边界消息的计入量`，消息数同理；
  - "跨边界消息"指本进程启动后新见到、且落在区域尾部 32 个 id 里的那条：它的前半部分
    在重算范围里，后半部分已被轮询线程当成新消息计入，要扣掉；
  - 把区域尾部的 id 并入 `usage_seen`，之后同一 id 的行按重复处理；
  - 置 `usage_v = USAGE_VERSION`，标记缓存待写。
- **中途退出**：重算完成前，`save_scan_cache` 对旧版本会话沿用磁盘上的旧条目（与
  "超长未完成行"的处理一致）。服务若在重算中途退出，下次启动仍从干净的旧条目重来，
  不会出现"版本已标记但数字没校正"。
- **读取失败**（文件已被删除或无权限）：放弃校正并直接标记为新版本，避免该条目
  被永久冻结。
- 全部处理完后打印一行 `[usage] 已校正 N 个旧会话的用量`。
- 测试把 `usage_recount_inline` 置真，任务在登记时同步执行，不依赖线程时序。

### 配置（`claude_sessions/config.py`）

`USAGE_VERSION = 2`、`USAGE_SEEN_LIMIT = 32`、`USAGE_RECOUNT_CHUNK_BYTES = 8 MiB`。

## 前端（`templates/index.html`）

- 会话页 `#tokchip` 的悬停提示与详情概览的 token 行：原有三组数字后追加
  "子代理 输入 X 输出 Y 缓存读 Z"，三者全为 0 时不显示。
- 会话卡、概览摘要里的「输出 X tok」与侧栏项目的输出合计，都是各会话
  `tokens.output + subagent_tokens.output`。

## 接口变化

- `GET /sessions`、`GET /sessions/<id>` 与 webhook 载荷新增 `subagent_tokens`。
- `tokens` 的含义收窄为"主对话、按消息去重后的用量"；`assistant_msgs` 改为消息数。
  两者以前的数值偏大，下游若做过比较需要重新建立基线。

## 测试

- `tests/test_session_state.py`
  - 同一 `message.id` 多行只计一次；重复行数值更大时只补差值，更小时不变。
  - `<synthetic` 模型与 `isApiErrorMessage` 不计。
  - sidechain 行进 `subagent_tokens`，`tokens` 不变；子代理会话自身的行仍进 `tokens`。
  - `assistant_msgs` 按消息计；没有 id 的行各算一次。
  - `usage_seen` 超过上限时淘汰最旧的。
- `tests/test_scan_cache.py`
  - `usage_seen` 随缓存落盘并恢复：一条消息的前一行在重启前、后一行在重启后，不重复计。
  - 旧缓存迁移：虚高的旧值被校正；缓存位置之后追加的行只计一次；被边界劈开的消息
    不重复计；重算完成前落盘仍写旧条目，完成后写新版本；重算期间文件被截断重置时
    不覆盖新会话；读取失败时标记为新版本。
- `tests/test_session_state.py`：`summary()` 与 `detail()` 带 `subagent_tokens`。
- `tests/test_usage.py`：`usage_record` 的类型容错与 id 缺失、`UsageSeen` 的去重/补差/淘汰/落盘回读、
  `merge_tail` 拆出跨边界消息、`recount` 的分块读取与末尾半行丢弃。
- `tests/test_frontend_controls.js`：概览与 `#tokchip` 在子代理用量非零时显示、为零时
  不显示；项目输出合计包含子代理。
- 用本机真实转录人工核对一次：升级后 `#tokchip` 的数字与按 `message.id` 去重的独立
  脚本结果一致，启动日志的校正数量等于旧条目数。

## 明确不做（YAGNI）

- 不做成本估算，不按天、模型、项目聚合（第 3 批"用量与缓存命中率面板"）。
- 不改 `context_tokens` 的口径。
- 不改子代理会话自身的 `user_msgs`/`assistant_msgs`（现状为 0，不在本批范围）。
- 独立的子代理转录（`<parent>/subagents/agent-*.jsonl`）的用量不在本批并入父会话。实施时核对：
  当前版本的 CLI 把子代理对话存成独立文件，本机 273 个主转录里没有内联的 sidechain 行，
  本批的 `subagent_tokens` 只统计旧格式的内联行、在这批数据上恒为 0。审查后已另行补上，
  做法见 `2026-12-06-review-fixes-design.md`。
- 不整体提升扫描缓存版本。
