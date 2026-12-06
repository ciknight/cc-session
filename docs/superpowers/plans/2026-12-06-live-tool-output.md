# 托管会话的实时命令输出 实现计划（第 6 批）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 托管会话里正在执行的命令，网页实时显示它的输出末尾；顺带让托管进程稳定拿到 Bash 工具。

**Architecture:** 命令行开始执行命令时发 `system/task_started`（带 `task_id` 与 `tool_use_id`），输出实时写进
`<临时目录>/claude/<项目>/<会话>/tasks/<task_id>.output`。新模块 `tool_tasks.ToolTaskTracker` 每个托管进程
一个，跟读这些文件，以 transient 事件 `tool_output` 发累计末尾；前端把它挂到流式预览卡上（没有卡就自建），
转录里的正式工具卡到达后按 `tool_use_id` 对账移除。会话快照与详情接口带 `live_outputs` 兜底。

**Tech Stack:** Python 标准库；现有自包含 SPA。

**Spec:** `docs/superpowers/specs/2026-12-06-live-tool-output-design.md`

**已实测的命令行行为（2.1.336）：** `task_started` 帧比工具调用晚两三秒；执行期间 stdout 没有输出帧；
`task_notification` `{task_id, tool_use_id, status, output_file, duration_ms}`；后台任务另有
`task_updated`（`patch.status`），其终态不一定伴随 `task_notification`；前台命令结束后输出文件被清掉。

## Global Constraints

- 只用 Python 标准库；`config` 常量一律 `config.X` 访问。
- 锁顺序：`mon.lock` → `Hosted.ready` → `ToolTaskTracker.lock`；tracker 持锁期间不做别的锁操作，
  **emit 一律在锁外调用**。
- `tool_output` 是 transient 事件（不进 recent、不进 webhook），文本是**累计末尾**而不是增量。
- 每个任务只保留末尾 8192 字符；同一任务两次事件至少间隔 0.5 秒；同时跟踪的任务不超过 16 个。
- 代码注释与文档用中文；提交信息用中文 conventional commit，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

每条都点名固定它的用例：

1. **前台命令结束时输出文件被清掉**：不崩、不重复计数，结束事件里带着已读到的末尾——Task 1
   `test_finish_reads_the_last_lines_before_the_file_is_gone`、`test_shrunk_file_is_read_from_the_start`。
2. **多个命令并行**：各跟各的文件，互不串——Task 1 `test_parallel_tasks_are_tracked_separately`。
3. **页面在命令跑到一半时才打开**：没有流式预览卡也能显示——Task 4
   `实时输出：没有预览卡时自建卡，快照与详情兜底`。
4. **结束事件之后又来同一条事件的迟到帧**：状态与文本不回退——Task 1 `test_late_poll_does_not_revive_a_finished_task`、
   Task 4 同名用例的后半段。
5. **输出不是 UTF-8 或是二进制**：不崩——Task 1 `test_gbk_output_is_decoded`、`test_binary_output_does_not_raise`。
6. **进程退出后跟读线程一定退出**——Task 2 `test_stop_ends_the_reader_thread`。
7. **同一条工具调用先后对应两个任务**（前台转后台）：第二个任务的文本从头开始——Task 1
   `test_second_task_for_the_same_tool_call_starts_over`。

---

### Task 1: `ToolTaskTracker`（跟读输出文件）

**Files:**
- Create: `claude_sessions/tool_tasks.py`
- Test: `tests/test_tool_tasks.py`（新建）

**Interfaces:**
- Produces（Task 2、Task 5 依赖）：
  - `tasks_root() -> Path`：`<CLAUDE_CODE_TMPDIR 或系统临时目录>/claude`
  - `class ToolTaskTracker(emit, sid, tasks_root=None, interval=0.5, emit_interval=0.5, threaded=True)`
    - `emit(data)`：发一条 `tool_output` 的 data（tracker 不加 `hosted` 字段，由 Hosted 包一层）
    - `sid`：会话 id 字符串，或返回它的函数（会话 id 在 init 前后可能变）
    - `tasks_root`：`None` 表示用模块级的 `tasks_root()`
    - `threaded=False` 时不启动线程，由测试直接调 `poll()`
  - `start(task_id, tool_use_id, job_id, name="", input_data=None, description="", background=False)`
  - `finish(task_id, status="completed") -> bool`：补读一次、发 `done: True`、移除
  - `note_status(task_id, status)`：`task_updated` 用；`status` 在 `RUNNING_STATES =
    ("running", "pending", "starting", "queued")` 里就忽略，否则按 `finish` 收尾
  - `drop_job(job_id)`：这个 job 还在跟踪的任务直接丢，不发事件
  - `snapshot() -> list[dict]`：登记中任务的公开状态（同事件的字段，`done` 恒为 `False`）
  - `count() -> int`
  - `poll()`：轮询一遍（线程每 `interval` 秒调一次）
  - `stop()`：让线程退出并清掉记录；之后的 `start()` 直接忽略
  - 测试会直接改的实例属性：`threaded`、`interval`、`emit_interval`、`root`；`tasks` 是
    `task_id -> 记录`（记录含 `started_mono`，`time.monotonic()` 读数），`_thread` 是跟读线程
  - 事件与快照的字段：`{job, tool_use_id, task_id, name, input, description, background, text,
    bytes, lines, done, status}`
- 模块常量：`TAIL_CHARS = 8192`、`TICK_BYTES = 1 << 20`、`LOCATE_SECONDS = 10.0`、
  `MAX_TASKS = 16`、`RUNNING_STATES`。

- [x] **Step 1: 写失败的测试**

新建 `tests/test_tool_tasks.py`：

