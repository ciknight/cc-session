# 会话审查后修复 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修掉会话审查留下的 5 条 Medium，以及让新增测试成立所必需的 3 条 Low。

**Architecture:** 后端三处小修（续跑记录放回、清理后的历史按同一批与已知项目归并、实时输出跳读时重置解码器），
前端三处小修（用量面板按需重画、失败提示走瞬时提示、增量重取按消息身份对齐并容忍请求被拒），再补上
审查点名的测试缺口。不引入新依赖，不改既有接口的响应结构。

**Tech Stack:** Python 标准库；现有自包含 SPA（`templates/index.html`）；unittest 与 `node --test`。

**Spec:** `docs/superpowers/specs/2026-12-06-session-review-fixes-design.md`

## Global Constraints

- 只用 Python 标准库与现有前端依赖；`config` 常量在使用处一律 `config.X` 访问。
- 锁顺序只允许 `Hosted.ready → mon.lock`、`mon.lock → sess.usage_lock`，以及从任一方向进入登记表
  （`turn_ledger`）自己的锁；登记表的锁是叶子，持有它时不拿别的锁。
- 不改既有接口的响应结构；历史文件 `usage-history.json` 只增加一个可选键 `projects`，`version` 仍为 1。
- 不改动 `CLAUDE.md`、README 与 `docs/`（文档由主控统一处理）。
- 代码注释与文档用中文；提交信息用中文 conventional commit，正文用 `- ` 列表，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`；提交一律路径限定
  （`git add <明确路径> && git commit -F - -- <同样路径>`），不要带上别人的文件。
- 后端测试：`PYTHONPATH=. PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m unittest <模块.类.方法>`；
  前端测试：`node --test --test-timeout=60000 tests/test_frontend_controls.js`。
- 每个任务先写会失败的用例、看到它失败，再改实现让它通过；只跑本任务点名的测试。

## Review Focus

1. **续跑消息写进命令行之后进程被杀**：记录不放回，新回合的登记照旧留着——Task 1。
2. **历史文件没有 `projects`，或它不是字符串列表**：按空集读、不抛，下次写入补上——Task 2。
3. **离开用量面板后重新进入，数据与上次相同**：仍要整块画出来——Task 4。
4. **重取时本地最后一条在服务端找不到**：退回只追加，新消息不丢——Task 6。
5. **跳读时编码已是 gb18030、出错模式是 replace**：新解码器保持两者——Task 3。

---

### Task 1: 续跑进程在续跑消息写进命令行之前收尾时，放回被打断的记录

**Files:**
- Modify: `claude_sessions/core.py`（`host_session`、`_host_session_locked`、`resume_interrupted`）
- Modify: `claude_sessions/hosted.py`（`Hosted.__init__`、`start`、`_send_loop`、`_finish_job`、进程退出块）
- Test: `tests/test_session_review_fixes.py`（新）

**Interfaces:**
- Consumes: `TurnLedger.begin(sid, info)`；`resume_interrupted` 现有的「非 202 把记录放回去」。
- Produces:
  - `Monitor.host_session(self, cwd, resume_id, text, force=False, model=UNSET, approval=None,
    effort=UNSET, images=None, resume_source=None)`；`_host_session_locked` 同样多一个 `resume_source`，
    原样交给 `Hosted`。
  - `Hosted.__init__(…, effort=None, resume_source=None)`：`self.resume_source = resume_source`
    （`{"sid": str, "rec": dict}` 或 `None`），`self.resume_job_id = None`。
  - `Hosted._restore_resume_source_locked(job=None)`：调用者持有 `ready`。来源为空直接返回；带 `job` 时
    只在 `job.get("id") == self.resume_job_id` 且 `not job.get("_written")` 时放回。放回 = 清掉来源并
    `self.mon.turn_ledger.begin(source["sid"], source["rec"])`。调用点四处：`_finish_job`（当前回合块之后，
    不论这条消息是否已被领取）、发送线程的写入失败分支、`interrupt()` 取消还没写进去的排队项处、
    进程退出块（不带 `job`）。

- [x] **Step 1: 写失败的用例**（新文件，搭法照 `tests/test_interactions.py` 的 `setUp`：临时 `CLAUDE_DIR`、
  一个 `Session("fake-session", …)`、`mon.sessions[str(sess.path)] = sess`；`Popen` 替换照 `fake_popen`）

```python
class ResumeSourceTests(unittest.TestCase):
    def seed(self):   # 登记一条"被打断"的回合
        self.mon.turn_ledger.begin("fake-session", {
            "cwd": str(self.root), "started_at": util.now_ts() - 3600, "prompt": "cut", "approval": "full"})

    def test_record_returns_when_resumed_process_dies_before_the_turn_starts(self):
        self.seed()
        original = subprocess.Popen
        def popen(cmd, **kwargs):       # 命令行启动即退出（参数非法、握手被拒、--claude-bin 指错）
            return original([sys.executable, "-c", "import sys; sys.exit(3)"], **kwargs)
        with patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.resume_interrupted("fake-session")
        self.assertEqual(code, 202)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[resp["job_id"]]["status"] == "failed"))
        self.assertEqual(self.mon.turn_ledger.get("fake-session")["prompt"], "cut")
        self.assertTrue(self.mon.interrupted_info(self.sess))

    def test_record_stays_gone_after_a_successful_resume(self):
        self.seed()
        code, resp = self.resume("fake-session")
        self.assertEqual(code, 202)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[resp["job_id"]]["status"] == "done"))
        host = next(h for h in self.mon.hosted.values() if h.resume_id == "fake-session")
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: host.status == "exited"))
        self.assertIsNone(self.mon.turn_ledger.get("fake-session"))
        self.assertFalse(self.mon.interrupted_info(self.sess))

    def test_record_returns_when_the_resume_message_cannot_be_written(self):
        self.seed()
        original = hosted.Hosted._write
        def broken(self_, obj):
            if obj.get("type") == "user":
                raise RuntimeError("write failed")   # 不是控制失败：进程还活着
            return original(self_, obj)
        with patch.object(hosted.Hosted, "_write", broken):
            code, resp = self.resume("fake-session")
        job = self.mon.jobs[resp["job_id"]]
        self.assertTrue(self.wait_for(lambda: job["status"] == "failed"))
        self.assertIn("write failed", job["error"])
        self.assertEqual(self.mon.turn_ledger.get("fake-session")["prompt"], "cut")
