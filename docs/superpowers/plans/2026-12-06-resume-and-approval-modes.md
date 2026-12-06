# 续跑与审批补档 实现计划（第 5 批）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 服务重启后能认出没跑完的托管回合并一键重新托管续跑；托管审批补上"只读规划"与"自动改文件"两档，档位随命令行实际模式同步。

**Architecture:** 托管进程开始执行一轮时把回合写进 `hosted-turns.json`，从命令行拿到终态时销掉；进程退出不销，下次启动时残留的记录经 `Monitor.interrupted_info` 投影成 `interrupted`，`POST /sessions/<id>/resume` 走已有的 `host_session(force=True)` 并发续跑提示。审批五档一一对应命令行权限模式，启动参数与 `set_permission_mode` 沿用现有通道；命令行发 `system/status` 时按映射回写档位并广播。

**Tech Stack:** Python 标准库；现有自包含 SPA。

**Spec:** `docs/superpowers/specs/2026-12-06-resume-and-approval-modes-design.md`

**已实测的命令行行为（2.1.336，本轮冒烟）：** `ExitPlanMode` 以 `can_use_tool` 到达提示工具；批准后发
`{"type":"system","subtype":"status","status":null,"permissionMode":"default"}`（带 `--permission-mode plan`
启动）或 `bypassPermissions`（不带参数、用户默认模式是它）；每次 `set_permission_mode` 成功后也会发这条
状态消息（略迟于控制响应）；`manual` 被接受并回 `default`；规划模式下模型写不了项目文件，只有
`ExitPlanMode` 与提问会到网页这一侧。

## Global Constraints

- 只用 Python 标准库；`config` 常量在使用处一律 `config.X` 访问。
- 锁顺序只能是 `mon.lock` → `Hosted.ready`（及 `mon.lock` → `sess.usage_lock`）；登记表只用自己的锁，
  不在持有它时拿别的锁。
- 档位与命令行模式的映射固定：`full → default`、`ask → default`、`auto → auto`、`plan → plan`、
  `acceptEdits → acceptEdits`；回写映射 `default → ask`、`bypassPermissions → full`，其余同名。
- 不自动续跑；不做自动续跑开关；不覆盖用户 `--claude-args` 里的 `--permission-mode`。
- 代码注释与文档用中文；提交信息用中文 conventional commit，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

每条都点名固定它的用例：

1. **续跑时会话目录已被删或不可用**：接口回 400，记录放回去、横幅还在——Task 2
   `test_resume_keeps_record_when_it_cannot_rehost`。
2. **用户手动中断的回合**：中断是命令行给的终态，记录已销，不会被报成"没跑完"——Task 2
   `test_running_turn_is_registered_and_cleared_by_terminal_state`。
3. **刚启动、转录还没被扫描到**：`resume_interrupted` 回 404 而不是崩——Task 2
   `test_resume_refuses_missing_interrupted_and_over_limit`。
4. **迟到的旧状态把刚切换的档位改回去；`default` 在询问与全部允许之间乱翻**——Task 1
   `test_status_mapping_ignores_unknown_and_stale_messages`。
5. **旧页面遇到新档位值**：下拉没有对应选项时 `select.value` 会变空串——Task 3
   `审批档位：下拉有五档；命令行改了模式时下拉跟着变`。
6. **排队中的消息**：提交时间早于上一轮的结束时间，不能因此被当成"已经跑完过"——Task 2
   `test_turn_start_time_is_when_execution_begins_not_submit_time`。

---

### Task 1: 审批五档（后端）

**Files:**
- Modify: `session_preferences.py`、`claude_sessions/hosted.py`、`claude_sessions/core.py`
- Test: `tests/test_session_preferences.py`、`tests/test_interactions.py`、`tests/test_management_api.py`、
  `tests/fake_claude.py`

**Interfaces:**
- Produces（Task 3 依赖）：
  - `APPROVAL_MODES = ("ask", "auto", "full", "plan", "acceptEdits")`
  - `hosted.CLI_PERMISSION_MODE = {"full": "default", "ask": "default", "auto": "auto", "plan": "plan",
    "acceptEdits": "acceptEdits"}`
  - `hosted.APPROVAL_OF_CLI_MODE = {"default": "ask", "bypassPermissions": "full", "auto": "auto",
    "plan": "plan", "acceptEdits": "acceptEdits"}`
  - `Hosted.owned_cli_mode`：`None` 或服务自己设过的命令行模式（取代 `added_auto_permission`）。
  - `Hosted.cli_permission_mode`：命令行最近一次上报的权限模式（`system/init` 的 `permissionMode` 与
    `system/status`），没上报过为 `None`；`info()` 多返回 `"permission_mode"`。
  - `Hosted._on_permission_status(obj) -> None`
  - SSE 事件 `hosted_approval`：`{"hosted", "approval", "previous", "permission_mode"}`

- [x] **Step 1: 写失败的测试**

`tests/test_session_preferences.py` 的 `ApprovalPreferenceTests` 追加：

```python
    def test_plan_and_accept_edits_are_valid_modes(self):
        store = prefs.ApprovalPreferences(self.path)
        self.assertEqual(prefs.APPROVAL_MODES, ("ask", "auto", "full", "plan", "acceptEdits"))
        for mode in ("plan", "acceptEdits"):
            store.set("sid-1", mode)
            self.assertEqual(prefs.ApprovalPreferences(self.path).get("sid-1"), mode)
        with self.assertRaises(ValueError) as caught:
            store.set("sid-1", "bypassPermissions")
        self.assertIn("plan / acceptEdits", str(caught.exception))
```

`tests/test_management_api.py` 追加：

```python
    def test_approval_names_all_five_modes_when_rejecting(self):
        code, resp = self.mon.set_approval("sid-1", "bypass")
        self.assertEqual((code, resp["error"]), (400, "approval 必须是 ask / auto / full / plan / acceptEdits"))
        code, resp = self.mon.host_session(str(self.project), None, "hi", approval="bypass")
        self.assertEqual(code, 400)
        self.assertIn("plan / acceptEdits", resp["error"])
```