```python
import tempfile
import threading
import time
import unittest
from pathlib import Path

from claude_sessions import tool_tasks


class ToolTaskTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "claude"
        self.events = []
        self.tracker = tool_tasks.ToolTaskTracker(self.events.append, "sid-1",
                                                  tasks_root=self.root, emit_interval=0,
                                                  threaded=False)
        self.folder = self.root / "proj" / "sid-1" / "tasks"

    def output(self, name, data):
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / name, "ab") as stream:
            stream.write(data)

    def start(self, task_id="t-1", tool="toolu_1", **extra):
        kwargs = {"name": "Bash", "input_data": {"command": "ls"}, **extra}
        self.tracker.start(task_id, tool, "job-1", **kwargs)

    def outputs(self):
        return [event for event in self.events if event.get("tool_use_id")]

    def test_output_is_read_while_the_command_runs(self):
        self.start(background=True, description="打行")
        self.output("t-1.output", b"line 1\n")
        self.tracker.poll()
        first = self.outputs()
        self.assertEqual(len(first), 1)
        self.assertEqual((first[0]["text"], first[0]["lines"], first[0]["done"],
                          first[0]["name"], first[0]["input"], first[0]["background"],
                          first[0]["description"], first[0]["bytes"]),
                         ("line 1\n", 1, False, "Bash", {"command": "ls"}, True, "打行", 7))
        self.assertEqual(self.tracker.snapshot()[0]["text"], "line 1\n")
        self.assertEqual(self.tracker.count(), 1)
        self.output("t-1.output", b"line 2\n")
        self.tracker.poll()
        self.assertEqual(self.outputs()[-1]["text"], "line 1\nline 2\n")
        self.tracker.poll()          # 没有新内容不重复发
        self.assertEqual(len(self.outputs()), 2)

    def test_finish_reads_the_last_lines_before_the_file_is_gone(self):
        self.start()
        self.output("t-1.output", b"line 1\n")
        self.tracker.poll()
        self.output("t-1.output", b"line 2\n")       # 上次轮询之后才写出来的
        self.assertTrue(self.tracker.finish("t-1", "completed"))
        self.assertEqual([(e["text"], e["done"], e["status"]) for e in self.outputs()],
                         [("line 1\n", False, ""), ("line 1\nline 2\n", True, "completed")])
        self.assertEqual(self.tracker.snapshot(), [])
        self.assertFalse(self.tracker.finish("t-1"))         # 已经移除

    def test_file_removed_before_finish_keeps_what_was_read(self):
        self.start()
        self.output("t-1.output", b"line 1\n")
        self.tracker.poll()
        (self.folder / "t-1.output").unlink()
        self.assertTrue(self.tracker.finish("t-1", "failed"))
        self.assertEqual([(e["text"], e["done"], e["status"]) for e in self.outputs()[-1:]],
                         [("line 1\n", True, "failed")])

    def test_shrunk_file_is_read_from_the_start(self):
        self.start()
        self.output("t-1.output", b"old-1\nold-2\n")
        self.tracker.poll()
        (self.folder / "t-1.output").write_bytes(b"new\n")
        self.tracker.poll()
        last = self.outputs()[-1]
        self.assertEqual((last["text"], last["bytes"], last["lines"]), ("new\n", 4, 1))

    def test_parallel_tasks_are_tracked_separately(self):
        self.start("t-1", "toolu_1")
        self.start("t-2", "toolu_2", name="PowerShell")
        self.output("t-1.output", b"a\n")
        self.output("t-2.output", b"b\n")
        self.tracker.poll()
        by_tool = {e["tool_use_id"]: e["text"] for e in self.outputs()}
        self.assertEqual(by_tool, {"toolu_1": "a\n", "toolu_2": "b\n"})

    def test_missing_output_file_gives_up_quietly(self):
        self.start()
        self.tracker.poll()
        self.assertEqual(self.events, [])
        self.tracker.tasks["t-1"]["started_mono"] -= tool_tasks.LOCATE_SECONDS + 1
        self.tracker.poll()
        self.output("t-1.output", b"late\n")
        self.tracker.poll()
        self.assertEqual(self.events, [])           # 放弃之后就不再找
        self.assertEqual(self.tracker.count(), 1)   # 记录还在：结束时照常收尾
        self.assertTrue(self.tracker.finish("t-1"))

    def test_second_task_for_the_same_tool_call_starts_over(self):
        self.start("t-1")
        self.output("t-1.output", b"first\n")
        self.tracker.poll()
        self.tracker.finish("t-1")
        self.start("t-2")
        self.output("t-2.output", b"second\n")
        self.tracker.poll()
        self.assertEqual([(e["task_id"], e["text"]) for e in self.outputs()],
                         [("t-1", "first\n"), ("t-1", "first\n"), ("t-2", "second\n")])

    def test_tail_is_capped_and_fast_output_skips_ahead(self):
        self.start()
        self.output("t-1.output", b"x" * 5000 + b"\n")
        self.tracker.poll()
        self.output("t-1.output", b"y" * 5000 + b"\n")
        self.tracker.poll()
        last = self.outputs()[-1]
        self.assertEqual(len(last["text"]), tool_tasks.TAIL_CHARS)
        self.assertTrue(last["text"].endswith("y" * 5000 + "\n"))
        self.assertEqual(last["bytes"], 10002)
        self.output("t-1.output", b"z" * (tool_tasks.TICK_BYTES + 10))
        self.tracker.poll()          # 一次读不完：跳到末尾，只保留最后一段
        last = self.outputs()[-1]
        self.assertTrue(last["text"].endswith("z" * 10))
        self.assertEqual(len(last["text"]), tool_tasks.TAIL_CHARS)

    def test_late_poll_does_not_revive_a_finished_task(self):
        self.start()
        self.output("t-1.output", b"line\n")
        self.tracker.finish("t-1", "completed")
        self.output("t-1.output", b"more\n")
        self.tracker.poll()
        self.tracker.note_status("t-1", "running")
        self.assertEqual(len(self.outputs()), 1)
        self.assertTrue(self.outputs()[0]["done"])

    def test_task_updated_terminal_state_finishes_the_task(self):
        self.start()
        self.tracker.note_status("t-1", "running")
        self.assertEqual(self.tracker.count(), 1)
        self.tracker.note_status("t-1", "killed")
        self.assertEqual([(e["done"], e["status"]) for e in self.outputs()], [(True, "killed")])
        self.assertEqual(self.tracker.snapshot(), [])

    def test_drop_job_discards_its_tasks_without_events(self):
        self.start("t-1", "toolu_1")
        self.start("t-2", "toolu_2")
        self.tracker.start("t-3", "toolu_3", "job-2")
        self.tracker.drop_job("job-1")
        self.assertEqual([item["task_id"] for item in self.tracker.snapshot()], ["t-3"])
        self.assertEqual(self.events, [])

    def test_gbk_output_is_decoded(self):
        self.start()
        self.output("t-1.output", "中文输出\n".encode("gb18030"))
        self.tracker.poll()
        self.assertEqual(self.outputs()[-1]["text"], "中文输出\n")

    def test_utf8_split_across_reads_is_joined(self):
        self.start()
        data = "第一行\n".encode("utf-8")
        self.output("t-1.output", data[:4])          # 切在多字节字符中间
        self.tracker.poll()
        self.output("t-1.output", data[4:])
        self.tracker.poll()
        self.assertEqual(self.outputs()[-1]["text"], "第一行\n")
        self.assertNotIn("\ufffd", "".join(e["text"] for e in self.outputs()))

    def test_ansi_sequences_are_stripped(self):
        self.start()
        self.output("t-1.output", b"\x1b[32mok\x1b[0m\n")
        self.tracker.poll()
        self.assertEqual(self.outputs()[-1]["text"], "ok\n")

    def test_binary_output_does_not_raise(self):
        self.start()
        self.output("t-1.output", bytes(range(256)) * 4)
        self.tracker.poll()
        self.assertTrue(self.tracker.finish("t-1"))
        self.assertTrue(self.outputs()[-1]["done"])

    def test_emit_is_throttled_per_task(self):
        tracker = tool_tasks.ToolTaskTracker(self.events.append, "sid-1", tasks_root=self.root,
                                             emit_interval=0.5, threaded=False)
        tracker.start("t-1", "toolu_1", "job-1")
        self.output("t-1.output", b"1\n")
        tracker.poll()
        self.output("t-1.output", b"2\n")
        tracker.poll()                                # 距上次事件不足 0.5 秒
        self.assertEqual(len(self.outputs()), 1)
        tracker.finish("t-1")                         # 结束不受节流限制
        self.assertEqual(len(self.outputs()), 2)
        self.assertEqual(self.outputs()[-1]["text"], "1\n2\n")

    def test_task_limit_and_stale_dir_cache(self):
        for n in range(tool_tasks.MAX_TASKS + 2):
            self.start(f"t-{n}", f"toolu_{n}")
        self.assertEqual(self.tracker.count(), tool_tasks.MAX_TASKS)
        self.output("t-0.output", b"a\n")
        self.tracker.poll()                                # 定位一次并缓存目录
        self.assertEqual(self.outputs()[-1]["text"], "a\n")
        # 会话目录被挪走：缓存的路径不存在了，重新定位
        moved = self.root / "proj2"
        moved.mkdir()
        (self.root / "proj" / "sid-1").rename(moved / "sid-1")
        self.folder = moved / "sid-1" / "tasks"
        self.output("t-1.output", b"b\n")
        self.tracker.poll()
        self.assertEqual(self.outputs()[-1]["text"], "b\n")

    def test_tasks_root_follows_the_cli_override(self):
        with unittest.mock.patch.dict("os.environ", {"CLAUDE_CODE_TMPDIR": str(self.tmp.name)}):
            self.assertEqual(tool_tasks.tasks_root(), Path(self.tmp.name) / "claude")
        with unittest.mock.patch.dict("os.environ", {"CLAUDE_CODE_TMPDIR": ""}):
            self.assertEqual(tool_tasks.tasks_root(), Path(tempfile.gettempdir()) / "claude")

    def test_sid_may_be_a_callable(self):
        tracker = tool_tasks.ToolTaskTracker(self.events.append, lambda: "sid-9",
                                             tasks_root=self.root, emit_interval=0, threaded=False)
        tracker.start("t-1", "toolu_1", "job-1")
        self.output("t-1.output", b"x\n")       # 写在 sid-1 的目录下
        self.folder = self.root / "proj" / "sid-9" / "tasks"
        self.output("t-1.output", b"y\n")
        tracker.poll()
        self.assertEqual(self.outputs()[-1]["text"], "y\n")


if __name__ == "__main__":
    unittest.main()
```

