# 审查后修复 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修掉第 1、2 批审查后留下的六项：子代理用量并入父会话、重算读失败重试、跨边界消息不被挤出记忆、提示条位置跟随、读屏不重复播报、`fmtTok` 的 B 单位。

**Architecture:** 每份独立子代理转录是一个只读 usage 的来源（`usage.AgentUsage`），挂在父会话的扫描上增量解析，首读交给已有的后台线程；父会话对外把两者相加。其余五项都是局部改动。

**Tech Stack:** Python 标准库；现有自包含 SPA。

**Spec:** `docs/superpowers/specs/2026-12-06-review-fixes-design.md`

## Global Constraints

- 只用 Python 标准库；`config` 常量在使用处一律 `config.X` 访问。
- 常量值：`AGENT_USAGE_SCAN_SECONDS = 30.0`、`AGENT_USAGE_CHUNK_BYTES = 2 * 1024 * 1024`、
  `AGENT_USAGE_TICK_BYTES = 4 * 1024 * 1024`、`USAGE_RECOUNT_IDLE_SECONDS = 10.0`、
  `USAGE_RECOUNT_ATTEMPTS = 3`、`USAGE_RECOUNT_RETRY_SECONDS = 1.0`。
- 锁顺序只能是 `mon.lock` → `sess.usage_lock`；增量解析在 `sess.usage_lock` 内进行，落盘快照
  不会读到封口一半的状态。
- 不把子代理转录当会话扫描；`CACHE_VERSION` 不变。
- 代码注释与文档用中文；提交信息用中文 conventional commit，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

1. **落盘位置劈开一条消息**：重启后不多算不少算——Task 1（`AgentUsage` 的封口规则）与 Task 3
   （重启用例）。
2. **子代理文件在未封口消息之内变短**（`offset ≤ 大小 < pos`）：从 `offset` 重读，不丢已封口的
   用量——Task 3。
3. **后台首读完成前父会话被截断重置**：结果丢弃，不写进新会话对象——Task 3。
4. **持续读失败的子代理文件**：只登记一次、只记一行日志，不每轮重试——Task 3。
5. **提示条显示期间会话视图被整体重画**：`ResizeObserver` 换盯新节点——Task 4。

---

### Task 1: `usage.AgentUsage` 与 `scan_usage_lines`

**Files:**
- Modify: `claude_sessions/usage.py`、`claude_sessions/config.py`
- Test: `tests/test_usage.py`

**Interfaces:**
- Produces:
  - `class AgentUsage`：`AgentUsage(offset=0, tokens=(0, 0, 0, 0))`；属性 `offset`、`tokens`（4 个 int
    的列表）、`pos`（初值 `offset`）、`open_id`、`open`（4 个 int 的列表）；
    `feed(line_start, line_end, mid, values) -> None`、`total() -> list[int]`（`tokens + open`）、
    `state() -> list[int]`（`[offset, input, output, cache_read, cache_creation]`）；
    类方法 `to_list(mapping) -> list`（`[[name, *state()], …]`，按 name 排序）、
    `from_list(items) -> dict`（只收 name 为非空字符串、后跟 5 个非负整数的条目）。
  - `UsageSeen.hold: bool`（默认 `False`）：为真时 `record` 不淘汰；`UsageSeen.trim() -> None`
    裁剪到上限（`merge_tail` 末尾本来就裁剪）。
  - `scan_usage_lines(path, start, feed, limit=None, should_stop=None, pause=None)`
    `-> int | RECOUNT_ABORTED | None`：返回区域末尾半行的起点（读完即文件末尾）。