`tests/fake_claude.py`：解析 `--permission-mode <x>` 存进 `cli_mode`（默认 `"default"`）；`init` 帧带
`"permissionMode": cli_mode`；控制请求 `set_permission_mode` 记下 `request["mode"]`、响应
`{"mode": <mode>}`，**响应之后**再发一帧
`{"type": "system", "subtype": "status", "status": None, "permissionMode": <mode>}`；文本以 `status:`
开头时发一帧同样格式的状态消息再正常完成；文本是 `plan` 且被批准时，在回 `decision:allow` 之前发一帧
`permissionMode: "default"` 的状态消息（复现真实命令行）。

`tests/test_interactions.py`：`test_auto_switch_from_ask_sets_and_clears_flag` 里的
`host.added_auto_permission` 改为 `host.owned_cli_mode`（断言值分别是 `"auto"` 与 `None`）。追加：

```python
    def test_spawn_flag_and_reported_mode_for_each_approval(self):
        for approval, cli in (("plan", "plan"), ("acceptEdits", "acceptEdits"),
                             ("ask", "default"), ("full", "default")):
            host, job = self.start_host("first", approval=approval)
            self.assertTrue(self.wait_for(lambda h=host: h.cli_permission_mode == cli), approval)
            self.assertEqual(host.owned_cli_mode, cli if cli != "default" else None)
            self.assertEqual(host.info()["permission_mode"], cli)
            self.assertTrue(self.wait_for(lambda j=job: self.mon.jobs[j]["status"] == "done"))
            host.stop(kill=True)
            self.assertTrue(self.wait_for(lambda h=host: h.proc.poll() is not None))

    def test_switch_to_plan_and_accept_edits_then_back(self):
        host, job = self.start_host("first", approval="ask")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        calls = []
        host._control = lambda subtype, **params: calls.append((subtype, params))
        host.set_approval("plan")
        self.assertEqual((host.approval, host.owned_cli_mode), ("plan", "plan"))
        host.set_approval("acceptEdits")
        self.assertEqual(host.owned_cli_mode, "acceptEdits")
        host.set_approval("full")        # 命令行模式是服务自己设的：切回 default
        self.assertIsNone(host.owned_cli_mode)
        host.set_approval("ask")         # 没设过：不发
        self.assertEqual(host.approval, "ask")
        self.assertEqual(calls, [("set_permission_mode", {"mode": "plan"}),
                                 ("set_permission_mode", {"mode": "acceptEdits"}),
                                 ("set_permission_mode", {"mode": "default"})])

    def test_plan_approval_resyncs_approval_from_cli_status(self):
        host, job = self.start_host("plan", approval="plan")
        self.assertTrue(self.wait_for(lambda: self.mon.pending_interactions("fake-session")))
        events = []
        self.mon.emit = lambda sess, kind, data, transient=False: events.append((kind, data))
        pending = self.mon.pending_interactions("fake-session")[0]
        self.assertEqual(pending["kind"], "plan")
        code, _ = self.mon.respond_interaction(pending["id"], {"behavior": "allow"})
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: host.approval == "ask"))
        self.assertIsNone(host.owned_cli_mode)
        self.assertEqual(self.mon.approvals.get("fake-session"), "ask")
        self.assertEqual([d for k, d in events if k == "hosted_approval"],
                         [{"hosted": host.hid, "approval": "ask", "previous": "plan",
                           "permission_mode": "default"}])
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))

    def test_status_mapping_ignores_unknown_and_stale_messages(self):
        host, job = self.start_host("first", approval="plan")
        self.assertTrue(self.wait_for(lambda: host.cli_permission_mode == "plan"))
        host._control = lambda subtype, **params: None
        host._on_permission_status({"permissionMode": "bypassPermissions"})
        self.assertEqual(host.approval, "full")
        host._on_permission_status({"permissionMode": "acceptEdits"})
        self.assertEqual(host.approval, "acceptEdits")
        host._on_permission_status({"permissionMode": "dontAsk"})
        host._on_permission_status({"permissionMode": None})
        self.assertEqual(host.approval, "acceptEdits")
        host._on_permission_status({"permissionMode": "default"})        # 命令行确实换了模式
        self.assertEqual(host.approval, "ask")
        host.approval = "full"
        host._on_permission_status({"permissionMode": "default"})        # 询问与全部允许都对应 default
        self.assertEqual(host.approval, "full", "default 不在询问与全部允许之间翻转")
        host.set_approval("plan")
        host._on_permission_status({"permissionMode": "acceptEdits"})     # 迟到的旧状态
        self.assertEqual(host.approval, "plan")
        self.assertEqual(host.owned_cli_mode, "plan")

    def test_switching_back_restores_the_mode_the_user_launched_with(self):
        self.mon.claude_args = ["--permission-mode", "acceptEdits"]
        host, job = self.start_host("first", approval="full")
        self.assertIsNone(host.owned_cli_mode)
        calls = []
        host._control = lambda subtype, **params: calls.append((subtype, params))
        host.set_approval("plan")
        host.set_approval("full")
        self.assertEqual(calls, [("set_permission_mode", {"mode": "plan"}),
                                 ("set_permission_mode", {"mode": "acceptEdits"})])
```

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_preferences tests.test_management_api tests.test_interactions -v`
Expected: 新用例 FAIL / ERROR（`APPROVAL_MODES` 不含新档位、`cli_permission_mode` 不存在），其余照常通过

- [x] **Step 3: 常量与文案**

- `session_preferences.py`：`APPROVAL_MODES` 加上 `"plan"`、`"acceptEdits"`；`ApprovalPreferences._validate`
  的文案改成 `"审批模式必须是 ask / auto / full / plan / acceptEdits"`。
- `core.py`：`Monitor.set_approval` 与 `_host_session_locked` 的 400 文案改成
  `"approval 必须是 ask / auto / full / plan / acceptEdits"`。

- [x] **Step 4: `Hosted` 的启动参数、在线切换与档位同步**

- `__init__`：`self.owned_cli_mode = None`、`self.cli_permission_mode = None`、
  `self._status_grace_until = 0.0`；删掉 `added_auto_permission`。
- `start()`：把只针对 auto 的那段换成——档位对应的命令行模式不是 `default` 且用户的 `claude_args` 没有
  `--permission-mode` 时追加 `--permission-mode <模式>` 并记 `owned_cli_mode`。
- `set_approval(mode)`：目标是 `default` 时，只有 `owned_cli_mode` 非空才发
  `set_permission_mode`——值取用户 `--claude-args` 里给的 `--permission-mode`（`util._arg_index`），
  没给才是 `default`——并把它清空；否则发对应模式并记 `owned_cli_mode`。发了控制请求就把
  `_status_grace_until` 设为当前时间 + 0.5 秒。最后 `self.approval = mode`。
- stdout 分发：`system/status` 交给 `_on_permission_status`；`system/init` 里的 `permissionMode`
  只记进 `cli_permission_mode`（启动时的初始模式不回写档位：那是用户设置的默认模式，不是变化）。
- `_on_permission_status(obj)` 的算法（签名与测试定不出来）：

```python
    def _on_permission_status(self, obj):
        """命令行上报权限模式变化（system/status）：把档位同步成命令行实际生效的那一档。"""
        mode = obj.get("permissionMode")
        if not isinstance(mode, str):
            return
        self.cli_permission_mode = mode
        approval = APPROVAL_OF_CLI_MODE.get(mode)
        if approval is None or approval == self.approval:
            return
        if time.time() < self._status_grace_until:
            return          # 服务自己刚切换过，这是迟到的旧状态
        if mode == "default" and self.approval in ("ask", "full"):
            return          # 询问与全部允许都对应 default，区别只在服务是否自动放行：保留用户的选择
        previous, self.approval = self.approval, approval
        if self.owned_cli_mode is not None and self.owned_cli_mode != mode:
            self.owned_cli_mode = None      # 命令行自己离开了服务设的模式（如批准计划后退出规划）
        try:
            self.mon.approvals.set(self.session_id, approval)
        except ValueError:
            pass
        self._emit_session_event("hosted_approval", {
            "hosted": self.hid, "approval": approval, "previous": previous,
            "permission_mode": mode})