（文件顶部加 `import unittest.mock`。`tracker.tasks` 是 `dict[task_id -> 记录]`，记录里的
`started_mono` 是 `time.monotonic()` 读数。）

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_tool_tasks`
Expected: ERROR（`No module named 'claude_sessions.tool_tasks'`）

- [x] **Step 3: 实现 `claude_sessions/tool_tasks.py`**

- `tasks_root()`；`ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")`。
- 一把 `threading.Lock` 保护 `self.tasks`、`self.tasks_dir`、`self._thread`；`poll()`、`finish()` 在锁内
  读文件与改记录，**在锁外 emit**。
- 定位：`self.tasks_dir / f"{task_id}.output"`；没有缓存目录时
  `self.root.glob(f"*/{sid}/tasks/{task_id}.output")`，命中就缓存其所在目录；
  `time.monotonic() - started_mono > LOCATE_SECONDS` 仍没找到就 `gave_up = True`。
- 读：`size < offset` 视为文件被清空，记录归零从头读；`size - offset > TICK_BYTES` 时从
  `size - TICK_BYTES` 读起（只读末尾）；解码后追加到 `text` 并裁到 `TAIL_CHARS`；
  `bytes` 累加读到的字节数，`lines` 累加换行数。
- 解码：按任务记住编码（先 `utf-8`）。一片数据严格解码失败、且该任务还没解出过文本时改用
  `gb18030` 重试；末尾是不完整的多字节字符时把剩下的字节留到下一片；其余情况用
  `errors="replace"`。
- 节流：`text` 与上次发出的不同、且距上次事件 ≥ `emit_interval` 才发；`finish()` 不节流。
  记录的 `last_emit` 初值是 `0`：第一次读到内容就发，不用先等一个间隔。
- `finish()` 的补读只增不减：文件没了或变短，就带着已经读到的末尾收尾，不清空文本。
- 线程：`threaded=True` 时第一次 `start()` 起守护线程，循环 `self._stopped.wait(interval)` 后
  `poll()`；`tasks` 空了就退出并把 `_thread` 置回 `None`（持锁判断）；`stop()` 置 `_stopped`。
- 超过 `MAX_TASKS` 时新任务不登记。

