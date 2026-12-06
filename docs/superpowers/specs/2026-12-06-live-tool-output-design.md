# 托管会话的实时命令输出设计（第 6 批）

日期：2026-12-06

## 背景

托管会话里一条命令跑得久时，网页只能看到"执行 Bash · 已持续 N 秒"，命令打印了什么要等它结束、
转录落盘后才一次性出现。CLAUDE.md 里原先的结论是"stream-json 没有工具执行输出的增量帧"。

## 实验结论（真实命令行 2.1.336，本机）

- 命令开始执行时 stdout 发一帧 `system/task_started`：`{task_id, run_id, tool_use_id,
  description, is_backgrounded, task_type: "local_bash"}`。它比工具调用晚两三秒（命令行的
  执行前检查）。
- 执行期间 stdout 没有任何输出帧（没有 `task_progress`），但输出在实时写文件：
  `<临时目录>/claude/<项目哈希>/<会话 id>/tasks/<task_id>.output`。让它每 4 秒打一行，
  文件就每 4 秒长一行。Bash 和 PowerShell、前台和后台都一样。
- 结束时发 `system/task_notification`：`{task_id, tool_use_id, status: "completed",
  output_file, duration_ms}`；后台任务另有 `system/task_updated`（`patch.status`）与
  `system/background_tasks_changed`。前台命令的输出文件在结束后被清掉，后台的保留。
- 代码里已有的注释提醒：`task_updated` 的终态（killed/stopped）不一定伴随 `task_notification`。
- 项目哈希目录的算法不明，按会话 id 找即可（`claude/*/<sid>/tasks/<task_id>.output`）。

## 目标

托管会话里正在执行的命令，网页实时看到它的输出末尾。

## 方案

### 服务端：跟着输出文件读

新模块 `claude_sessions/tool_tasks.py` 的 `ToolTaskTracker`，每个托管进程一个：

- 收到 `task_started`（`task_type` 缺省或为 `local_bash`）时登记任务：`task_id`、
  `tool_use_id`、所属 job、工具名与精简后的参数（取自流式预览块）、描述、是否后台。
- 一个跟读线程，每 0.5 秒轮询登记中的任务：先定位输出文件（10 秒内没找到就放弃，
  不再找），再只读新增的字节；每个任务只保留末尾 8 KiB 文本。文件变短（被清掉）就从头读。
- 文本变化时发 transient 事件 `tool_output`，每个任务最多每秒 2 次，带的是**累计末尾**
  而不是增量——两路 SSE 重复投递、迟到事件都幂等，和思考预览一个思路：
  `{hosted, job, tool_use_id, task_id, name, input, description, background, text, bytes,
  lines, done, status}`。
- `task_notification`（任何状态）或 `task_updated` 的非运行状态算结束：补读一次，发
  `done: true` 后移除。回合结束时这个回合还没结束的任务直接丢弃；进程退出时线程停掉。
- 解码：先按 UTF-8 严格解，第一次失败就改用 gb18030（中文 Windows 上 PowerShell 的输出
  可能是 GBK）。去掉 ANSI 转义序列。
- `snapshot()` 返回登记中任务的公开状态，供 SSE 快照与详情接口使用。

### 网页

- 正在运行的命令卡片下多一块实时输出（`<pre>`，限高内部滚动），显示末尾若干行；
  贴底时自动跟底，往上翻看时不打扰。卡片状态显示"运行中 · N 行"，结束后"已结束 · N 行"。
- 事件到达时：已有同 `tool_use_id` 的流式预览卡就附着上去；没有（中途打开页面、重连）
  就自己建一张卡。**命令结束后**才按 `tool_use_id` 与转录对账移除——`tool_use` 那一行在命令
  执行期间就已经落盘（结果还没出），这时对账会让输出卡在每次事件与对账之间反复重建。
- 会话级 SSE 快照（`live_outputs`）与详情接口（`live_outputs`）带上登记中的任务：打开页面
  就能看到，SSE 断了也能靠轮询兜底。只增不删：没出现在列表里的本地条目不删，等结束事件
  或转录对账。唯一的例外是 SSE 断线期间错过了结束事件：比本地条目**更新**的列表（详情请求
  发出、快照到达的时刻作为新鲜度下限）里连续两次没有它，就标成已结束，否则它会一直显示
  "运行中"直到回合结束。
- `tool_output` 进 `SSE_TYPES`。回合结束、进程退出的清理沿用 `clearLiveStream`。
- 命令结束后正式工具卡要能带出结果。实现时发现一个原有问题：工具结果是事后合并进同一条
  消息的，而会话页的增量刷新只取游标之后的新消息，命令一跑得比轮询间隔长，那条工具消息就
  永远补不上结果，回合一结束卡片停在“待结果”（用改动前的模板实测同样如此）。现在有新消息
  到达时连同它前面的 20 条一起重取；没有新消息时不发请求，日常轮询的流量不变。

### 顺带：让托管会话稳定拿到 Bash 工具

命令行按 PATH 上**第一个** `git.exe` 推导 Git Bash 的位置（实测：PATH 上
`Git\mingw64\bin` 排在 `Git\cmd` 前面时找不到；`Git\cmd` 在前或去掉 mingw64 的项就找得到；
设 `CLAUDE_CODE_GIT_BASH_PATH` 一定找得到）。Git 装在默认位置以外的机器上，从 Git Bash
窗口里启动 monitor，托管会话就没有 Bash 工具，模型只用 PowerShell，也不报错。

`util.child_env` 在 Windows 上、且没设 `CLAUDE_CODE_GIT_BASH_PATH` 时，从 PATH 上第一个
含 `git.exe` 的目录向上找 Git 根目录（含 `cmd`、`mingw64` 或 `usr` 子目录的那一级），
根下有 `bin\bash.exe` 就带上这个变量。推不出来什么都不做，行为与现在一致。

## 接口变化

- 新 transient SSE 事件 `tool_output`。
- 会话级 SSE 快照多 `live_outputs: [...]`；`GET /sessions/<id>` 多 `live_outputs`；
  没有在跑的命令时是空列表。
- `Hosted.info()` 多 `live_tasks`（数量）。
- 托管子进程环境可能多一个 `CLAUDE_CODE_GIT_BASH_PATH`。

## 明确不做（YAGNI）

- **终端里跑的会话**：没有 stdout 可听，只能靠"目录里新出现的文件"猜对应哪条命令，多个命令
  并行时会错。以后想要再单独设计。
- 子代理内部的命令：不在主进程的输出流里。
- 输出里搜索、下载、复制按钮；图表；新依赖。
- 不改工具结果的最终展示（仍由转录轮询一次性补上）。

## 测试

- `tests/test_tool_tasks.py`：登记与定位、实时读取与节流、结束补读、文件找不到、文件变短、
  末尾上限、GBK 回退、ANSI、回合结束丢弃、快照、数量上限。
- `tests/test_hosted_stream.py`：`task_started` 取工具名与参数、`task_notification` /
  `task_updated` 收尾、非 shell 任务类型不登记、进程退出停线程。
- `tests/test_management_api.py`：详情与快照带 `live_outputs`。
- `tests/test_util.py`：Git Bash 推导的几种 PATH 形态、已有变量不覆盖。
- `tests/test_frontend_controls.js`：事件附着或建卡、状态文案、结束后保留到对账、快照与详情
  兜底、结束的 job 屏蔽迟到事件。
- `tests/smoke_tool_output_live.py`（默认跳过）：真实命令行跑一条每 4 秒打一行的命令，
  断言 `tool_output` 事件逐步增长、最后带 `done`。