```

- `info()` 多返回 `"permission_mode": self.cli_permission_mode`。

- [x] **Step 5: 运行全部后端测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
Expected: OK

- [x] **Step 6: 提交**

```bash
git add session_preferences.py claude_sessions/hosted.py claude_sessions/core.py tests/test_session_preferences.py tests/test_interactions.py tests/test_management_api.py tests/fake_claude.py
git commit -m "feat: 托管审批补上只读规划与自动改文件，档位随命令行同步"
```

---

### Task 2: 在跑回合的登记与"被打断"（后端）

**Files:**
- Create: `claude_sessions/turn_ledger.py`
- Modify: `claude_sessions/hosted.py`、`claude_sessions/core.py`、`claude_sessions/http_api.py`
- Test: `tests/test_turn_ledger.py`（新建）、`tests/test_interactions.py`、`tests/test_management_api.py`

**Interfaces:**
- Consumes: Task 1（`Hosted.approval` 可能是新档位）。
- Produces（Task 3 依赖）：
  - `class TurnLedger(path)`：`begin(sid, info)`、`finish(sid) -> bool`、`discard(sid) -> bool`、
    `get(sid) -> dict | None`、`all() -> dict`、属性 `error`（读不了或写不了时的说明，正常为 `None`）。
    记录：`{"cwd", "started_at", "prompt"（≤200 字）, "approval", "effort", "model", "hosted_id"}`；
    文件 `{"version": 1, "turns": {会话 id: 记录}}`。
  - `Monitor.turn_ledger`、`Monitor.resume_attempts`、`Monitor.RESUME_PROMPT`、
    `Monitor.interrupted_info(sess) -> dict | None`、`Monitor.resume_interrupted(sid) -> (code, resp)`、
    `Monitor.dismiss_interrupted(sid) -> (code, resp)`。
  - `Hosted._register_turn_locked(job)`（调用者持有 `ready`）、`Hosted._finish_turn(job)`。
  - 列表、详情、SSE 快照的会话多一个 `interrupted`：
    `null` 或 `{"started_at", "prompt", "approval", "effort", "model"}`。
  - `POST /sessions/<id>/resume`、`POST /sessions/<id>/dismiss-interrupted`。

- [x] **Step 1: 写失败的测试**

新建 `tests/test_turn_ledger.py`：

```python
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions import turn_ledger


def record(cwd="/w", started_at=1.0, prompt="跑到一半", approval="full", effort=None, model=None,
           hosted_id="h-1"):
    return {"cwd": cwd, "started_at": started_at, "prompt": prompt, "approval": approval,
            "effort": effort, "model": model, "hosted_id": hosted_id}


class TurnLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "claude-sessions" / "hosted-turns.json"

    def test_begin_persists_and_finish_removes(self):
        book = turn_ledger.TurnLedger(self.path)
        self.assertEqual((book.all(), book.error), ({}, None))
        book.begin("sid-1", record())
        book.begin("sid-2", record(prompt="另一条"))
        self.assertEqual(turn_ledger.TurnLedger(self.path).get("sid-1")["prompt"], "跑到一半")
        self.assertTrue(book.finish("sid-1"))
        self.assertFalse(book.finish("sid-1"))
        self.assertEqual(list(turn_ledger.TurnLedger(self.path).all()), ["sid-2"])
        self.assertTrue(book.discard("sid-2"))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"version": 1, "turns": {}})

    def test_begin_trims_prompt_and_overwrites_same_session(self):
        book = turn_ledger.TurnLedger(self.path)
        book.begin("sid-1", record(prompt="x" * 500, effort="high"))
        self.assertEqual((len(book.get("sid-1")["prompt"]), book.get("sid-1")["effort"]), (200, "high"))
        book.begin("sid-1", record(cwd="/w2", started_at=2.0, prompt="again", hosted_id="h-2"))
        self.assertEqual((book.get("sid-1")["cwd"], book.get("sid-1")["started_at"],
                          book.get("sid-1")["hosted_id"]), ("/w2", 2.0, "h-2"))

    def test_load_keeps_good_records_only(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 1, "turns": {
            "sid-1": record(), "bad": "x", "sid-2": dict(record(), started_at="soon"),
            "sid-3": dict(record(), cwd="")}}), encoding="utf-8")
        book = turn_ledger.TurnLedger(self.path)
        self.assertEqual(list(book.all()), ["sid-1"])
        self.path.write_text("{broken", encoding="utf-8")
        broken = turn_ledger.TurnLedger(self.path)
        self.assertEqual((broken.all(), bool(broken.error)), ({}, True))

    def test_write_failure_keeps_memory_and_reports(self):
        book = turn_ledger.TurnLedger(self.path)
        book.begin("sid-1", record())
        saved = self.path.read_text(encoding="utf-8")
        with patch.object(turn_ledger.os, "replace", side_effect=OSError("disk full")):
            book.begin("sid-2", record())
        self.assertEqual(book.get("sid-2")["prompt"], "跑到一半")
        self.assertIn("disk full", book.error)
        self.assertEqual(self.path.read_text(encoding="utf-8"), saved)


if __name__ == "__main__":
    unittest.main()
```

`tests/test_interactions.py` 追加（顶部加 `from claude_sessions import config, hosted, util`）：

```python
    def test_running_turn_is_registered_and_cleared_by_terminal_state(self):
        host, job = self.start_host("interrupt-me")
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        rec = self.mon.turn_ledger.get("fake-session")
        self.assertEqual((rec["prompt"], rec["approval"], rec["cwd"]), ("interrupt-me", "ask", str(self.root)))
        code, _ = self.mon.interrupt_session("fake-session")
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "cancelled"))
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session") is None))

    def test_turn_start_time_is_when_execution_begins_not_submit_time(self):
        host, job = self.start_host("first")
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] == "done"))
        with host.ready:
            host._register_turn_locked({"text": "queued", "started_at": util.now_ts() - 1000})
        rec = self.mon.turn_ledger.get("fake-session")
        self.assertEqual(rec["prompt"], "queued")
        self.assertGreater(rec["started_at"], util.now_ts() - 60)

    def test_turn_cut_by_exit_stays_registered_and_is_reported_interrupted(self):
        host, job = self.start_host("interrupt-me")
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        host.stop(kill=True)
        self.assertTrue(self.wait_for(lambda: self.mon.jobs[job]["status"] in ("failed", "cancelled")))
        self.assertIsNotNone(self.mon.turn_ledger.get("fake-session"))
        again = monitor.Monitor(600, permission_timeout=0.3)
        sess = monitor.Session("fake-session", self.root / "fake.jsonl")
        info = again.interrupted_info(sess)
        self.assertEqual((info["prompt"], info["approval"]), ("interrupt-me", "ask"))
        sess.last_turn_end_ts = info["started_at"] + 1      # 中断之后又正常跑完过回合
        self.assertIsNone(again.interrupted_info(sess))
        self.assertIsNone(again.turn_ledger.get("fake-session"))

    def test_resume_rehosts_with_saved_settings_and_sends_prompt(self):
        self.mon.preferences.set("fake-session", "opus")
        self.mon.efforts.set("fake-session", "high")
        self.mon.turn_ledger.begin("fake-session", dict(self._record(), started_at=util.now_ts() - 60))
        code, resp = self.mon.resume_interrupted("fake-session")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertIn("没有跑完", self.mon.jobs[resp["job_id"]]["text"])
        self.assertEqual((host.approval, host.effort, host.selected_model), ("ask", "high", "opus"))
        self.assertTrue(self.wait_for(lambda j=resp["job_id"]: self.mon.jobs[j]["status"] == "done"))
        self.assertIsNone(self.mon.turn_ledger.get("fake-session"))
        self.assertEqual(self.mon.resume_interrupted("fake-session")[0], 409)

    def _record(self, cwd=None):
        return {"cwd": cwd or str(self.root), "started_at": util.now_ts(), "prompt": "old work",
                "approval": "ask", "effort": None, "model": None, "hosted_id": "h-dead"}

    def test_resume_refuses_missing_interrupted_and_over_limit(self):
        self.assertEqual(self.mon.resume_interrupted("sid-none")[0], 404)
        self.assertEqual(self.mon.resume_interrupted("fake-session")[0], 409)
        self.mon.turn_ledger.begin("fake-session", self._record())
        now = util.now_ts()
        self.mon.resume_attempts["fake-session"] = [now - 400, now - 500]
        code, resp = self.mon.resume_interrupted("fake-session")
        self.assertEqual(code, 202)                # 只统计最近 5 分钟：旧的两次不算
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        self.assertTrue(self.wait_for(lambda: self.mon.turn_ledger.get("fake-session")))
        host.stop(kill=True)                        # 又被打断一次
        self.assertTrue(self.wait_for(lambda: host.proc.poll() is not None))
        self.mon.turn_ledger.begin("fake-session", self._record())
        self.mon.resume_attempts["fake-session"] = [now - 1, now - 2, now - 3]
        self.assertEqual(self.mon.resume_interrupted("fake-session")[0], 429)
        self.assertIsNotNone(self.mon.turn_ledger.get("fake-session"), "被限流时记录不动")
        self.assertEqual(self.mon.dismiss_interrupted("fake-session"), (200, {"ok": True}))
        self.assertEqual(self.mon.dismiss_interrupted("fake-session")[0], 409)

    def test_resume_keeps_record_when_it_cannot_rehost(self):
        gone = self.root / "gone"
        self.mon.turn_ledger.begin("fake-session", self._record(gone))
        code, resp = self.mon.resume_interrupted("fake-session")
        self.assertEqual(code, 400)
        self.assertEqual(self.mon.turn_ledger.get("fake-session")["cwd"], str(gone))
        self.assertEqual(len(self.mon.resume_attempts["fake-session"]), 1)