- [x] **Step 4: 运行测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_tool_tasks -v`
Expected: OK

- [x] **Step 5: 提交**

```bash
git add claude_sessions/tool_tasks.py tests/test_tool_tasks.py
git commit -m "feat: 托管命令的实时输出跟读器"
```

---

### Task 2: 托管进程与接口接入

**Files:**
- Modify: `claude_sessions/hosted.py`、`claude_sessions/http_api.py`、`claude_sessions/config.py`、
  `tests/fake_claude.py`
- Test: `tests/test_hosted_stream.py`、`tests/test_interactions.py`、`tests/test_management_api.py`

**Interfaces:**
- Consumes: Task 1 的 `ToolTaskTracker`。
- Produces（Task 4、Task 5 依赖）：
  - `config.TOOL_TASKS_ROOT = None`（`None` = 模块级 `tasks_root()`）
  - `Hosted.tool_tasks`（在 `__init__` 里建，emit 包装成
    `self._emit_session_event("tool_output", {"hosted": self.hid, **data}, transient=True)`，sid 传
    `lambda: self.session_id or self.hid`）
  - `Hosted._on_task_started(obj)`、`Hosted._on_task_update(obj)`、`Hosted.live_outputs() -> list[dict]`
    （每项带 `hosted`）
  - `Hosted.info()["live_tasks"]`
  - 会话级 SSE 快照多 `live_outputs`；`GET /sessions/<id>` 多 `live_outputs`；没有在跑的命令时是 `[]`。

- [x] **Step 1: 写失败的测试**

`tests/test_hosted_stream.py` 的 `HostedStreamTests` 里追加（它直接构造 `Hosted` 并调
`_on_stream_event`，没有进程）：

```python
    def _task_tracker(self):
        # 沿用 Hosted 自己的 tracker（emit 包装与 hosted 字段是真的），只把输出目录指到临时目录、
        # 关掉线程与节流，由测试直接 poll()
        tracker = self.host.tool_tasks
        tracker.threaded = False
        tracker.emit_interval = 0
        tracker.root = self.root / "claude"
        self.folder = tracker.root / "proj" / "sid" / "tasks"
        self.folder.mkdir(parents=True, exist_ok=True)
        return tracker

    def _tool_output_events(self):
        return [(data, transient) for kind, data, transient in self.events
                if kind == "tool_output"]

    def _output(self, data):
        with open(self.folder / "task-1.output", "ab") as stream:
            stream.write(data)

    def _bash_block(self):
        self._stream({"type": "message_start", "message": {"id": "msg-t"}})
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "tool_use", "id": "toolu_b",
                                        "name": "Bash", "input": {}}})
        self._stream({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "input_json_delta",
                                "partial_json": '{"command": "sleep 9", "description": "等一会儿"}'}})
        self._stream({"type": "content_block_stop", "index": 0})

    def test_task_started_tracks_the_tool_and_streams_its_output(self):
        self._task_tracker()
        self._bash_block()
        self.host._on_task_started({
            "subtype": "task_started", "task_id": "task-1", "tool_use_id": "toolu_b",
            "description": "等一会儿", "is_backgrounded": False, "task_type": "local_bash"})
        snapshot = self.host.live_outputs()
        self.assertEqual((len(snapshot), snapshot[0]["name"], snapshot[0]["input"]["command"],
                          snapshot[0]["job"], snapshot[0]["hosted"]),
                         (1, "Bash", "sleep 9", "job-1", self.host.hid))
        self._output(b"line 1\n")
        self.host.tool_tasks.poll()
        self._output(b"line 2\n")
        self.host._on_task_update({"subtype": "task_notification", "task_id": "task-1",
                                   "tool_use_id": "toolu_b", "status": "completed"})
        self.assertEqual([(e["text"], e["done"], e["status"]) for e, _ in self._tool_output_events()],
                         [("line 1\n", False, ""), ("line 1\nline 2\n", True, "completed")])
        self.assertTrue(all(transient for _, transient in self._tool_output_events()))
        self.assertEqual([(e["hosted"], e["tool_use_id"]) for e, _ in self._tool_output_events()],
                         [(self.host.hid, "toolu_b")] * 2)
        self.assertEqual(self.host.live_outputs(), [])

    def test_task_updated_terminal_state_ends_the_task_without_notification(self):
        self._task_tracker()
        self._bash_block()
        self.host._on_task_started({"subtype": "task_started", "task_id": "task-1",
                                    "tool_use_id": "toolu_b", "task_type": "local_bash"})
        self.host._on_task_update({"subtype": "task_updated", "task_id": "task-1",
                                   "patch": {"status": "running"}})
        self.assertEqual(len(self.host.live_outputs()), 1)
        self.host._on_task_update({"subtype": "task_updated", "task_id": "task-1",
                                   "patch": {"status": "killed"}})
        self.assertEqual([(e["done"], e["status"]) for e, _ in self._tool_output_events()],
                         [(True, "killed")])

    def test_non_shell_tasks_and_bad_frames_are_ignored(self):
        self._task_tracker()
        self.host._on_task_started({"subtype": "task_started", "task_id": "agent-1",
                                    "tool_use_id": "toolu_b", "task_type": "local_agent"})
        self.host._on_task_started({"subtype": "task_started", "tool_use_id": "toolu_b",
                                    "task_type": "local_bash"})
        self.host._on_task_update({"subtype": "task_notification", "status": "completed"})
        self.assertEqual(self.host.live_outputs(), [])
        self.assertEqual(self.events, [])

    def test_finishing_the_job_drops_its_running_tasks(self):
        self._task_tracker()
        self._bash_block()
        self.host._on_task_started({"subtype": "task_started", "task_id": "task-1",
                                    "tool_use_id": "toolu_b", "task_type": "local_bash"})
        self.host._finish_job(self.job, "completed", notify=False)
        self.assertEqual(self.host.live_outputs(), [])

    def test_stop_ends_the_reader_thread(self):
        tracker = hosted.ToolTaskTracker(lambda data: None, "sid",
                                         tasks_root=self.root / "claude", interval=0.01)
        tracker.start("t-1", "toolu_1", "job-1")
        thread = tracker._thread
        self.assertTrue(thread and thread.is_alive())
        tracker.stop()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(tracker.count(), 0)           # 进程退出了，记录随之清掉
        tracker.start("t-2", "toolu_2", "job-1")       # 停了之后不再登记，也不再起线程
        self.assertIsNone(tracker._thread)
        self.assertEqual(tracker.count(), 0)
```

（最后两行文件里已经有，不要重复。）

`tests/test_interactions.py` 的 `InteractionTests` 追加——走真实的假进程：

```python
    def test_live_tool_output_flows_for_a_hosted_turn(self):
        tasks_root = self.root / "claude-tasks"
        original = subprocess.Popen
        fake = str(Path(__file__).with_name("fake_claude.py"))

        def popen(cmd, **kwargs):
            kwargs["env"] = dict(kwargs.get("env") or {}, FAKE_TASKS_ROOT=str(tasks_root))
            return original([sys.executable, fake] + cmd[1:], **kwargs)
        self.mon.first_scan_done = True
        q = queue.Queue()
        self.mon.subscribers.append(q)
        with patch.object(config, "TOOL_TASKS_ROOT", tasks_root), \
                patch.object(hosted.subprocess, "Popen", side_effect=popen):
            code, resp = self.mon.host_session(str(self.root), None, "task-output",
                                               model="opus", approval="full")
        self.assertEqual(code, 202)
        host = self.mon.hosted[resp["hosted_id"]]
        self.hosts.append(host)
        host.tool_tasks.interval = 0.05
        self.assertTrue(self.wait_for(
            lambda: self.mon.jobs[resp["job_id"]]["status"] == "done", timeout=10))
        outputs = []
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if item["type"] == "tool_output":
                outputs.append(item["data"])
        self.assertGreaterEqual(len(outputs), 2)
        self.assertEqual([item["text"] for item in outputs if item["done"]],
                         ["line 1\nline 2\nline 3\n"])
        texts = [item["text"] for item in outputs]
        self.assertEqual(texts, sorted(texts, key=len))
        self.assertEqual((outputs[0]["name"], outputs[0]["tool_use_id"], outputs[0]["job"]),
                         ("Bash", "toolu_task", resp["job_id"]))
        self.assertEqual(host.live_outputs(), [])
        self.assertEqual(self.mon.jobs[resp["job_id"]]["result"], "task-output-done")