- [x] **Step 1: 写失败的测试**（`tests/test_usage.py` 新增 `AgentUsageTests`、`ScanUsageLinesTests`）

  - `test_open_message_seals_when_next_message_starts`：依次喂 X(10,1,5,0)@0–100、X(10,1,5,0)@100–200、
    Y(20,2,0,0)@200–300、Y(25,2,0,0)@300–400、无 id(3,3,3,3)@400–450，断言
    `total() == [38, 6, 8, 3]`、`state() == [450, 38, 6, 8, 3]`。
  - `test_restart_rereads_open_message_exactly_once`：不重启一路喂到底的 `total()`，等于
    "在任意一行之后落盘（`state()`）→ 新建 `AgentUsage(offset, tokens)` → 从 `offset` 把剩下的行
    重喂"得到的 `total()`（至少覆盖：未封口消息只有第一行时、后续行到齐后）。
  - `test_line_without_id_seals_immediately`：无 id 的行各算一次，`offset` 越过它。
  - `test_state_roundtrip_drops_malformed`：`to_list` / `from_list` 回读一致；`"bad"`、长度不对、
    负数的条目丢弃。
  - `test_scan_usage_lines_feeds_countable_lines_and_leaves_partial_line`：文件三行（user、assistant、
    assistant）加半行：回调只收到两行的 `(起点, 终点, id, 数值)`，返回值等于半行起点；补全半行后
    从返回值再扫一次，收到第三行；`limit` 切在行中间时返回该行起点。
  - `test_scan_usage_lines_missing_file_and_stop`：文件不存在返回 `None`；`should_stop` 为真返回
    `usage.RECOUNT_ABORTED`。
  - `test_usage_seen_hold_keeps_ids_until_released`：`limit=2`，`hold = True` 后登记 5 个 id 都在；
    `hold = False`、`trim()` 后只剩最近 2 个。

- [x] **Step 2: 运行测试，确认失败**

  Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage -v`
  Expected: 新用例 ERROR / FAIL

- [x] **Step 3: 实现**

  `config.py` 在用量常量之后加上 Global Constraints 里的五个常量（各带一行注释）。

  `UsageSeen.record` 的淘汰循环改成 `while not self.hold and len(self.items) > limit`；新增 `trim()`
  （淘汰最旧的直到不超过 `self.limit`）。

  `AgentUsage.feed` 的算法：

  ```python
      def feed(self, line_start, line_end, mid, values):
          if self.open_id is not _NO_OPEN and mid is not None and mid == self.open_id:
              for i in range(4):
                  if values[i] > self.open[i]:
                      self.open[i] = values[i]
              return
          if self.open_id is not _NO_OPEN:
              self._seal()            # 换了一条消息：上一条封口
          self.offset = line_start
          self.open_id = mid
          self.open = list(values)
          if mid is None:             # 没有可用 id 的行自成一条消息，立即封口
              self._seal()
              self.offset = line_end
              self.open_id = _NO_OPEN
  ```

  `scan_usage_lines` 的循环：

  ```python
      base = start          # carry 在文件里的位置；区域末尾若有半行，它就是半行的起点
      read = start          # 已读到的文件位置
      carry = b""
      with open(path, "rb") as f:
          f.seek(start)
          while limit is None or read < limit:
              if should_stop is not None and should_stop():
                  return RECOUNT_ABORTED
              size = config.USAGE_RECOUNT_CHUNK_BYTES if limit is None \
                  else min(config.USAGE_RECOUNT_CHUNK_BYTES, limit - read)
              chunk = f.read(size)
              if not chunk:
                  break
              read += len(chunk)
              data = carry + chunk
              cut = data.rfind(b"\n")
              if cut < 0:
                  carry = data
              else:
                  for raw in data[:cut].split(b"\n"):
                      end = base + len(raw) + 1
                      rec = _line_record(raw)
                      if rec is not None:
                          feed(base, end, rec[0], rec[1])
                      base = end
                  carry = data[cut + 1:]
              if pause is not None:
                  pause(0.01)
      return base
  ```

  外层 `try/except OSError` 返回 `None`；`start`、`limit` 取整并保证 `limit >= start`。

- [x] **Step 4: 运行测试，确认通过**

  Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage -v`
  Expected: OK

- [x] **Step 5: 提交**

  ```bash
  git add claude_sessions/usage.py claude_sessions/config.py tests/test_usage.py
  git commit -m "feat: 子代理转录的用量累计与逐行读取"
  ```

---

### Task 2: `Session` 保存并投影子代理转录的用量

**Files:**
- Modify: `claude_sessions/session.py`
- Test: `tests/test_session_state.py`