```

- [x] **Step 2: 跑用例确认失败**：四条与修复相关的用例在「记录为 None」处失败；守护用例
  `test_record_stays_gone_after_a_successful_resume` 修复前后都通过。
- [x] **Step 3: 实现**
  - `resume_interrupted`：`host_session(..., resume_source={"sid": sid, "rec": rec})`。
  - `Hosted.start`：`code, resp = self.send(first_text, self.selected_model)`；`resume_source` 非空时
    `self.resume_job_id = resp.get("job_id")`（`resp` 是 dict 时）；照旧返回 `code, resp`。
  - `_send_loop` 领取首条消息时（`resume_source` 非空且 `resume_job_id` 还是空）也记下
    `resume_job_id`，不依赖 `start()` 是否已经返回。
  - `_send_loop` 写成功处（`job["_written"] = True` 的那个 `with self.ready:` 块内）：
    `if job.get("id") == self.resume_job_id: self.resume_source = None`。
  - `_finish_job`：`if self.current is job:` 块之后调 `_restore_resume_source_locked(job)`——续跑消息在
    握手完成前被取消时它还不是当前回合，放进 `current` 块里要等进程退出才放回。
  - `_send_loop` 写入失败分支：`self._finish_turn(job)` 之后调 `_restore_resume_source_locked(job)`。
  - `interrupt()`：取消还没写进去的排队项之后调 `_restore_resume_source_locked(queued_job)`。
  - 进程退出块：`for job in dead: … _terminal_job_locked …` 之后、`self.ready.notify_all()` 之前调
    `_restore_resume_source_locked()`（不带 job）。
- [x] **Step 4: 跑点名测试**：新文件 3 条，加上 `tests.test_interactions` 里现有的续跑用例全部通过。
- [x] **Step 5: 提交**：`fix: 续跑进程在续跑消息写进命令行之前收尾时，放回被打断的记录`

### Task 2: 清理后的会话按同一批与历史里记下的项目一起归并

**Files:**
- Modify: `claude_sessions/core.py`（`_load_usage_history`、`_archive_dead_usage`）
- Test: `tests/test_session_review_fixes.py`

**Interfaces:**
- Produces: `_load_usage_history()` 返回 `{"merged": set, "rows": dict, "projects": set[str]}`；
  `usage-history.json` 多一个键 `"projects": [项目根, …]`（排序后的字符串列表）。
- Consumes: `Monitor.project_map(extra)`、`util.project_root`。

- [x] **Step 1: 写失败的用例**（同一个文件；缓存条目的桶列表照 `tests/test_scan_cache.py` 里
  `test_cleaned_session_stays_in_the_merged_project_row` 的写法）

```python
    def dead(self, cwd, count):        # 一条"转录已被清理"的缓存条目：某天某模型 count 条消息
        return {"session": {"cwd": cwd, "usage_buckets": [["2026-12-01|?", 1, 1, 0, 0, count]]}}