```

（会话 `fake-session` 已在 `setUp` 里登记，所以 `_emit_session_event` 能发到订阅者；订阅者收到的
data 多一个 `hosted` 字段。默认节流 0.5 秒下通常是两条：第一条是首次轮询读到的，最后一条带 `done`。）

`tests/test_management_api.py` 追加（假托管对象照 `test_hosted_rate_limit_and_reset_projection`
里的搭法补齐详情接口会用到的属性）：

```python
    def test_detail_and_session_snapshot_carry_live_outputs(self):
        live = [{"hosted": "h-1", "job": "job-1", "tool_use_id": "toolu_1", "task_id": "t-1",
                 "name": "Bash", "input": {"command": "ls"}, "description": "", "background": False,
                 "text": "a\n", "bytes": 2, "lines": 1, "done": False, "status": ""}]
        fake = SimpleNamespace(hid="h-1", alive=lambda: True, live_outputs=lambda: list(live))
        self.mon.hosted_by_sid["sid-1"] = fake
        self.assertEqual(json.load(self.request("/sessions/sid-1"))["live_outputs"], live)
        self.assertEqual(self.snapshot("sid-1")["live_outputs"], live)
        fake.alive = lambda: False
        self.assertEqual(json.load(self.request("/sessions/sid-1"))["live_outputs"], [])
```

（`self.snapshot(sid)` 返回快照的 `data`。）

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_hosted_stream tests.test_interactions tests.test_management_api`
Expected: 新用例 ERROR / FAIL（`ToolTaskTracker` 未接入、`live_outputs` 不存在），其余照常通过

- [x] **Step 3: `fake_claude.py`**

用户消息文本是 `task-output` 时（放在 `stream-parts` 分支后面、`slow` 分支前面）：

1. 发 `stream_event`：`message_start`（`{"id": "msg-task"}`）、`content_block_start`（index 0，
   `tool_use`，id `toolu_task`，name `Bash`，input `{}`）、`input_json_delta`
   （`{"command": "for i in 1 2 3; do echo line $i; sleep 0.3; done", "description": "每 0.3 秒打一行"}`）、
   `content_block_stop`。
2. 发 `{"type": "system", "subtype": "task_started", "task_id": "task-1", "tool_use_id": "toolu_task",
   "description": "每 0.3 秒打一行", "is_backgrounded": False, "task_type": "local_bash"}`。
3. 环境变量 `FAKE_TASKS_ROOT` 存在时：往 `<FAKE_TASKS_ROOT>/proj-hash/fake-session/tasks/task-1.output`
   依次追加 `line 1\n`、`line 2\n`、`line 3\n`（每次追加后 `time.sleep(0.3)`）。
4. 发 `{"type": "system", "subtype": "task_notification", "task_id": "task-1", "tool_use_id": "toolu_task",
   "status": "completed", "output_file": "", "duration_ms": 900}`，然后 `complete(uuid, "task-output-done")`。

- [x] **Step 4: `config.py`、`hosted.py`、`http_api.py`**

- `config.py`：`TOOL_TASKS_ROOT = None`，注释说明 `None` 表示 `<CLAUDE_CODE_TMPDIR 或系统临时目录>/claude`。
- `hosted.py`：
  - `__init__` 建 `self.tool_tasks`（见 Interfaces）。**不要在构造时起线程。**
  - stdout 分发里，原来的调试探针只保留 `task_progress` 与 `background_tasks_changed` 两种；前面加两个分支：
    `system/task_started` → `_on_task_started(obj)`；`system/task_updated`、`system/task_notification`
    → `_on_task_update(obj)`。
  - `_on_task_started`：`task_id`、`tool_use_id` 都得是非空字符串；`task_type` 缺省或等于
    `local_bash` 才跟。持 `ready` 取 `self.current` 的 job id，以及 `self.stream_blocks` 里以
    `tool_use_id` 为键的工具块：`name`，参数取 `partial_json`（解析失败或 `truncated` 时取
    `initial_input`）再过 `_tool_input_data`。然后在锁外调 `self.tool_tasks.start(...)`。
  - `_on_task_update`：`task_notification` → `finish(task_id, status 或 "completed")`；
    `task_updated` → `patch.status` 是字符串就 `note_status`。
  - `_finish_job`：`with self.ready:` 块结束后调 `self.tool_tasks.drop_job(job.get("id"))`
    （`notify=False` 的提前返回之前）。
  - 进程退出那段（状态置为 `exited` 的 `with self.ready:` 块之后）：`self.tool_tasks.stop()`。
  - `live_outputs()`：`[{"hosted": self.hid, **item} for item in self.tool_tasks.snapshot()]`。
  - `info()` 多返回 `"live_tasks": self.tool_tasks.count()`。
- `http_api.py`：详情接口在 `d["interrupted"]` 旁边加
  `d["live_outputs"] = h.live_outputs() if h and h.alive() else []`；`_snapshot(only)` 的 `data`
  多一个同值的 `live_outputs`。

- [x] **Step 5: 运行全部后端测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
Expected: OK

- [x] **Step 6: 提交**

```bash
git add claude_sessions/hosted.py claude_sessions/http_api.py claude_sessions/config.py tests/fake_claude.py tests/test_hosted_stream.py tests/test_interactions.py tests/test_management_api.py
git commit -m "feat: 托管命令开始执行时跟读输出，tool_output 事件与 live_outputs 接口"
```

---

### Task 3: 托管进程稳定拿到 Bash 工具

**Files:**
- Modify: `claude_sessions/util.py`
- Test: `tests/test_util.py`

**Interfaces:**
- Produces: `util.git_bash_from_path(env) -> str | None`；`util.child_env` 在 Windows 上补
  `CLAUDE_CODE_GIT_BASH_PATH`。

- [x] **Step 1: 写失败的测试**

`tests/test_util.py` 的 `ChildEnvTests` 追加（文件顶部加 `import os` 与 `from unittest.mock import patch`）：