**Interfaces:**
- Consumes: Task 1 的 `usage.AgentUsage`。
- Produces:
  - `Session.agent_usage: dict[str, usage.AgentUsage]`、`Session.agent_pending: set[str]`
    （已登记后台首读、尚未完成的文件名）、`Session.agent_checked_at: float`（初值 `0.0`）。
  - `summary()` 与 `detail()` 的 `subagent_tokens` = 内联行 + 全部 `AgentUsage.total()`。
    `Session.subagent_tokens` 本身仍然只记内联行。

- [x] **Step 1: 写失败的测试**

  `tests/test_session_state.py`：
  - `test_summary_adds_agent_transcripts_to_subagent_tokens`：喂一行内联 sidechain（output 5），
    再放两份 `AgentUsage`（各喂一行 output 10、output 7），断言
    `summary(300)["subagent_tokens"]["output"] == 22`、`detail(300)["subagent_tokens"]["output"] == 22`，
    而 `sess.subagent_tokens["output"] == 5`。
  - `test_agent_usage_survives_cache_roundtrip`：`cache_state()["agent_usage"]` 落盘回读后两份状态
    的 `state()` 不变；坏条目被丢弃。

- [x] **Step 2: 运行测试，确认失败**

  Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_state -v`

- [x] **Step 3: 实现**

  `__init__` 加三个字段；`cache_state()` 在 `usage_lock` 内多返回
  `"agent_usage": usage.AgentUsage.to_list(self.agent_usage)`；`restore_cache()` 用
  `usage.AgentUsage.from_list` 宽松恢复；`summary()` 在 `usage_lock` 内求和。

- [x] **Step 4: 运行测试，确认通过**

  Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_state tests.test_scan_cache -v`

- [x] **Step 5: 提交**

  ```bash
  git add claude_sessions/session.py tests/test_session_state.py
  git commit -m "feat: 会话保存子代理转录的用量并计入 subagent_tokens"
  ```

---

### Task 3: `Monitor` 跟读子代理目录、重算重试、hold、线程空闲时间

**Files:**
- Modify: `claude_sessions/core.py`
- Test: `tests/test_scan_cache.py`

**Interfaces:**
- Consumes: Task 1、Task 2。
- Produces:
  - `Monitor.agent_usage_scanned: int`
  - `Monitor._scan_agent_usage(self, sess, path) -> bool`（用量状态有没有变化）
  - `Monitor._schedule_agent_backfill(self, sess, path, name) -> None`
  - `Monitor._run_agent_backfill(self, job) -> bool`、`Monitor._apply_agent_backfill(self, job, state) -> bool`
  - 重算队列里的任务有两种：旧缓存重算仍是 `(sess, path, limit, base)`；子代理首读是
    `("agent", sess, path, name)`。`usage_recount_inline` 为真时两种都在登记时同步执行。