```
  （桶键里的模型名沿用历史用例里的占位值 `?`。）

```python
    def test_cleaned_ancestor_and_subdir_sessions_stay_in_one_row(self):
        big, web = self.root / "big", self.root / "big" / "web"
        for folder in (big, web):
            (self.root / "projects" / "p" / folder.name).mkdir(parents=True, exist_ok=True)
        dead = {str(self.root / "projects" / "p" / "big" / "a.jsonl"): self.dead(str(big), 10),
                str(self.root / "projects" / "p" / "web" / "b.jsonl"): self.dead(str(web), 10)}
        self.assertTrue(self.mon._archive_dead_usage(dead))
        rows = {r["project"]: r for r in self.mon.usage_report()["projects"]}
        self.assertEqual(list(rows), [str(big)])
        self.assertEqual(rows[str(big)]["messages"], 20)

    def test_projects_known_from_history_merge_later_batches(self):
        # 第一次运行只清理祖先；第二次运行（新的 Monitor，同一个配置目录）才清理子目录会话
        …第一次归并后 self.mon2 = monitor.Monitor(600)；只并入 web 的条目…
        self.assertEqual(list(rows), [str(big)])

    def test_history_without_projects_key_still_loads(self):
        # 手写一份没有 projects 的 version 1 历史文件
        self.assertEqual(self.mon._load_usage_history()["projects"], set())
        …并入一条后读回文件：JSON 里有 "projects"…
```

- [x] **Step 2: 确认失败**：第一条得到 `big`、`big/web` 两行。
- [x] **Step 3: 实现**
  - `_load_usage_history`：`projects` 取 `data.get("projects")` 里的非空字符串；文件缺失或损坏时为空集；
    返回值与 `self._usage_history` 都带 `projects`。
  - `_archive_dead_usage`：先收集本批全部非子代理条目的项目根
    `util.project_root(state["cwd"])`（cwd 不是非空字符串的条目照旧跳过）；
    `known = history["projects"] | 本批项目根`；在 `with self.lock:` 里**只调一次**
    `self.project_map(known)`（`known` 为空时不调，映射为 `{}`）；每个条目用 `pmap.get(root)`，
    取不到再回落到 `root or Path(key).parent.name`（现有写法）。
  - 保存：`projects = history["projects"] | {str(r) for r in 本批项目根}`，写进 `payload["projects"]`（排序），
    成功后更新 `self._usage_history`。
- [x] **Step 4: 跑点名测试**：新文件全部，加 `tests.test_scan_cache` 里现有的历史与清理用例。
- [x] **Step 5: 提交**：`fix: 被清理的会话按同一批与历史里记下的项目一起归并，不再拆行`

### Task 3: 实时输出跳读时清掉解码器的残留状态

**Files:**
- Modify: `claude_sessions/tool_tasks.py`（`start`、`_reset_reader`、`_decode_locked`、`_advance_locked`）
- Test: `tests/test_tool_tasks.py`

**Interfaces:**
- Produces: 任务记录多一个字段 `errors`（`"strict"` 或 `"replace"`），初值 `"strict"`。

- [x] **Step 1: 写失败的用例**

```python
    def test_skip_read_drops_stale_decoder_state(self):
        # 第一轮只读到半个多字节字符；随后落后超过 TICK_BYTES（1 MiB）触发跳读
        out.write_bytes(b"head\n\xe4"); tr.poll()
        out.write_bytes(b"x\n" * 600000 + "结论：完成\n".encode()); tr.poll()
        tr.finish("t1")
        self.assertTrue(events[-1]["text"].endswith("结论：完成\n"))