```

`tests/test_management_api.py` 追加：

```python
    def test_interrupted_is_projected_and_endpoints_route(self):
        self.assertIsNone(json.load(self.request("/sessions"))[0].get("interrupted"))
        self.mon.turn_ledger.begin("sid-1", {
            "cwd": str(self.project), "started_at": 1.0, "prompt": "半截活", "approval": "full",
            "effort": None, "model": None, "hosted_id": "h-dead"})
        item = next(s for s in json.load(self.request("/sessions")) if s["id"] == "sid-1")
        self.assertEqual(item["interrupted"]["prompt"], "半截活")
        detail = json.load(self.request("/sessions/sid-1"))
        self.assertEqual(detail["interrupted"]["prompt"], "半截活")
        self.assertEqual(json.load(self.request("/sessions/sid-1/dismiss-interrupted", data={})), {"ok": True})
        self.assertIsNone(self.mon.turn_ledger.get("sid-1"))
        with self.assertRaises(HTTPError) as error:
            self.request("/sessions/sid-1/resume", data={})
        self.assertEqual(error.exception.code, 409)
```

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_turn_ledger tests.test_interactions tests.test_management_api -v`
Expected: 新用例 ERROR（`turn_ledger` 模块、`turn_ledger` 属性、接口不存在）

- [x] **Step 3: `claude_sessions/turn_ledger.py`**

`TurnLedger` 用一把 `threading.Lock` 保护内存字典；每次 `begin` / `finish` / `discard` 后原子落盘
（`tempfile.mkstemp` + `os.replace`，同目录）。`_load` 只收 `cwd` 为非空字符串、`started_at` 为数字、
`prompt` 与 `approval` 为字符串的记录，`effort` / `model` / `hosted_id` 不是字符串的记 `None`；
文件不存在当空，读不了或解析不了把说明写进 `error`。`_save` 失败只把说明写进 `error` 并打印一行
`[hosted] 托管回合登记保存失败: <e>`，内存照常更新。`prompt` 截到 200 字。

- [x] **Step 4: `Hosted` 的两处登记与两处销掉**

- `Hosted._register_turn_locked(job)`（调用者持有 `ready`）：
  `job["_turn_sid"] = self.session_id`，然后
  `self.mon.turn_ledger.begin(self.session_id, {"cwd": self.cwd, "started_at": util.now_ts(),
  "prompt": job.get("text") or "", "approval": self.approval, "effort": self.effort,
  "model": self.process_model, "hosted_id": self.hid})`。
  `started_at` 必须是**开始执行的时刻**而不是提交时间：排队中的消息在上一轮结束前就提交了，
  用提交时间会让"上一轮正常结束"被误判成"中断之后又跑完过回合"。
  在 `_run` 里领取任务、`self.current = job` 之后，以及 `_on_lifecycle` 里
  "上一轮已结束，CLI 开始处理队列里的下一条" 设置 `self.current = job` 之后各调一次。
- `Hosted._finish_turn(job)`：`sid = job.pop("_turn_sid", None)`，有就
  `self.mon.turn_ledger.finish(sid)`。只在两处调用：`_run` 里写入失败、把当前任务标为 failed 的
  `if self.current is job:` 块，和 `_on_lifecycle` 的终态处理里 `if self.current is job:` 块。
  **进程退出那段与 `_run` 收尾里 `control_failed` 清空 `self.current` 的地方不调**——回合就是在那里被切断的。

- [x] **Step 5: `Monitor` 的登记表、投影与两个动作**

- `__init__`：`self.turn_ledger = TurnLedger(config.CLAUDE_DIR / "claude-sessions" / "hosted-turns.json")`、
  `self.resume_attempts = {}`；表非空时打印 `[hosted] 上次运行有 N 个托管回合没跑完`。
- `RESUME_PROMPT`（模块常量）与 `RESUME_WINDOW_SECONDS = 300`、`RESUME_MAX_ATTEMPTS = 3`。
- `interrupted_info`、`resume_interrupted`、`dismiss_interrupted` 的算法：

```python
    def interrupted_info(self, sess):
        """这个会话有没有"没跑完的托管回合"；已经不算数的记录顺手销掉。"""
        rec = self.turn_ledger.get(sess.id)
        if not rec:
            return None
        hosted = self.hosted_by_sid.get(sess.id)
        if (hosted and hosted.alive()) or (sess.last_turn_end_ts or 0) >= rec["started_at"]:
            self.turn_ledger.discard(sess.id)
            return None
        return {"started_at": rec["started_at"], "prompt": rec["prompt"], "approval": rec["approval"],
                "effort": rec["effort"], "model": rec["model"]}

    def resume_interrupted(self, sid):
        """重新托管并发续跑提示；按会话保存的模型、审批档、思考档来。"""
        with self.lock:
            sess = self.by_sid(sid)
            if not sess:
                return 404, {"error": "session not found"}
            if not self.interrupted_info(sess):
                return 409, {"error": "该会话没有被中断的托管回合"}
            now = util.now_ts()
            recent = [t for t in self.resume_attempts.get(sid, []) if now - t < RESUME_WINDOW_SECONDS]
            if len(recent) >= RESUME_MAX_ATTEMPTS:
                return 429, {"error": "5 分钟内最多续跑 3 次，稍后再试"}
            rec = self.turn_ledger.get(sid)
            self.resume_attempts[sid] = recent + [now]
            self.turn_ledger.discard(sid)      # 先销掉：新进程一开始执行就会登记新的回合
        code, resp = self.host_session(rec["cwd"], sid, RESUME_PROMPT, force=True)
        if code != 202:
            self.turn_ledger.begin(sid, rec)   # 没续上（目录没了、启动失败…）：记录放回去，横幅还在
        return code, resp

    def dismiss_interrupted(self, sid):
        if self.turn_ledger.discard(sid):
            return 200, {"ok": True}
        return 409, {"error": "该会话没有被中断的托管回合"}
```