```python
    def _git(self, name, folders):
        root = Path(self.temp.name) / name
        for folder in folders:
            (root / folder).mkdir(parents=True)
        return root

    def test_git_bash_is_derived_when_git_is_not_in_the_default_location(self):
        root = self._git("Git", ["cmd", "bin", "mingw64/bin"])
        (root / "cmd" / "git.exe").touch()
        (root / "mingw64" / "bin" / "git.exe").touch()
        (root / "bin" / "bash.exe").touch()
        # Git Bash 窗口里 mingw64/bin 排在 cmd 前面：命令行自己找不到 Git Bash
        path = os.pathsep.join([str(root / "mingw64" / "bin"), str(root / "cmd"), r"C:\WINDOWS\system32"])
        with patch.object(util.os, "name", "nt"):
            env = util.child_env(cwd=None, base={"PATH": path})
        self.assertEqual(Path(env["CLAUDE_CODE_GIT_BASH_PATH"]), (root / "bin" / "bash.exe").resolve())
        self.assertNotIn("CLAUDE_CODE_GIT_BASH_PATH", {"PATH": path})

    def test_git_bash_searches_every_git_on_path_and_skips_git_without_bash(self):
        naked = self._git("MinGit", ["cmd"])
        (naked / "cmd" / "git.exe").touch()
        good = self._git("Git", ["cmd", "usr/bin", "bin"])
        for folder in ("cmd", "usr/bin"):
            (good / folder / "git.exe").touch()
        (good / "bin" / "bash.exe").touch()
        path = os.pathsep.join([str(naked / "cmd"), str(good / "usr" / "bin")])
        self.assertEqual(Path(util.git_bash_from_path({"PATH": path})),
                         (good / "bin" / "bash.exe").resolve())

    def test_explicit_git_bash_and_other_platforms_are_left_alone(self):
        root = self._git("Git", ["cmd", "bin"])
        (root / "cmd" / "git.exe").touch()
        (root / "bin" / "bash.exe").touch()
        path = str(root / "cmd")
        base = {"PATH": path, "CLAUDE_CODE_GIT_BASH_PATH": r"D:\Tools\bash.exe"}
        with patch.object(util.os, "name", "nt"):
            self.assertEqual(util.child_env(cwd=None, base=base)["CLAUDE_CODE_GIT_BASH_PATH"],
                             r"D:\Tools\bash.exe")
        with patch.object(util.os, "name", "posix"):
            self.assertNotIn("CLAUDE_CODE_GIT_BASH_PATH", util.child_env(cwd=None, base={"PATH": path}))
        self.assertNotIn("CLAUDE_CODE_GIT_BASH_PATH",
                         util.child_env(cwd=None, base={"PATH": str(self.temp.name)}))
```

（`ChildEnvTests` 没有 `self.temp`：给这个类加 `setUp`/`addCleanup` 建临时目录。）

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_util`
Expected: 新用例 ERROR（`git_bash_from_path` 不存在、变量没带上）

- [x] **Step 3: 实现**

- `git_bash_from_path(env)`：按顺序遍历 `PATH`（大小写两种键都看）里含 `git.exe` 的目录，从它向上
  最多四级找 Git 根目录——含 `cmd`、`mingw64` 或 `usr` 子目录的那一级——根下有 `bin\bash.exe`
  就返回它的绝对路径；这个 git 推不出来就试下一个；都没有返回 `None`。
- `child_env`：`os.name == "nt"` 且 `env` 里没有 `CLAUDE_CODE_GIT_BASH_PATH` 时调用它，推出来就写进 `env`。

- [x] **Step 4: 运行测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_util tests.test_model_execution`
Expected: OK

- [x] **Step 5: 提交**

```bash
git add claude_sessions/util.py tests/test_util.py
git commit -m "fix: Windows 上为 claude 子进程推导 Git Bash 路径，托管会话不再悄悄少掉 Bash 工具"
```

---

### Task 4: 前端——实时输出卡片

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: Task 2 的 `tool_output` 事件（`msg.data` 字段见 Task 1 的 Interfaces，另有 `hosted`）、
  会话快照的 `msg.data.live_outputs`、详情的 `d.live_outputs`。
- Produces:
  - `const liveOutputs = new Map()`：`tool_use_id -> {tool_use_id, task_id, job, name, input, text, bytes,
    lines, done, status}`
  - `applyToolOutput(d)`、`applyLiveOutputs(list)`
  - `liveParts` 里挂着输出的工具块多一个 `output` 字段（就是 `liveOutputs` 里的那个对象）；
    没有预览卡时自建的块 id 是 `"out:" + tool_use_id`。

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('实时输出：附着到流式预览卡，累计末尾只前进，结束后保留到对账', () => {
  const b = boot();
  b.run(`applyStreamPart({id:"toolu_1",kind:"tool",phase:"done",name:"Bash",tool_use_id:"toolu_1",input:{command:"ls"},input_ok:true,job:"j1"})`);
  b.run(`applyToolOutput({hosted:"h1",job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",text:"line 1\\n",bytes:7,lines:1,done:false,status:""})`);
  let out = b.run('liveParts.get("toolu_1").output');
  assert.equal(out.text, 'line 1\n');
  assert.equal(out.done, false);
  assert.equal(out.lines, 1);
  // 更短的迟到事件不能把累计末尾回退
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"li",bytes:2,lines:0,done:false})`);
  assert.equal(b.run('liveParts.get("toolu_1").output.text'), 'line 1\n');
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"line 1\\nline 2\\n",bytes:14,lines:2,done:false})`);
  // 卡片文案与输出块
  b.run(`var sum={innerHTML:""}, body={className:"",textContent:"",scrollHeight:0,clientHeight:0,scrollTop:0};
    Object.assign(liveParts.get("toolu_1"), {summaryEl:sum, bodyEl:body});
    updateLivePartNode(liveParts.get("toolu_1"))`);
  assert.match(b.run('sum.innerHTML'), /Bash[\s\S]*ls[\s\S]*运行中[\s\S]*2 行/);
  assert.equal(b.run('body.className'), 'tool-out liveout');
  assert.equal(b.run('body.textContent'), 'line 1\nline 2\n');
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"line 1\\nline 2\\n",bytes:14,lines:2,done:true,status:"completed"})`);
  b.run('updateLivePartNode(liveParts.get("toolu_1"))');
  assert.match(b.run('sum.innerHTML'), /已结束/);
  assert.doesNotMatch(b.run('sum.innerHTML'), /运行中/);
  // 结束之后同任务的迟到事件不回退
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"line 1\\n",bytes:7,lines:1,done:false})`);
  assert.equal(b.run('liveParts.get("toolu_1").output.done'), true);
  assert.equal(b.run('liveParts.get("toolu_1").output.text'), 'line 1\nline 2\n');
  // 正式工具卡落盘后对账移除
  b.run('convState.msgs=[{role:"assistant",parts:[{type:"tool",tool_use_id:"toolu_1",name:"Bash"}]}]');
  b.run('reconcileLiveParts()');
  assert.equal(b.run('liveParts.has("toolu_1")'), false);
  assert.equal(b.run('liveOutputs.has("toolu_1")'), false);
});