- [x] **Step 1: 写失败的测试**（`tests/test_scan_cache.py`，沿用 `write`/`append`/`user_line` 等装置；
  子代理目录是 `self.transcript.parent / "sid-1" / "subagents"`）

  - `test_agent_transcripts_are_backfilled_and_followed`（`usage_recount_inline = True`）：
    两份子代理文件各两条消息；`scan_once()` 后 `by_sid("sid-1").summary(600)["subagent_tokens"]["input"]`
    等于四条消息之和、`agent_usage_scanned == 2`。给其中一份追加一条消息、再 `scan_once()`
    （把 `agent_checked_at` 置 0 强制看目录），数值随之增加。
  - `test_agent_usage_restart_does_not_recount_open_message`：首读后重启（新的 `Monitor`，同一份缓存），
    数值不变；给未封口的那条消息追加一行同 id 的续行、再扫描，数值不翻倍。
  - `test_agent_backfill_runs_in_background_worker`：不设 inline，`scan_once()` 后
    `usage_recount_queue.join()`，数值正确、`agent_usage_scanned == 1`。
  - `test_truncated_agent_file_is_rebuilt_and_deleted_one_dropped`：把一份子代理文件换成更短的内容 →
    下次扫描按新内容重算；删掉另一份 → 它的用量从合计里消失。
  - `test_agent_dir_is_checked_every_tick_when_working_and_periodically_otherwise`：
    `patch.object(util, "now_ts", …)`：`working` 且时间不前进时连续两轮都看目录；`idle` 时 30 秒内
    不看、过了 30 秒看一次（用 `patch.object(monitor.Monitor, "_scan_agent_usage", …)` 计数）。
  - `test_subagent_session_itself_has_no_agent_scan`：`is_subagent` 的会话不进这条路径。
  - `test_recount_retries_transient_read_failure`：`usage.recount` 前两次返回 `None`、第三次返回真实
    结果（`patch` 替换，并确认文件存在），重算被应用。
  - `test_recount_gives_up_after_retries_or_when_file_is_gone`：三次都 `None` → 推进版本、数值保留；
    文件不存在时不重试。
  - `test_usage_seen_holds_ids_until_recount_applies`：`USAGE_SEEN_LIMIT` patch 成 2；旧条目恢复后、
    重算应用前追加 5 条新消息，`len(sess.usage_seen.items) == 5`；应用后不超过 2 且 `hold` 为假。
  - `test_worker_exits_after_idle_and_restarts`：`USAGE_RECOUNT_IDLE_SECONDS` patch 成 `0.3`；任务做完
    约 1 秒内线程结束；再次登记能起新线程并完成。