（`RESUME_PROMPT` 与 `RESUME_WINDOW_SECONDS = 300`、`RESUME_MAX_ATTEMPTS = 3` 是 `core.py` 的模块常量；
提示词原文见设计文档，写成一行中文，标点与设计文档一致。）

- `http_api.py`：`/sessions` 与 SSE 快照在已有的 `with mon.lock:` 块里各算一次
  `{s.id: info for s in mon.unique_sessions(include_subagents) if (info := mon.interrupted_info(s))}`，
  再给每条会话写 `interrupted`；详情接口在 `d["interactions"]` 旁边加
  `d["interrupted"] = mon.interrupted_info(s)`。`do_POST` 在 `interrupt` 路由旁边加
  `/sessions/<id>/resume` 与 `/sessions/<id>/dismiss-interrupted`（不读请求体）。

- [x] **Step 6: 运行全部后端测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
Expected: OK

- [x] **Step 7: 提交**

```bash
git add claude_sessions/turn_ledger.py claude_sessions/hosted.py claude_sessions/core.py claude_sessions/http_api.py tests/test_turn_ledger.py tests/test_interactions.py tests/test_management_api.py
git commit -m "feat: 没跑完的托管回合留档，重启后可一键重新托管续跑"
```

---

### Task 3: 前端——下拉五档、档位同步、被中断标记与横幅

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: Task 1 的 `hosted_approval` 事件；Task 2 的 `interrupted` 字段与两个接口。
- Produces:
  - `const APPROVAL_LABEL = {auto: "自动", ask: "询问", plan: "只读规划", acceptEdits: "自动改文件", full: "全部允许"}`
  - `renderInterrupted(d) -> None`：把横幅写进会话头的 `#interruptedbox`（`#interactions` 之前），
    `d.interrupted` 为空时清空。在调用 `renderInteractions(d.interactions || [])` 的两处各调一次。
  - `async function resumeInterrupted(id) -> None`（请求 `/resume`，成功后清横幅并在状态行提示
    "已重新托管并发送续跑提示"，失败把原因写进状态行）与
    `async function dismissInterrupted(id) -> None`。
  - `handleSseMessage` 处理 `hosted_approval`。

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('审批档位：下拉有五档；命令行改了模式时下拉跟着变', async () => {
  assert.match(html, /<option value="plan">只读规划<\/option>\s*<option value="acceptEdits">自动改文件<\/option>/);
  const b = boot();
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('view={project:"/p",session:"sid",new:false}');
  b.node('approvalsel').value = 'plan';
  b.run('onGlobalSse({data: JSON.stringify({type:"hosted_approval",seq:50,session:"sid",' +
    'data:{approval:"ask",previous:"plan",permission_mode:"default"}})})');
  assert.equal(b.node('approvalsel').value, 'ask');
  assert.match(b.node('sendst').textContent, /只读规划.*询问/, '状态行说明档位怎么变的');
  b.node('approvalsel').value = 'ask';
  b.run('onGlobalSse({data: JSON.stringify({type:"hosted_approval",seq:51,session:"other",' +
    'data:{approval:"full",previous:"ask",permission_mode:"default"}})})');
  assert.equal(b.node('approvalsel').value, 'ask', '别的会话的事件不动当前下拉');
  b.run('onGlobalSse({data: JSON.stringify({type:"hosted_approval",seq:52,session:"sid",' +
    'data:{approval:"dontAsk",previous:"ask",permission_mode:"dontAsk"}})})');
  assert.equal(b.node('approvalsel').value, 'ask', '不认识的档位不把下拉清空');
});