```
  另把现有跳读用例（`tests/test_tool_tasks.py:114-128` 一带）里被跳过的那段补上一个换行，
  让「对齐行首」分支真的执行；再加一条：已判为 gb18030 且出错模式为 replace 的任务跳读后仍是 gb18030 + replace。

- [x] **Step 2: 确认失败**：`test_skip_read_drops_stale_decoder_state` 的末尾是乱码。
- [x] **Step 3: 实现**
  - `start` 的记录加 `"errors": "strict"`；`_reset_reader` 重置为 `"strict"`。
  - `_decode_locked` 改用 replace 解码器的地方同时 `rec["errors"] = "replace"`。
  - `_advance_locked` 在 `skipped` 为真时（读文件之前）：`rec["decoder"] = _new_decoder(rec["encoding"],
    errors=rec["errors"])`、`rec["esc"] = ""`，注释写明旧状态属于被跳过的那一段。
- [x] **Step 4: 跑点名测试**：`tests.test_tool_tasks` 全部。
- [x] **Step 5: 提交**：`fix: 实时输出跳到文件末尾时换掉解码器，不再把 UTF-8 误判成 GBK`

### Task 4: 用量面板数据没变不重画，变了只换数据区

**Files:**
- Modify: `templates/index.html`（`paintUsage`、`loadUsage`、`usageHtml`、`usageShellHtml`、提示框相关函数）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: `fetchT`、`usageMounted`、`bindUsageRange`、`bindUsageTips`、`showUsageTip`、`hideUsageTip`。
- Produces:
  - `usageHtml(data)`：标题行不变；指标、图例、三张表包进 `<div id="usagebody">…</div>`；
    状态位的文字由 `usageStateText(data)` 给出（`"统计中：还有 N 个会话未补齐，数字会继续变化"` 或 `"统计完成"`）。
  - `paintUsage()`：面板没挂 → 整块画；面板挂着且 `JSON.stringify(usageData)` 与上次相同 → 直接返回；
    否则只替换 `#usagebody` 的内容与 `#usagestate` 的文字，并把提示框重新锚定到同一位置的条形
    （第 `t` 张 `.utable` 里的第 `i` 根 `.ubar`；原来锚点有键盘焦点就把焦点移过去；找不到就收起）。

- [x] **Step 1: 写失败的用例**（先读现有的用量面板用例，沿用它们的桩与 `boot` 搭法）
  - `用量面板：数据没变时定时刷新不重画`——同一份数据取两次，`main` 的 `innerHTML` 赋值次数不增加。
  - `用量面板：数据变了只换数据区`——`#usrange` 节点是同一个对象，`#usagebody` 的内容更新。
  - `用量面板：重新进入时即使数据相同也整块画出`。
  - `用量面板：重画后提示框锚到同一根条形`。
- [x] **Step 2: 确认失败**。
- [x] **Step 3: 实现**（按 Interfaces；数据签名用模块级变量，整块重画后也要记下）。
- [x] **Step 4: 跑前端测试**。
- [x] **Step 5: 提交**：`fix: 用量面板数据没变不重画，变了只换数据区`

### Task 5: 状态行的失败提示走瞬时提示，面板重画后补回

**Files:**
- Modify: `templates/index.html`（`flashSendSt`、`updateSendSt`、`bindSendBox` 里的十处失败提示）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Produces: `sendStFlash` 多一个字段 `id`（所属面板）；`updateSendSt` 在本面板的瞬时提示还在显示、且没有
  发送状态与图片错误时，节点文字不等于提示就把提示写回去。

- [x] **Step 1: 写失败的用例**
  - `状态行：中断失败的原因不被每秒刷新冲掉`——让 `/interrupt` 返回 500，连调三次 `updateSendSt`，
    文字仍是 `中断失败: …`。
  - `状态行：失败提示到期后回落任务状态`。
  - `状态行：面板重画后瞬时提示补回`。
  - 现有「例行刷新不覆盖瞬时提示」的用例保持通过。
- [x] **Step 2: 确认失败**（第一条在第一次 `updateSendSt` 后就被清空）。
- [x] **Step 3: 实现**：十处改成 `flashSendSt(id, 文案, 8000)`；`flashSendSt` 的 `flash` 记下 `id`；
  `updateSendSt` 的让路条件改成「提示属于本面板且未到期」，文字不等就补回。