test('实时输出：没有预览卡时自建卡，快照与详情兜底，结束的 job 屏蔽迟到事件', () => {
  assert.match(html, /"tool_output"/);
  const b = boot();
  // 中途打开页面：只有详情里的 live_outputs，没有 stream_part
  b.run(`applyLiveOutputs([{hosted:"h1",job:"j1",tool_use_id:"toolu_9",task_id:"t-9",name:"PowerShell",input:{command:"ping x"},text:"a\\nb\\n",bytes:4,lines:2,done:false,status:""}])`);
  const made = b.run('liveParts.get("out:toolu_9")');
  assert.equal(made.kind, 'tool');
  assert.equal(made.name, 'PowerShell');
  assert.equal(made.done, true);
  assert.equal(made.input.command, 'ping x');
  assert.equal(made.output.text, 'a\nb\n');
  // 事件到达后并到同一张卡上
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_9",task_id:"t-9",text:"a\\nb\\nc\\n",bytes:6,lines:3,done:false})`);
  assert.equal(b.run('liveParts.get("out:toolu_9").output.text'), 'a\nb\nc\n');
  assert.equal(b.run('liveParts.size'), 1);
  // 详情里已经没有它（旧的列表）：本地条目不删
  b.run('applyLiveOutputs([])');
  assert.equal(b.run('liveParts.has("out:toolu_9")'), true);
  // 同一条工具调用换了一个任务：文本从头开始
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_9",task_id:"t-10",text:"new\\n",bytes:4,lines:1,done:false})`);
  assert.equal(b.run('liveParts.get("out:toolu_9").output.text'), 'new\n');
  // 结束的 job 屏蔽迟到事件
  b.run('markJobEnded("j2")');
  b.run(`applyToolOutput({job:"j2",tool_use_id:"toolu_late",task_id:"t-l",text:"x"})`);
  assert.equal(b.run('liveParts.has("out:toolu_late")'), false);
  b.run('clearLiveStream()');
  assert.equal(b.run('liveOutputs.size'), 0);
});

test('实时输出：贴底时自动跟底，往上翻看时不打扰', () => {
  const b = boot();
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",name:"Bash",text:"1\\n",lines:1,done:false})`);
  b.run(`var body={className:"",textContent:"",scrollHeight:300,clientHeight:100,scrollTop:0};
    Object.assign(liveParts.get("out:toolu_1"), {summaryEl:{innerHTML:""}, bodyEl:body})`);
  body.scrollTop = 200;                      // 贴底
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"1\\n2\\n",lines:2,done:false});
    updateLivePartNode(liveParts.get("out:toolu_1"))`);
  assert.equal(b.run('body.scrollTop'), 300);
  body.scrollTop = 20;                       // 往上翻看
  b.run(`applyToolOutput({job:"j1",tool_use_id:"toolu_1",task_id:"t-1",text:"1\\n2\\n3\\n",lines:3,done:false});
    updateLivePartNode(liveParts.get("out:toolu_1"))`);
  assert.equal(b.run('body.scrollTop'), 20);
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 新用例 FAIL（`applyToolOutput` 未定义）

- [x] **Step 3: 实现**

- `SSE_TYPES` 加 `"tool_output"`；`handleSseMessage` 加
  `if(msg.type === "tool_output"){ if(view.session === msg.session) applyToolOutput(msg.data || {}); return; }`。
- `applySessionDetail(d)` 返回前调 `applyLiveOutputs(d.live_outputs || [])`（会话级快照也走这里）。
- `applyToolOutput(d)` 的规则：
  - `tool_use_id` 为空、或 `d.job` 已在 `endedJobs` 里：忽略。
  - 没有状态就建；`task_id` 变了（同一条工具调用换任务）就重置文本、行数、`done`。
  - `text` 是累计末尾：更长、或带着 `done` 才覆盖；`bytes`、`lines` 取较大值；`done` 只升不降；
    `done` 之后同任务的非结束事件忽略。
  - 找 `liveParts` 里 `tool_use_id` 相同的工具块；没有就按测试里的形态建一块（`done: true`，
    `input` 取事件里的）。把状态对象挂到块的 `output` 上，`renderLivePartsSoon()`。
- `applyLiveOutputs(list)`：逐项 `applyToolOutput`，不删本地条目。
- `updateLivePartNode`：工具块有 `output` 时，`body.className = "tool-out liveout"`，
  `body.textContent = out.text || (out.done ? "" : "（还没有输出）")`；状态文字：运行中
  `运行中 · N 行`（N 为 0 时不带行数），结束 `已结束`（`status` 不是 `completed` 时追加
  ` · <status>`），行数同理。写 `textContent` 前先记下输出块是否贴底
  （`scrollHeight - scrollTop - clientHeight < 24`），贴底就在写完后 `scrollTop = scrollHeight`。
  没有输出时沿用现有逻辑（参数 JSON 与"运行中"）。
- `clearLiveStream()` 同时清空 `liveOutputs`；`reconcileLiveParts()` 移除工具块时一并
  `liveOutputs.delete(block.tool_use_id)`。
- 样式：`.tool-details.live pre.liveout{max-height:min(40vh,320px);overflow:auto}`。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 提交**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 托管命令的实时输出卡片"
```

---

### Task 5: 真实命令行冒烟与文档

**Files:**
- Create: `tests/smoke_tool_output_live.py`
- Modify: `CLAUDE.md`、`claude_sessions/app.py`、`README.md`、`README.zh-CN.md`

- [x] **Step 1: 写 `tests/smoke_tool_output_live.py`**

骨架照 `tests/smoke_permission_modes_live.py`（`CLAUDE_SESSIONS_SMOKE=1` 才跑；审批偏好与回合登记放
临时目录；结束删除本次会话的转录与空项目目录）。流程与断言：

1. `mon.host_session(cwd, None, PROMPT, approval="full")`；PROMPT 让模型用 Bash 工具在前台跑
   `for i in 1 2 3 4 5 6; do echo line $i; sleep 4; done`。