test('续跑：被中断的会话卡片有标记，会话头有横幅、续跑与忽略', async () => {
  const calls = [];
  const interrupted = {started_at:1730000000, prompt:'跑到一半的活', approval:'full', effort:null, model:'opus'};
  const b = boot(async (url, opts={}) => {
    calls.push([url, opts.method]);
    if(url === '/sessions') return response([{id:'sid',title:'半截活',project:'/p',cwd:'/p',state:'idle',tokens:{},interrupted}]);
    if(url.startsWith('/sessions/sid/messages')) return response({messages:[],total:0,end:0,size:0});
    if(url.endsWith('/jobs')) return response({session:'sid',running:[],queued:[],recent:[]});
    if(url === '/sessions/sid') return response({id:'sid',cwd:'/p',state:'idle',tokens:{},tool_uses:{},subagents:[],tasks:[],interrupted});
    if(url === '/sessions/sid/resume') return {ok:true, status:202, json:async () => ({hosted_id:'h-1', job_id:'j-9'})};
    if(url === '/sessions/sid/dismiss-interrupted') return response({ok:true});
    return response({});
  });
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({project:"/p",session:null,new:false})');
  await flush();
  assert.match(b.node('sessioncards').innerHTML, /chip interrupted[^>]*>被中断</);
  b.run('view={project:"/p",session:"sid",new:false}; renderConversation("sid",true)');
  await flush();
  const banner = b.node('interruptedbox').innerHTML;
  assert.match(banner, /没跑完/);
  assert.match(banner, /跑到一半的活/);
  assert.match(banner, /id="resumebtn"/);
  assert.match(banner, /id="dismissintbtn"/);
  b.node('resumebtn').click();
  await flush();
  assert.ok(calls.some(c => c[0] === '/sessions/sid/resume' && c[1] === 'POST'));
  assert.match(b.node('sendst').textContent, /已重新托管/);
  assert.equal(b.node('interruptedbox').innerHTML, '', '续跑后横幅消失');
  b.run(`renderInterrupted({id:"sid",interrupted:${JSON.stringify(interrupted)}})`);
  b.node('dismissintbtn').click();
  await flush();
  assert.ok(calls.some(c => c[0] === '/sessions/sid/dismiss-interrupted' && c[1] === 'POST'));
  assert.equal(b.node('interruptedbox').innerHTML, '');
  b.run('renderInterrupted({id:"sid",interrupted:null})');
  assert.equal(b.node('interruptedbox').innerHTML, '', '没有被打断的回合时不显示横幅');
  assert.match(html, /<div id="interruptedbox"><\/div>\s*<div id="interactions"><\/div>/);
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 新用例 FAIL（下拉没有新选项、`renderInterrupted` 未定义）

- [x] **Step 3: 实现**

- `composerHtml` 的审批下拉：自动、询问、只读规划、自动改文件、全部允许（`full` 仍默认选中）。
- `APPROVAL_LABEL` 放在 `composerHtml` 之前；`handleSseMessage` 里加：

```js
  if(msg.type === "hosted_approval" && view.session === msg.session){
    const d = msg.data || {};
    const sel = document.getElementById("approvalsel");
    if(sel && APPROVAL_LABEL[d.approval]) sel.value = d.approval;
    flashSendSt(msg.session, "命令行已切换权限模式：" + (APPROVAL_LABEL[d.previous] || "?") + " → " +
      (APPROVAL_LABEL[d.approval] || d.approval));
  }
```

- 会话头模板在 `<div id="interactions"></div>` 之前加 `<div id="interruptedbox"></div>`；两处
  `renderInteractions(d.interactions || [])` 之后各调 `renderInterrupted(d)`。
- `renderInterrupted(d)`：

```js
function renderInterrupted(d){
  const el = document.getElementById("interruptedbox");
  if(!el) return;
  const info = d && d.interrupted;
  if(!info){ el.innerHTML = ""; return; }
  el.innerHTML = `<div class="inter-card interrupted-card">
    <div class="inter-head"><span class="inter-kind">回合没跑完</span>
      <span class="mut">${esc(new Date(info.started_at * 1000).toLocaleString())}</span></div>
    <div>上次托管在服务退出时被打断，当时在做：${esc(info.prompt || "")}</div>
    <div class="inter-actions">
      <button class="ibtn primary" id="resumebtn">重新托管并续跑</button>
      <button class="back" id="dismissintbtn">忽略</button>
    </div></div>`;
  const id = d.id;
  document.getElementById("resumebtn").onclick = () => resumeInterrupted(id);
  document.getElementById("dismissintbtn").onclick = () => dismissInterrupted(id);
}
```

- `resumeInterrupted(id)`：`POST /sessions/<id>/resume`；`r.ok` 时把 `d.interrupted` 清掉重画横幅
  （从 `convState.detail` 上删掉 `interrupted` 再 `renderInterrupted(convState.detail)`）并
  `flashSendSt(id, "已重新托管并发送续跑提示")`；否则把 `j.error || ("HTTP " + r.status)` 写进 `#sendst`。
  `dismissInterrupted(id)`：`POST /sessions/<id>/dismiss-interrupted`，成功后同样清横幅。
- 会话卡：在"待审批"chip 之后加
  `${s.interrupted ? '<span class="chip interrupted" title="上次托管的回合在服务退出时被打断，可一键续跑">被中断</span>' : ""}`。
- 样式：`.chip.interrupted{border-color:#d97706;color:#d97706}`；
  `.interrupted-card{border-color:#d97706}`。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 提交**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 审批下拉五档与档位同步，被打断的会话标被中断并可一键续跑"
```

---

### Task 4: 真实命令行冒烟与文档

**Files:**
- Create: `tests/smoke_permission_modes_live.py`
- Modify: `CLAUDE.md`

- [x] **Step 1: 写 `tests/smoke_permission_modes_live.py`**

骨架照 `tests/smoke_permission_live.py`（环境变量 `CLAUDE_SESSIONS_SMOKE=1` 才跑；临时目录当 cwd；
结束删除本次会话的转录）。流程与断言：

1. `mon.host_session(cwd, None, PLAN_PROMPT, approval="plan")` → 等 `kind == "plan"` 的交互（150 秒）→
   `host.cli_permission_mode == "plan"` → 回 `allow` → 等 job 完成 →
   `host.approval in ("ask", "full")`（命令行回到它的常规模式：`default` 对应询问、`bypassPermissions`
   对应全部允许）→ 期间收到过 `hosted_approval` 事件。
2. `mon.set_approval(sid, "acceptEdits")` → 200，`host.approval == "acceptEdits"`；发 `EDIT_PROMPT` → 完成。
3. `mon.set_approval(sid, "ask")` → 200。

`PLAN_PROMPT`：`You are in plan mode. First present a plan by calling ExitPlanMode and wait for approval; do not
create any file before it is approved. The plan: create a file named hello.txt containing the single word hi.
After the plan is approved, create the file with the Write tool and reply with exactly DONE.`
`EDIT_PROMPT`：`Create a file named notes.md containing the single word hello using the Write tool, then reply
with exactly DONE.`

- [x] **Step 2: 跑一次冒烟**

Run: `CLAUDE_SESSIONS_SMOKE=1 PYTHONPATH=. uv run python tests/smoke_permission_modes_live.py`
Expected: 退出码 0；日志里能看到 `cli_permission_mode` 从 `plan` 变成 `default` 或 `bypassPermissions`。

- [x] **Step 3: 更新 `CLAUDE.md`**

- 「关键设计决策」的**托管审批**条目：改成五档（自动 / 询问 / 全部允许 / 只读规划 / 自动改文件），写明
  档位与命令行模式的对应、启动参数与在线切换的规则、`system/status` 回写档位并广播 `hosted_approval`。
- 同一节加一条**没跑完的托管回合**：`hosted-turns.json` 的登记与销掉时机、启动时残留即"被打断"、
  失效条件、`POST /sessions/<id>/resume` 与 `/dismiss-interrupted`、续跑提示与限流。
- HTTP 层一节补两个接口；`claude_sessions/` 的模块列表加 `turn_ledger.py`。
- 前端一节补：审批下拉五档、被中断标记与横幅。

- [x] **Step 4: 提交**

```bash
git add tests/smoke_permission_modes_live.py CLAUDE.md
git commit -m "test: 只读规划与自动改文件的真实命令行冒烟，文档同步"
```

---

## 收尾核对（主控）

- 全量后端单测与前端测试通过。
- 隔离演练：托管一个长回合的会话 → 硬杀服务 → 重启后 `/sessions` 带 `interrupted`、页面有横幅 →
  `resume` 接口重新托管并发提示 → 标记消失。
- 真实命令行冒烟（Task 4 Step 2）通过；真实浏览器核对横幅、按钮与下拉五档。
- 设计、计划与 `CLAUDE.md` 同步。

## 实施说明（2026-12-06）

执行方式：两个子代理并行实施（后端 Task 1–2、前端 Task 3），主控集中测试、修复、写文档。
最终结果：后端单测 466 个、前端测试 204 个全部通过；真实命令行冒烟
`tests/smoke_permission_modes_live.py` 16 项核对通过；真实浏览器核对 35 项通过。

隔离演练用的是真实命令行（自己的状态放在临时目录，不保存扫描缓存，只增量读演练会话的转录），
最终代码上两条路径各走了一遍：

- **只硬杀服务进程**：托管的命令行成了残留进程，把正在跑的 45 秒命令做完、写下最后一句回复
  （+39 秒）才退出。重启后会话不标"被打断"，记录自动清掉。
- **服务与命令行一起杀**（相当于关窗口）：重启后会话标"被中断"，浏览器里有横幅；点「重新托管并
  续跑」后横幅消失、状态行提示保持显示，模型先查那条命令是否还在运行，确认没跑完后重跑并完成。

### 与计划的偏差

- **续跑用的审批档**：计划里没传。实现成"会话保存过的优先；没保存过就沿用被打断那一轮实际在用的，
  并绑定成偏好"——回落成默认的全部允许等于悄悄放宽权限。
- **销掉登记的位置**：计划点名 `_on_lifecycle` 的终态块，实际代码里那块在 `_finish_job` 中，
  放在那里（写入失败的收尾也走它：用户主动中断，合理）。另外在 `_on_init` 里补了登记键迁移：
  首轮在 init 之前就按预生成的会话 id 登记了，id 与命令行实际分配的不一致时改到真实 id 下。
- **`fake_claude.py` 按 UTF-8 读 stdin**：原样命令下按 GBK 解码，中文续跑提示成乱码。
- **前端**：`SSE_TYPES` 要加 `hosted_approval`（计划没提，不加真实页面的 EventSource 收不到）；
  请求进行中两个按钮禁用、失败原因写进横幅；深色模式下标记与横幅沿用待审批的琥珀色。
- `TurnLedger` 额外接受 `PathLike` 的 cwd；详情接口补了设计要求的 `permission_mode`。

### 集中测试中发现并修掉的问题

1. **正在执行的回合被列表轮询销掉**（出自我计划里的算法，单测没拦住）：托管进程活着时
   `interrupted_info` 把记录当作失效销掉，而列表与快照每次轮询都会调用它。只要开着网页，登记就是
   空的，服务随后被杀也不会有横幅。改成进程活着只返回 `None`、不动记录，补了回归用例。
2. **"中断之后又跑完过回合"在托管会话上永远不成立**：这台机器的命令行在托管（SDK）模式下不写
   `turn_duration`，回合结束只有助手的 `stop_reason=end_turn`，而计划只认前者的时间戳。
   新增 `Session.last_end_turn_ts`（随扫描缓存落盘），两个时间取较新的。
3. **服务被硬杀后托管进程不会立刻死**：实测它把正在跑的工具做完、写下最后一句回复才退出
   （45 秒的命令：+41 秒出结果，+50 秒退出）。这段时间里点续跑会起第二个进程。加了一条：
   还有命令行进程开着这个会话（`sess.cli_live`，托管进程也登记在 `~/.claude/sessions/`）时不算被打断。
4. **两个 POST 路由放在 JSON 内容类型校验之前**：续跑会拉起进程，应该和其他执行类写接口一样
   过两道校验。挪到校验之后，前端请求带 JSON 头。
5. **状态行的瞬时提示看不到**（既有问题）：每秒的例行刷新会立刻冲掉"已重新托管并发送续跑提示"
   "审批模式已更新"。例行刷新在提示显示期间让路，发送状态与图片错误优先。
6. **新建时选的审批档没存成偏好**（既有问题，本批补档后影响变大）：详情下拉显示默认值，进程
   退出后重新托管会悄悄回到全部允许。init 后把显式给的非默认档绑定成偏好。
7. **转录被清理后登记永久残留**：每轮扫描清掉认不出归属的记录（刚登记的、进程还活着的先留着）。

### 实测到的命令行行为（Claude Code 2.1.336，本机）

- 带不带 `--permission-mode plan` 启动，批准计划后命令行回到的模式不同：前者 `default`
  （档位变"询问"），后者 `bypassPermissions`（档位变"全部允许"，因为用户的默认模式是它）。
- 模型收到续跑提示后会先核对：回合其实已经跑完时它直接说明"没有剩余步骤，也没有重新运行命令"；
  命令确实被打断时它先查那条命令是否还在运行，再重跑。
- 新建的托管冒烟会话里，模型有时会回"当前会话没有 Bash 工具"并直接结束回合（服务这边显示这一轮
  done，看不出任务其实没做）；用户自己的托管会话大量使用 Bash，原因没查清。演练需要长命令时直接
  让它用 PowerShell。
- 规划模式下命令行会把计划写进 `~/.claude/plans/`，冒烟脚本结束时删掉自己产生的那一份。

### 遗留

- 托管进程收到命令行终态帧之前就开始下一条排队消息的话，新回合不会登记（取决于命令行的帧顺序，
  单测里证实不了）；后果只是那一轮没有横幅。
- 用户在网页上主动"立即终止"托管的回合，记录会留着，下次启动仍标"被打断"，点"忽略"即可。
- `tests/smoke_permission_live.py`（旧冒烟）清理时不摘空的项目目录，本批没动它。