- [x] **Step 4: 跑前端测试**。
- [x] **Step 5: 提交**：`fix: 状态行的失败提示也走瞬时提示，面板重画后补回`

### Task 6: 增量重取按消息身份对齐，请求被拒时退回只追加

**Files:**
- Modify: `templates/index.html`（`renderConversation` 里重取末尾的那一段）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Produces: `msgKey(m) -> string`：`角色 + "\u0000" + ts + "\u0000" + 首个片段的身份`
  （片段有 `tool_use_id` 用它，否则 `类型 + ":" + 文本前 60 个字符`）。

- [x] **Step 1: 写失败的用例**（沿用 `增量刷新：有新消息时连同前面一小段一起重取…` 的搭法）
  - `增量刷新：重取请求被拒时退回只追加`——重取的 `fetch` 直接 reject，新消息照常追加，不抛。
  - `增量刷新：服务端下标前移后按身份对齐，不插入重复消息`——本地 5 条，服务端在前面前插 3 条且没有
    新消息：重取后本地仍是 5 条、没有重复，`start` 变成 3。
  - `增量刷新：服务端下标后移时同样对齐`。
  - `增量刷新：本地最后一条在服务端找不到时退回只追加`。
  - `增量刷新：本地窗口的前段被别的页面并入更早的条目时，重新取最近一页`——并掉的比前插的多，
    对齐算出的窗口起点是负的。
  - `增量刷新：没有新消息时不发重取请求`——给现有那段补上请求计数断言。
  - `增量刷新：加载更早之后重取，start 与 cursor 保持一致`；`tail 条数不足时回退`。
- [x] **Step 2: 确认失败**。
- [x] **Step 3: 实现**

```js
      const from = Math.max(0, convState.cursor - overlap);
      let tailRes = null, tail = null;
      try{
        tailRes = await fetchT(`/sessions/${encodeURIComponent(id)}/messages?from=${from}&limit=500`);
        tail = await tailRes.json();
      }catch(e){ tailRes = null; }     // 超时、断网、非 JSON：拿不到就退回只追加
      if(!current()) return;
      const msgs = tail && tail.messages;
      let k = -1;                      // 本地最后一条在服务端列表里的位置，从末尾向前找
      if(tailRes && tailRes.ok && !tail.error && Array.isArray(msgs) && msgs.length >= overlap
         && tail.total >= m.total){
        const last = msgKey(convState.msgs[convState.msgs.length - 1]);
        for(k = msgs.length - 1; k >= 0 && msgKey(msgs[k]) !== last; k--){}
      }
      if(k >= 0 && from + k < convState.msgs.length - 1){
        // 本地窗口的前段被别的页面改写（并掉的比前插的多）：对齐算出的窗口起点是负的。
        // 本地已经对不上服务端，按截断处理——与上面的截断分支共用 resetToRecent
        if(!(await resetToRecent())) return;
      }else if(k >= 0){
        const len = convState.msgs.length, n = Math.min(k + 1, len);
        convState.msgs.splice(len - n, n, ...msgs.slice(k + 1 - n));
        convState.start = from + k - (len - 1);
        convState.total = tail.total; convState.cursor = tail.end; convState.size = tail.size;
      }else{
        convState.msgs.push(...m.messages);
        convState.total = m.total; convState.cursor = m.end; convState.size = m.size;
      }
```
  「放弃已加载的窗口、重取最近一页」抽成 `renderConversation` 里的 `resetToRecent`，截断分支与这里
  共用；它返回 `false`（没取到、或期间切走了会话）时直接 `return`，与原先截断分支的行为一致。

- [x] **Step 4: 跑前端测试**。
- [x] **Step 5: 提交**：`fix: 增量重取按消息身份对齐，请求被拒时退回只追加`

### Task 7: 假命令行支持排队，补上「下一条开始才登记」的用例

**Files:**
- Modify: `tests/fake_claude.py`、`tests/test_interactions.py`
- 不改产品代码。

- [x] **Step 1: 假命令行加排队模式**：环境变量 `FAKE_QUEUE=1` 时，一条消息在发 `queued` / `started` 之前先等
  `turn_busy` 清掉（上一条没有终态就不开始）；不设时行为不变。