- [x] **Step 2: 运行测试，确认失败**

  Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -v`

- [x] **Step 3: 实现看目录与首读**

  - `_scan_path_locked` 在两处调用 `_scan_agent_usage`：父文件没有新增而提前返回之前（非强制）、
    解析提交之后（强制）。外面包一层判断：`sess.is_subagent` 直接返回；非强制时
    `now - sess.agent_checked_at < config.AGENT_USAGE_SCAN_SECONDS` 且 `state != "working"` 就不看。
    看完更新 `agent_checked_at`，状态有变化就 `self.cache_dirty = True`。
  - `_scan_agent_usage` 按 spec「何时看子代理目录」的四条规则实现：`os.scandir` 只收
    `agent-*.jsonl`；已知但目录里没了的（含已登记未完成的）丢掉；没有状态且未登记的登记首读；
    `大小 < offset` 丢掉状态并重新登记；`offset <= 大小 < pos` 把 `pos` 退回 `offset`；
    `大小 > pos` 在 `sess.usage_lock` 内用 `scan_usage_lines` 增量读到 `pos + AGENT_USAGE_CHUNK_BYTES`。
  - `_schedule_agent_backfill`：名字进 `agent_pending`；inline 时直接 `_run_agent_backfill(job)`，
    否则入队后 `_start_usage_recount_thread()`。
  - `_run_agent_backfill`：新建 `AgentUsage()`，`scan_usage_lines(path, 0, au.feed,
    should_stop=self.shutdown_event.is_set, pause=self.shutdown_event.wait)`；返回 `None`（读失败）时
    名字留在 `agent_pending`、打印一行 `[usage] 子代理用量统计失败 (<path>)` 后返回 `False`；
    `RECOUNT_ABORTED` 同样留在 `agent_pending`；否则 `au.pos = 返回值` 并交给 `_apply_agent_backfill`。
  - `_apply_agent_backfill`：在 `mon.lock` 内确认 `self.sessions.get(str(path 的父转录)) is sess`
    且名字仍在 `agent_pending`，再在 `usage_lock` 内 `sess.agent_usage[name] = state`、移出
    `agent_pending`；`agent_usage_scanned += 1`、`cache_dirty = True`。
  - worker：取到 `"agent"` 标签的任务走 `_run_agent_backfill`，其余走 `_run_usage_recount`；
    空闲判定改用 `config.USAGE_RECOUNT_IDLE_SECONDS`（`get(timeout=min(1.0, 空闲秒数))`，从第一次
    取空开始计时）；退出前另打印 `[usage] 已统计 N 份子代理转录的用量`（N 非零才打印）。

- [x] **Step 4: 实现重算重试与 hold**

  - `_run_usage_recount`：最多 `config.USAGE_RECOUNT_ATTEMPTS` 次；结果为 `None` 且文件仍存在且
    还有次数时 `self.shutdown_event.wait(config.USAGE_RECOUNT_RETRY_SECONDS)` 后重试；被中止立即停。
  - `_schedule_usage_recount` 在 `usage_lock` 内把 `sess.usage_seen.hold` 置真；`_apply_usage_recount`
    在推进版本的两条路径（读取失败、校正成功）上把 `hold` 置假并 `trim()`，被中止的路径不动。

- [x] **Step 5: 运行全部后端测试，确认通过**

  Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
  Expected: OK

- [x] **Step 6: 提交**

  ```bash
  git add claude_sessions/core.py tests/test_scan_cache.py
  git commit -m "feat: 父会话跟读子代理转录的用量，重算读失败重试"
  ```

---

### Task 4: 前端——提示条位置跟随、读屏播报、B 单位

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Produces: `watchToastTargets() -> None`（在 `renderToasts` 里调用）；
  `fmtTok` 对 ≥ 1e9 返回两位小数的 B。

- [x] **Step 1: 写失败的测试**

  - `提示条：显示期间用 ResizeObserver 盯着发送区与状态胶囊`：在沙箱里挂一个假的 `ResizeObserver`
    （记录 `observe` 的目标与回调），来一条提示后两个目标都被盯上；回调触发会重算位置；提示条清空后
    不再盯。
  - `提示条：只有新入场的提示条对读屏可播报`：两条提示时第一条带 `aria-hidden="true"`、第二条带
    `role="status"`；容器仍带 `aria-live="polite"`。
  - `fmtTok：十亿以上用 B`：`fmtTok(1e9) === "1.00B"`、`fmtTok(10295e6) === "10.30B"`、
    `fmtTok(999e6) === "999.0M"`。

- [x] **Step 2: 运行测试，确认失败**

  Run: `node --test tests/test_frontend_controls.js`

- [x] **Step 3: 实现**

  - `renderToasts` 里 `updateToastOffset()` 之后调用 `watchToastTargets()`：有提示时用
    `ResizeObserver`（存在才用）盯 `main.convview .composer` 与 `main.convview .composer-status`，
    目标变了就换；提示条清空时断开。回调只做 `updateToastOffset()`。
  - 每条提示条的 `role="status"` 只给 `enterKey` 那一条，其余带 `aria-hidden="true"`。
  - `fmtTok` 在 M 之前加 B。

- [x] **Step 4: 运行测试，确认通过**

  Run: `node --test tests/test_frontend_controls.js`
  Expected: 全部 pass

- [x] **Step 5: 提交**

  ```bash
  git add templates/index.html tests/test_frontend_controls.js
  git commit -m "fix: 提示条位置跟随发送区变化，读屏只播报新入场的提示条，用量显示 B 单位"
  ```

---

## 收尾核对（主控）

- 全量后端单测与前端测试通过。
- 用独立实现对真实的 2344 份子代理转录逐份核对，与隔离实例给出的 `subagent_tokens` 一致。
- 隔离实例演练：首读耗时、重启不翻倍、硬杀后能续上。
- 真实浏览器：提示条在状态胶囊出现时上移；页面隐藏时发浏览器通知。
- `CLAUDE.md`、两批的设计与计划同步。

## 实施说明（2026-12-06）

后端 Task 1–3 由一个子代理实施，Task 4 由主控同时做（文件不重叠）；全部落地后集中测试、修复。
提交：`0e7c1ad`、`b2ed225`、`8a39f5c`（Task 1–3），`7a7cc12`（Task 4），集中测试后的修正
`e76a840`、`8d51f3a`、`34dfaa9`，文档单独提交。

### 与原计划的偏差

1. `scan_usage_lines` 只在后面还有数据要读时才 `pause`：不在持有文件句柄时睡 10ms
   （Windows 上会挡住并发的删除/改名）。
2. 增量读取先喂 `AgentUsage.copy()`、读完再整体替换（新增 `copy()`，计划接口未列）：读失败或中止时
   原状态不动；直接在原对象上喂，失败后从同一个 `pos` 重喂会把已封口的消息算两次。
3. 节奏判断放在 `_follow_agent_usage`，`_scan_agent_usage` 只负责列目录；空闲计时用
   `time.monotonic()`，不受 `now_ts` 替换影响。
4. 新增用例 `test_agent_backfill_read_failure_is_registered_once`（Review Focus 4）。
5. 既有用例 `test_on_demand_subagent_uses_cache_before_main_scan` 的三个 Monitor 改为 inline；
   `test_transcript_read_does_not_hold_monitor_lock` 的假路径补了 `parent`。

### 集中测试后的修正（主控）

6. **单行超过增量窗口会永远卡住**（审代码时发现）：窗口里没有完整行就读不到任何进展，`pos` 不动，
   下一轮还是同样的窗口。现在把窗口放大 8 倍重读，直到有进展或读到末尾。新增用例
   `test_agent_line_longer_than_incremental_window_still_progresses`。
7. **追赶按轮分摊**：增量解析持着会话锁，父会话的子代理多、停机期间又积累了很多内容时，一轮可能
   读几百 MB。新增 `AGENT_USAGE_TICK_BYTES`，读满即止并把 `agent_checked_at` 置 0，下一轮接着读。
   新增用例 `test_agent_catch_up_is_budgeted_per_tick`。
8. `tests/test_transcript_parsing.py` 的 `SubagentDiscoveryTests` 改为同步首读：父会话带子代理目录，
   后台线程正读文件时清理临时目录，在 Windows 上报文件被占用（全量 4 次里 1 次失败）。改后连跑稳定。
9. `_apply_usage_recount` 在"同一对象已是新版本"的早退分支也释放 `hold`。
10. 前端"叠不下就减条"的判定改用布局位置——真实浏览器里每来一条新提示都把上一条挤掉（上一批
    引入的缺陷，这次核对时发现）。详见第 2 批计划的"审查后补充二"。

### 集中测试记录

- 后端全量 418 个通过（此前 395），连跑多次稳定；前端 192 个通过（此前 189）。
- 真实子代理转录逐份核对（只读）：2349 份里 2348 份与独立实现一致（1 份因 120 秒内被改写跳过），
  0 不一致、0 异常，两种实现合计 42 秒。去重后全部子代理的用量合计：输入 209.4 亿、输出 7039 万、
  缓存读 273.5 亿 token。
- 隔离实例演练（缓存复制一份、转录只读）：
  - 启动 6 秒后硬杀，再重启：缓存里 0.6 秒出现子代理用量，旧条目重算与 2349 份子代理首读在
    57.5 秒内全部结束，日志为 `[usage] 已校正 268 个旧会话的用量` 和
    `[usage] 已统计 2349 份子代理转录的用量`。
  - 271 个会话接口给出的 `subagent_tokens` 与独立实现完全一致，0 不一致（3 个活动中的会话不比较）；
    274 个会话里 111 个非零，最大的是 9117cce6：输入 38.8 亿、输出 724 万。
  - 再次重启：不再有重算日志，274 个会话的子代理用量全部不变——未封口的消息被重读但没有重算。
  - 缓存 4.71 MB → 5.27 MB（2349 份子代理状态不到 600 KB）。
  - 每轮扫描的耗时（进程内，274 个会话）：不看子代理目录时稳定约 17 毫秒；看了之后首轮约
    0.7–0.95 秒（一次性：重启后每份子代理转录要把未封口的那条消息重读一遍），之后有 working
    会话时约 33–55 毫秒，每 30 秒全体重看一轮时约 110–150 毫秒。
- 真实浏览器（系统 Chrome，连正在运行的 8765）：见第 2 批计划"审查后补充二"。
- 仍待真机确认：手机键盘的真实高度、读屏对提示条的播报。

### 升级后第一次启动会看到什么

- 启动后约 1 分钟内，后台依次完成旧条目的用量重算（3.67 GB）和 2349 份子代理转录的首读
  （4.67 GB），日志各打印一行汇总。期间会话卡的"输出 X tok"与 `#tokchip` 悬停提示里的子代理用量
  逐份补齐。
- 之后每次启动没有这两行，子代理用量直接从缓存恢复。