2. 包一层 `host._emit_session_event`，只记 `tool_output`。
3. 等 job 结束（300 秒）。断言：`system/init` 之后 `host` 启动命令里带了或环境里有
   `CLAUDE_CODE_GIT_BASH_PATH`（`util.child_env(cwd)` 里有这个键）；至少 4 条 `tool_output`；
   文本长度单调不减；最后一条 `done` 为真且含 `line 6`；命令执行期间 `host.info()["live_tasks"] == 1`
   （在收到第一条 `tool_output` 时查）。
4. 退出码：0 通过；2 模型没有跑 Bash（job 结束却一条输出事件都没有）；1 其他失败。

- [x] **Step 2: 跑一次冒烟**

Run: `CLAUDE_SESSIONS_SMOKE=1 PYTHONPATH=. uv run python tests/smoke_tool_output_live.py`
Expected: 退出码 0

- [x] **Step 3: 更新文档**

- `CLAUDE.md`：架构的模块列表加 `tool_tasks.py`；「流式文本与思考/工具预览」里把"stream-json 没有
  工具执行输出的增量帧"改成现在的机制（`task_started` → 跟读输出文件 → `tool_output` →
  `task_notification`，快照与详情的 `live_outputs`）；「claude 进程启动」补 Git Bash 推导；
  前端一节补实时输出卡片。
- `claude_sessions/app.py` 用法、两份 README 各补一两句。

- [x] **Step 4: 提交**

```bash
git add tests/smoke_tool_output_live.py CLAUDE.md claude_sessions/app.py README.md README.zh-CN.md
git commit -m "test: 实时命令输出的真实命令行冒烟，文档同步"
```

---

## 收尾核对（主控）

- 全量后端单测与前端测试通过。
- 真实命令行冒烟（Task 5 Step 2）通过；真实浏览器：命令执行期间打开会话页能看到输出在长，
  结束后被正式工具卡替换；中途打开页面也能看到。
- 设计、计划与 `CLAUDE.md` 同步。

## 实施说明（2026-12-06）

执行方式：两个子代理并行实施（后端 Task 1–3、前端 Task 4），主控集中测试、修复、写文档。
最终结果：后端单测 496 个、前端测试 210 个全部通过；真实命令行冒烟
`tests/smoke_tool_output_live.py` 8 项核对通过；真实浏览器核对通过（页面先开着再发命令：输出从
1 行长到 5 行、预览区只有一张卡、窄屏不超出宽度；另一轮从 1 行长到 8 行，结束后正式工具卡带出
结果；命令跑到一半才打开页面也能显示）。

### 与计划的偏差

- **换编码的判据更宽**：计划是"该任务还没解出过文本时改用 gb18030"。实现成"到出错位置为止只解出过
  ASCII 才换"——否则"同一片里 UTF-8 中文后面跟一个非法字节"会被整个解成 GBK 乱码。
- **跳读对齐行首**、**半截转义序列先扣住**（计划没写）：落后太多从文件中间读起会切在多字节字符上；
  末尾不完整的 ANSI 序列要等后续字节到齐再判定。
- **目录缓存连同会话 id 失效**：`/clear` 后会话 id 变了，旧目录还在但新任务不在里面。
- **前端对账改到命令结束后才做**：`tool_use` 行在命令执行期间就已落盘，沿用"落盘即对账"会让输出卡
  在每次事件与对账之间反复重建（前端子代理用真实转录发现）。
- **`bytes` 更大也视为新的一帧**：末尾裁到 8192 字符后长度不再增长，只看长度的话超过 8 KiB 的输出
  会冻住。
- **`count()` 在结束事件送达之前仍计入该任务**：看到 `tool_output` 的调用方随后查数量，两者要对得上。
- 测试装置：管理接口测试的快照辅助函数返回的是 `data["session"]`，改用 `snapshot_data`；假托管对象
  用真实的 `Hosted`（详情接口会访问十几个属性）。

### 集中测试中发现并修掉的问题

1. **长开的页面上，命令结束后卡片停在"待结果"**（原有问题，用改动前的模板实测同样如此）：工具结果是
   事后合并进同一条消息的，而会话页的增量刷新只取游标之后的新消息。命令一跑得比轮询间隔长，那条工具
   消息第一次被拉下来时还没有结果，之后永远不会再被拉到，回合一结束卡片就成了"待结果"，要刷新页面
   才能看到结果。它让这一批的收尾很难看（实时看得到输出，结束后反而看不到结果），所以一起修了：
   同面板刷新有新消息到达时，连同它前面的 20 条一起重取、用服务端的当前版本替换本地；没有新消息时
   不发这个请求。
2. **SSE 断线期间错过结束事件时，输出卡一直显示"运行中"**（计划里"只增不删"的已知取舍，补上）：
   比本地条目更新的列表（详情请求发出、快照到达的时刻作为新鲜度下限）里连续两次没有它，就标成已结束。

### 实测到的命令行行为（Claude Code 2.1.336，本机）

- `task_started.tool_use_id` 与流式预览块、转录里 `tool_use` 的 id 是同一个。
- 模型从会话启动到发出 Bash 调用约 15–20 秒（会话启动钩子让它先调一次 Skill），第一条输出事件在
  发出消息后 22–24 秒到达，之后每 4 秒一条。
- 带上推导出的 `CLAUDE_CODE_GIT_BASH_PATH` 后，从 Git Bash 式环境启动的托管进程工具表里有 Bash
  （冒烟确认）；不带时没有 Bash 工具，模型会回"当前会话没有 Bash 工具"并正常结束回合。

### 遗留

- 同一片输出里混了多种编码时，后半段会是替换字符。
- 终端里跑的会话、子代理内部的命令不覆盖（设计里明确不做）。
- 同一条命令在页面上有两张卡：转录里的"运行中"卡（等结果）和底部的实时输出卡。没有把输出并进
  转录卡——那张卡按内容签名复用 DOM，并入要改渲染器。
- 工具调用落盘到命令开始执行的两三秒里只有转录卡的"运行中"，还没有输出卡（这时流式预览卡已被
  对账移除，输出卡靠第一条输出事件或下一次详情轮询建起来）。
- 第 5 批的回合登记表用"临时文件 + 替换"落盘，Windows 上遇到杀毒或索引的短暂占用会丢一次保存
  （子代理在测试输出里见到过）。后果是良性的：没存上的"开始"让那一轮在服务被杀后没有横幅，
  没存上的"结束"会在下次启动时被"回合已正常收尾"的规则清掉。这一批没加重试。