- [x] **Step 2: 写用例**（`FAKE_QUEUE=1`）
  - `排队的下一条消息在开始执行时才登记`：A 在等审批时发 B；此刻登记表里是 A 的提示词；批准 A 后、
    B 的审批卡出现时登记表变成 B 的提示词；批准 B、两条都结束后登记表为空。
  - 证明它能拦住回归：把登记挪到入队时（进程内 monkeypatch，不改仓库）这条用例必须失败。
- [x] **Step 3: 跑** `tests.test_interactions` 全部。
- [x] **Step 4: 提交**：`test: 假命令行支持排队，补上"下一条开始才登记"的用例`

### Task 8: 补上用量模块变异测不到的用例

**Files:**
- Modify: `tests/test_scan_cache.py`、`tests/test_usage.py`（`usage_report` 的用例放它现在所在的文件）
- 不改产品代码。

- [x] 逐条补用例，每条都用进程内变异（monkeypatch，不改仓库）证明它能失败：
  1. 项目目录整个不在不算清理：`projects/` 在、其中一个项目目录不在 → 该条目不并入；目录回来后不重复计入。
  2. `pending` 的两个来源：子代理首读未完成的会话计入；子代理用量还没有桶的也计入。
  3. 子代理首读结果应用后 `cache_dirty` 为真。
  4. 带 `days` 时 `first_day` 不受范围影响；缺时间戳的 `?` 行有范围时不计、无范围时计入。
  5. 子代理转录在未封口消息之内变短：从 offset 重读，已封口的用量不丢。
  6. 跨缓存边界的消息在重算应用之前又来了超过 `USAGE_SEEN_LIMIT` 条新消息：应用后那条仍被扣回。
- [x] 跑 `tests.test_scan_cache`、`tests.test_usage` 与放了 `usage_report` 用例的文件。
- [x] 提交：`test: 补上用量归并、pending、首读落盘等变异测不到的用例`

---

## 收尾核对（主控）

- 后端全量：`PYTHONPATH=. PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m unittest discover -s tests -p 'test_*.py'`
- 前端全量：`node --test --test-timeout=60000 tests/test_frontend_controls.js`
- 真实命令行（不调模型）：`--claude-args` 非法时续跑，记录应放回。
- 真实浏览器：用量面板提示框与下拉、失败提示停留、增量刷新。
- 文档：`CLAUDE.md` 相应段落；本文件末尾的「实施说明」。

## 实施说明（2026-12-06）

执行方式：后端与前端两个子代理并行实施（Task 1–3、Task 4–6），各自只跑点名测试、按任务路径限定
提交；后端落地后再放两路只改测试的子代理（Task 7、Task 8）；主控集中测试、补一处保护、写文档。
分支 `fix/session-review`，自 `ba743e7` 开出。

最终结果：后端 517 个（原 496）、前端 224 个（原 210）全部通过。

### 与计划的偏差

- **Task 1**：写失败用例里 `patch(Hosted._write)` 原计划只包住 `resume()`，而它立刻返回 202、发送线程
  几十毫秒后才写消息，补丁早已撤掉——改成把「等 job 失败」也放进 `with`。另补三处计划外的小点：
  续跑消息在握手完成前被取消（`cancel_queued`、`interrupt()` 取消排队项）时它还不是当前回合，
  `_finish_job` 里的放回挪到 `current` 块之后，并在 `interrupt()` 加一处；领取首条消息时也记下
  `resume_job_id`，不依赖 `start()` 是否已经返回。
- **Task 2**：计划骨架里的占位值 `util.MODEL_UNKNOWN` 不存在，桶键模型沿用历史用例里的 `?`；
  按 Review Focus 2 多加一条 `projects` 值畸形的用例。
- **Task 3**：计划骨架的 `"x\n" * 300000` 只有 60 万字节，达不到 `TICK_BYTES`（1 MiB），改用 60 万行；
  另加一条半截转义序列的用例（把 `TICK_BYTES` 改小才观察得到）。
- **Task 4**：现有用例两处断言按新行为调整（切范围后改看下拉节点不重建；「重画后提示框收起」改用
  变化的数据触发）。「只换数据区」的条件是数据区还挂在页面上（签名非空），空壳之后一律整块画
  （已用变异验证重新进入会整块画）。
- **Task 5**：effort/fast 两条现有用例改用定时器桩（8 秒回落定时器会拖住测试进程）；「面板重画」
  用新桩节点顶替 `#sendst` 模拟；顺带更正 `interruptedPost` 的过时注释。
- **Task 6**（主控补充）：对齐之后窗口起点可能是负的——别的页面「加载更早」把本页窗口开头的独立结果
  并进更早的工具条目、并掉的比前插的多时，本地比服务端多出几条，「加载更早」会取错位置。
  加了保护：算出负起点就按截断处理；「放弃已加载的窗口、重取最近一页」抽成 `resetToRecent`，
  截断分支与它共用。新用例「本地窗口的前段被别的页面并入更早的条目时，重新取最近一页」。
  适用范围：窗口不长、重取的那一段覆盖到窗口开头时才查得出来；窗口前段被并入、同时前插了同样多的
  消息（条数不变），或窗口超过 20 条而变化发生在前段时查不出来，维持原状（与修复前一致），
  等下次整页刷新。
- **Task 7**：排队模式下每次权限请求换新的 `request_id`（服务按 id 去重，沿用 `req-1` 时第二条会被
  丢）；回合终态只认当前回合（重复中断时别对下一条误放行）；用例里第二条消息用 `host.send(text,
  "opus")` 发送（不带模型会被「忙时切模型」挡住）；多加一条「B 还在排队时停掉托管进程，登记表里
  留的仍是 A 那一轮」。
- **Task 8**：`pending` 的两个来源拆成两条用例；共 7 条。

### 集中核对中发现并处理的问题

1. **抽出的重取函数在失败时会让「确认已读」照常执行**：抽出 `resetToRecent` 后重取失败只是返回，
    外层继续走到 `confirmDisplayedMessages`，被既有用例「未读：…截断重取 HTTP 失败不确认」拦住。
    改成返回 `false` 时直接 `return`，与原先截断分支一致。
2. **「窗口对不上」的用例先后造错两次**：先是服务端「同样的消息」给了不同的时间戳（按身份当然对
    不上），后是场景选得不够尖（本地只有 5 条时重取的那一段覆盖整个窗口，光靠对齐也能碰巧修好
    内容）。最终用例按最终代码重新选定场景，并在去掉保护的模板副本上确认它会失败。

### 验证记录

- **红灯**：新增的后端用例放到修复前的代码（`ba743e7`）上跑，8 条与修复相关的全部失败、守护用例
  通过；前端「窗口对不上」用例在去掉保护的模板副本上失败（页面上多出已不存在的一条）。
  Task 7、Task 8 的每条新用例都用进程内变异证明过能失败。
- **真实命令行**（不调模型）：`claude.exe` 带一个不存在的启动参数，一启动就退出（code 1）；续跑
  接口返回 202，被打断的记录放回，会话仍标为被打断。
- **真实浏览器**（系统 Chrome，临时配置目录 + 假转录的隔离实例）：
  - 用量面板 5 项：数据没变时跨过 10 秒刷新不重画（下拉、数据区、`main` 都没动）、提示框一直
    显示；数据变了范围下拉没有被重建、数据区节点保留而内容更新、提示框重新锚定并显示新数字。
  - 状态行 3 项：中断失败的原因 1.5 秒后还在、面板重画后还在、约 10 秒后回落。
  - 增量刷新 6 项：对话进行中追加一问一答后是 20 条、没有重复、窗口起点与游标正确；文件截断后
    重取为 6 条；页面没有脚本错误。
- **没有重跑**会调用模型的真实冒烟（`tests/smoke_*_live.py`）：合并前在同一批功能上通过过，
  这一轮对 `hosted.py` 的改动只在续跑路径与写成功处各加了一个判断。

### 遗留

- 审查报告里其余 Low 没动（`dismiss-interrupted` 不查存活、排队消息接管当前回合的时序、重算线程
  空闲退出的竞态、`?days=N` 没有上界、锁内做磁盘操作、`usage-history.json` 损坏时静默、
  ANSI 边角、被中断横幅每轮重写、用量取数失败原因双重转义、降噪隐藏工具结果里的图片等）。
- 用量面板每 10 秒刷新仍会闪一下降低不透明度，数据没变时也会（原有）。
- 历史文件里已有的行不回改：没有 `projects` 的旧历史文件，祖先关系只对之后的批次生效。
