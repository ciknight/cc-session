# 重新加载会话（reload sessions）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 增加“重新加载会话”动作：按磁盘现状登记新路径、强制清理已不在原路径的会话，并用 SSE 通知看板刷新，同时避免用量重复计数与历史事件回放。

**Architecture:** HTTP 接口只排队并唤醒扫描线程；扫描线程在下一轮 `scan_once` 开头做一次“只登记/stat”的对账，再强制清理旧条目并广播 `sessions_reloaded`。正文解析仍沿用现有 `_scan_path` 的每文件 4 MiB / 100k 行额度分批完成。用量归档统一在 `usage_history.archive_dead_usage` 里按 SID 去重，普通清理、启动归档和重载共用同一规则。

**Tech Stack:** Python 标准库（`threading`、`pathlib`、`json`）；现有 Jinja2 模板与原生前端脚本；`unittest` 与 `node --test`。

**Spec:** `docs/superpowers/specs/2026-12-14-reload-sessions-design.md`

## Global Constraints

- 不新增第三方依赖，不改 `pyproject.toml` 之外的依赖配置。
- 锁序只能是 `history_lock → mon.lock`；读写 `usage-history.json` 时不得持有 `mon.lock`；解析与磁盘 I/O 不占 `mon.lock`。
- 重载不修改任何转录文件；只改内存注册表与 `scan-cache.json`。
- `sessions_reloaded` 是 transient 事件：只发给 SSE，不进 `sess.recent`，不投 webhook。
- 启动期的历史回放静音行为保持不变；新增静音只覆盖“文件早于服务启动”与重载登记的新/换代会话。
- 所有新增用户可见文字、日志、注释与文档使用中文。
- 工作区当前有未提交的脱敏分支改动（`git status` 已显示）。**执行本计划时不要自行 commit，也不要用 `git add <整文件>` 提交**；每个任务结束只做验证，最终由用户确认提交范围。若用户明确要求提交，只用 `git add -p` 选择本任务的 hunk，并在提交信息中说明脱敏改动未包含。
- 执行中的设计偏差要回写到本计划文件，不要只留在对话里。
- 单元测试：`PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`；前端测试：`node --test tests/test_frontend_controls.js`。
- 并行实施建议（文件零重叠）：Worker A 负责 Task 1–3（`usage_history.py`、`core.py` 与对应测试）；Worker B 负责 Task 4（`http_api.py`、`app.py`、HTTP 测试）；Worker C 负责 Task 5（`templates/index.html`、前端测试）。Task 6 在所有 worker 完成后集中执行。Task 3 的移动用量测试依赖 Task 1，同一 worker 内按顺序执行即可。

## Review Focus

以下输入/失败模式在 spec 中没有逐条测试，但最可能在生产中出问题；每条都必须在对应任务里落一个测试。

1. 项目目录存在但暂时不可读（`PermissionError` 等 `OSError`）：重载必须保留会话，不得当作删除。
2. 登记遍历后、正文回填前文件被追加：只静默登记时已有的内容，新增行必须正常发事件。
3. `ensure_subagent` 并发扫描子代理文件时重载清理注册表：不得崩溃、不得重复登记、不得删除文件仍在的会话。
4. 用量历史文件只读/损坏导致归档失败：重载返回 `partial`，保留相关条目，不丢数据。
5. 连续点击重载且扫描正在解析大文件：当前文件解析完后中断本轮遍历，下一轮对账；事件与统计不重复、不串轮。

---

## Shared Interfaces

这些签名/名称在多个任务之间共用，后续任务只按这里的定义引用。

```python
class Monitor:
    reload_pending: bool                      # 归 self.lock

    def request_reload(self) -> tuple[int, dict]:
        """安排重载；返回 (HTTP 状态码, 响应体)。"""

    def _reload_queued(self) -> bool:
        """是否已有可执行的重载请求（first_scan_done 之后才算）。"""

    def _reload_reconcile(self, paths: list[Path]) -> dict:
        """登记全部路径、强制清理并广播事件。
        返回 {"added": int, "removed": int, "kept": int,
              "partial": bool, "total": int}。"""

    def _force_retire(self, present: set[str],
                      allow_archive: bool = True) -> tuple[int, int, bool]:
        """返回 (removed, kept, partial)。allow_archive=False 时保留全部
        待清理条目（登记遍历不完整时保守跳过），kept 为候选数。"""

    def _scan_path(self, path: Path, sid: str, parent_id: str | None,
                   is_subagent: bool, register_only: bool = False) -> bool:
        """返回是否新登记了路径（register_only 时只登记不解析）。"""

    @staticmethod
    def _path_ids(path: Path) -> tuple[str, str | None, bool]:
        """返回 (sid, parent_id, is_subagent)。"""

    @staticmethod
    def _birth_ns(stat) -> int | None:
        """文件创建时间（纳秒）；平台不可靠时返回 None。"""

def _path_sid(key: str) -> str:
    """从转录路径还原 session id；子代理路径还原为 <parent>::agent-<suffix>。"""
```

事件：`monitor.emit(None, "sessions_reloaded", stats, transient=True)`，`stats` 为上面的字典。
HTTP：`POST /sessions/reload` → 202 `{"queued": true, "pending": bool}`；503 / 403 / 415 见 Task 4。
前端：header 按钮 `#reloadbtn`；`SSE_TYPES` 增加 `"sessions_reloaded"`。

---

### Task 1: 用量归档按 SID 去重

**Files:**
- Modify: `claude_sessions/usage_history.py`
- Test: `tests/test_usage_recovery.py`

**Interfaces:**
- Consumes: `Monitor.sessions`（`str(Path)` → `Session`）、`Session.is_subagent`、`Session.last_event_ts`、`dead[key]["session"]` 里缓存的 `cwd` / `last_event_ts`。
- Produces: 模块级 `_path_sid(key: str) -> str`；`archive_dead_usage(mon, dead)` 行为变化（签名不变）；`reconcile_online(mon) -> bool`（清理“历史已归档但 SID 在其它路径在线”的旧条目）。

- [ ] **Step 1: 写失败测试**

在 `tests/test_usage_recovery.py` 增加四个用例，放在现有 `UsageRecoveryTests` 内：

```python
def test_dead_path_skipped_when_sid_is_online_elsewhere(self):
    # 同一 SID 已在新路径在线：旧路径不归档
    mon = monitor.Monitor(600)
    live = monitor.Session("s", self.root / "projects" / "new" / "s.jsonl")
    live.cwd = str(self.root / "workspace")
    live.last_event_ts = 20
    mon.sessions[str(live.path)] = live
    dead = {str(self.path): {
        "session": {"cwd": live.cwd, "last_event_ts": 10,
                    "usage_buckets": [["2026-10-01|m", 1, 2, 3, 4, 1]]},
        "offset": 10, "tail_sha256": "x",
    }}
    self.assertTrue(mon._archive_dead_usage(dead))
    if self.history.exists():
        history = json.loads(self.history.read_text(encoding="utf-8"))
        self.assertNotIn(str(self.path), history["merged"])
        self.assertNotIn(str(self.path), history["files"])
    self.assertEqual(mon.usage_report()["projects"], [])

def test_only_newest_dead_copy_per_sid_is_archived(self):
    # 同一 SID 的两份死转录：只归档 last_event_ts 较新的那份
    mon = monitor.Monitor(600)
    old = str(self.path)
    newer = str(self.root / "projects" / "other" / "s.jsonl")
    dead = {
        old: {"session": {"cwd": str(self.root / "a"), "last_event_ts": 1,
                          "usage_buckets": [["2026-10-01|m", 1, 0, 0, 0, 1]]},
              "offset": 1, "tail_sha256": "a"},
        newer: {"session": {"cwd": str(self.root / "b"), "last_event_ts": 9,
                            "usage_buckets": [["2026-10-02|m", 5, 0, 0, 0, 1]]},
                "offset": 2, "tail_sha256": "b"},
    }
    self.assertTrue(mon._archive_dead_usage(dead))
    history = json.loads(self.history.read_text(encoding="utf-8"))
    self.assertEqual(set(history["files"]), {newer})
    self.assertEqual(mon.usage_report()["projects"][0]["input"], 5)

def test_same_path_reappearing_is_not_archived(self):
    self.path.write_bytes(b"")            # 文件已回到原路径
    mon = monitor.Monitor(600)
    back = monitor.Session("s", self.path)
    back.cwd = str(self.root / "workspace")
    mon.sessions[str(self.path)] = back
    dead = {str(self.path): {
        "session": {"cwd": back.cwd, "usage_buckets": [["2026-10-01|m", 1, 0, 0, 0, 1]]},
        "offset": 0, "tail_sha256": "",
    }}
    self.assertTrue(mon._archive_dead_usage(dead))
    history_path = self.history
    merged = json.loads(history_path.read_text(encoding="utf-8"))["merged"] if history_path.exists() else []
    self.assertNotIn(str(self.path), merged)

def test_reconcile_online_removes_stale_archived_sid(self):
    # 先按“文件已清理”归档旧路径，再让同一 SID 在新路径在线；
    # 重载/启动的 reconcile 必须把旧归档行扣掉。
    mon = monitor.Monitor(600)
    dead = {str(self.path): {
        "session": {"cwd": str(self.root / "old"), "last_event_ts": 1,
                    "usage_buckets": [["2026-10-01|m", 7, 2, 0, 0, 1]]},
        "offset": 1, "tail_sha256": "a",
    }}
    self.assertTrue(mon._archive_dead_usage(dead))
    live = monitor.Session("s", self.root / "projects" / "new" / "s.jsonl")
    live.cwd = str(self.root / "new")
    mon.sessions[str(live.path)] = live
    from claude_sessions import usage_history
    self.assertTrue(usage_history.reconcile_online(mon))
    history = json.loads(self.history.read_text(encoding="utf-8"))
    self.assertEqual(history["files"], {})
    self.assertNotIn(str(self.path), history["merged"])
    self.assertEqual(mon.usage_report()["projects"], [])
```

- [ ] **Step 2: 运行测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage_recovery.UsageRecoveryTests.test_dead_path_skipped_when_sid_is_online_elsewhere -v`

Expected: FAIL（当前会归档旧路径，或 `_path_sid` 不存在）。

- [ ] **Step 3: 实现**

在 `usage_history.py` 增加：

```python
def _path_sid(key):
    path = Path(key)
    if path.parent.name == "subagents":
        stem = path.stem
        suffix = stem[6:] if stem.startswith("agent-") else stem
        return f"{path.parent.parent.name}::agent-{suffix}"
    return path.stem
```

在 `archive_dead_usage` 开头、读取历史之后，构造在线集合。**必须排除 `dead`
里的 key**，否则待清理会话会把自己算成“在线”：

```python
dead_keys = set(dead)
with mon.lock:
    online_paths = {str(s.path) for s in mon.sessions.values()
                    if not s.is_subagent and str(s.path) not in dead_keys}
    online_sids = {}
    for s in mon.sessions.values():
        if not s.is_subagent and str(s.path) not in dead_keys:
            online_sids.setdefault(s.id, set()).add(str(s.path))
```

主转录循环里先过滤：

- `Path(key).exists()` 或 `key in online_paths`（同路径已恢复）→ 跳过，不写
  `merged/files`；
- `_path_sid(key) in online_sids`（其它路径在线）→ 跳过；
- 其余主转录按 `_path_sid(key)` 分组，每组只取 `dead[key]["session"]` 里
  `last_event_ts` 最大的一条（相同则取路径字符串最大）进入归档；其余跳过。
- 归档某个 SID 的新条目时，若 `files` 里已有同一 SID 的**其它路径**，先用
  `_subtract` 扣掉并删除它们，再写入新条目；同一 SID 在历史里始终最多一条。
  同一路径仍走现有的“替换旧贡献”逻辑。
- 子代理路径保持现有行为：`merged.add(key)` 后 `continue`，不产生行。

跳过的条目不要加入 `merged`；调用方成功后会把整个 `dead` 从缓存里移除，这是期望行为。

再加一个 `reconcile_online(mon) -> bool`：读取历史（`history` 带 `error` 时直接返回
False，不覆盖原文件），在 `mon.lock` 内建立在线 SID → 路径映射；遍历
`history["files"]` 里主转录的路径，若其 `_path_sid` 在线且不在该 SID 的在线路径
集合里，就用 `_subtract` 扣掉它的行并删除 `files` / `merged` 条目。有变化时按现有
`_save` 原子写回，失败返回 False；无变化返回 True。它与 `archive_dead_usage` 共用
“排除待处理 key”的在线判定规则，只是这里没有 `dead`，需要排除的是正在检查的那条
历史路径本身。

- [ ] **Step 4: 运行测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage_recovery -v`

Expected: 全部 PASS（含原有替换、写保护、旧缓存迁移用例）。

- [ ] **Step 5: 回归检查**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage_recovery tests.test_scan_cache -v`

Expected: PASS。不要提交（见 Global Constraints）。

---

### Task 2: 只登记遍历与历史静默

**Files:**
- Modify: `claude_sessions/core.py`
- Test: `tests/test_reload_sessions.py`（新建）

**Interfaces:**
- Consumes: 现有 `_scan_path_locked`、`_restore_or_new`、`_read_tail`、`sess.replay_until`、`sess.secret_replay_until`。
- Produces: `Monitor._path_ids`、`Monitor._birth_ns`、`_scan_path(..., register_only=False) -> bool`；正常发现路径也按创建时间静音历史。

- [ ] **Step 1: 写失败测试**

新建 `tests/test_reload_sessions.py`，先放以下两个用例（后续任务继续往这个文件加）：

```python
import json
import os
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions import config, core


class ReloadSessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.mon = core.Monitor(600)
        self.mon.usage_recount_inline = True
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.events = queue.Queue()
        self.mon.subscribers.append(self.events)
        self.mon.scan_thread = threading.current_thread()   # request_reload 的存活校验

    def write(self, path, text="hello", epoch="2026-01-01T00:00:00Z"):
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"type": "user", "cwd": str(self.root / "workspace"),
               "timestamp": epoch, "message": {"role": "user", "content": text}}
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        return path

    def write_usage(self, path, values, mid="m1"):
        row = {"type": "assistant", "cwd": str(self.root / "workspace"),
               "timestamp": "2026-01-01T00:00:01Z",
               "message": {"id": mid, "model": "m", "content": [],
                           "usage": {"input_tokens": values[0],
                                     "output_tokens": values[1],
                                     "cache_read_input_tokens": 0,
                                     "cache_creation_input_tokens": 0}}}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def test_register_only_registers_without_parsing(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        created = self.mon._scan_path(path, "s", None, False, register_only=True)
        self.assertTrue(created)
        sess = self.mon.sessions[str(path)]
        self.assertEqual(sess.offset, 0)
        self.assertEqual(sess.buf, b"")
        self.assertTrue(sess.backfilling)
        self.assertEqual(sess.replay_until, path.stat().st_size)
        self.assertIsNone(sess.title)
        self.mon.scan_once()
        self.assertGreater(self.mon.sessions[str(path)].offset, 0)
        self.assertEqual(self.mon.sessions[str(path)].first_user, "hello")

    def test_history_predating_service_is_silent_on_normal_discovery(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        with patch.object(core.Monitor, "_birth_ns", staticmethod(lambda stat: 0)):
            self.mon.scan_once()
        types = []
        while not self.events.empty():
            types.append(self.events.get_nowait()["type"])
        self.assertNotIn("user_message", types)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "type": "user", "cwd": str(self.root / "workspace"),
                "timestamp": "2026-01-02T00:00:00Z",
                "message": {"role": "user", "content": "live"}}) + "\n")
        self.mon.scan_once()
        types = []
        while not self.events.empty():
            types.append(self.events.get_nowait()["type"])
        self.assertIn("user_message", types)

    def test_register_only_then_append_emits_only_new_line(self):
        path = self.write(self.projects / "p" / "s.jsonl")
        self.mon.first_scan_done = True
        self.mon._scan_path(path, "s", None, False, register_only=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "type": "user", "cwd": str(self.root / "workspace"),
                "timestamp": "2026-01-02T00:00:00Z",
                "message": {"role": "user", "content": "after"}}) + "\n")
        self.mon.scan_once()
        user_events = []
        while not self.events.empty():
            event = self.events.get_nowait()
            if event["type"] == "user_message":
                user_events.append(event)
        self.assertEqual(len(user_events), 1)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_sessions -v`

Expected: FAIL（`register_only` 参数与 `_birth_ns` 不存在；历史行会发事件）。

- [ ] **Step 3: 实现**

1. 增加静态方法：

```python
@staticmethod
def _birth_ns(stat):
    born = getattr(stat, "st_birthtime_ns", None)
    if born is None and os.name == "nt":
        born = stat.st_ctime_ns
    return born

@staticmethod
def _path_ids(path):
    if path.parent.name == "subagents":
        parent_id = path.parent.parent.name
        stem = path.stem
        suffix = stem[6:] if stem.startswith("agent-") else stem
        return f"{parent_id}::agent-{suffix}", parent_id, True
    return path.stem, None, False
```

把 `scan_once` 与 `scan_subagents_once` 里重复的 sid/parent 推导替换为 `_path_ids`。

2. `_scan_path` / `_scan_path_locked` 增加 `register_only=False` 参数并返回
   `created: bool`。原有提前 `return`（stat 失败、尾部校验失败、读取失败）一律改为
   `return False`；完整解析结束后同样返回 `created`。`_scan_path_locked` 在完成登记
   （`self.sessions[key] = sess`、`file_stamp`、`backfilling`、
   `session_discovered`、用量重算登记）后：

```python
if register_only:
    return created
```

再继续现有的读取/解析。`created` 取登记前 `self.sessions.get(key) is None`。

3. 历史静默条件（复用现有 `born` 计算）：

```python
born = self._birth_ns(stat)          # 必须移到 replay_until 条件之前
if (not self.first_scan_done or rewritten or is_subagent
        or key in self.scan_cache_entries
        or register_only
        or (born is not None and born < self.secret_started_ns)):
    sess.replay_until = size
```

`register_only` 只在本轮对账调用时生效，保证重载登记的新/换代会话首次回填静默；
`born` 条件让普通轮询发现“服务启动前就存在”的移动文件时也不会回放。原有
`secret_replay_until` 继续使用同一个 `born`，不要重复 stat。

- [ ] **Step 4: 运行测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_sessions -v`

Expected: PASS。

- [ ] **Step 5: 回归检查**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache tests.test_secret_monitor tests.test_liveness -v`

Expected: PASS。不要提交。

---

### Task 3: 重载请求、强制清理与事件

**Files:**
- Modify: `claude_sessions/core.py`
- Modify: `tests/test_reload_sessions.py`

**Interfaces:**
- Consumes: Task 2 的 `_scan_path(..., register_only=True)`、`_path_ids`；Task 1 的归档去重。
- Produces: `Monitor.reload_pending`、`request_reload()`、`_reload_reconcile(paths)`、`_force_retire(present, allow_archive=True)`；事件 `sessions_reloaded`。

- [ ] **Step 1: 写失败测试**

在 `tests/test_reload_sessions.py` 继续添加（同一类内）：

```python
def test_request_reload_waits_for_first_scan_and_wakes(self):
    self.mon.scan_thread = threading.current_thread()
    self.mon.first_scan_done = False
    code, body = self.mon.request_reload()
    self.assertEqual((code, body), (202, {"queued": True, "pending": False}))
    self.assertTrue(self.mon.reload_pending)
    self.assertTrue(self.mon.maintenance_wakeup.is_set())
    code, body = self.mon.request_reload()
    self.assertEqual(body, {"queued": True, "pending": True})
    self.mon.scan_once()                     # 首扫未完成：只消费 pending，不对账
    self.assertTrue(self.mon.reload_pending)
    self.assertTrue(self.events.empty())
    self.mon.first_scan_done = True
    self.mon.scan_once()
    event = self.events.get_nowait()
    self.assertEqual(event["type"], "sessions_reloaded")
    self.assertIn("removed", event["data"])

def test_reload_move_does_not_archive_or_double_count(self):
    old = self.write(self.projects / "old" / "s.jsonl")
    self.write_usage(old, (7, 2))
    self.mon.scan_once()
    self.mon.first_scan_done = True
    new = self.projects / "new" / "s.jsonl"
    new.parent.mkdir(parents=True)
    old.replace(new)
    self.mon.request_reload()
    self.mon.scan_once()
    self.assertNotIn(str(old), self.mon.sessions)
    self.assertIn(str(new), self.mon.sessions)
    history = self.root / "claude-sessions" / "usage-history.json"
    if history.exists():
        self.assertNotIn(str(old), json.loads(history.read_text())["merged"])
    report = self.mon.usage_report()
    self.assertEqual(sum(row["input"] for row in report["projects"]), 7)

def test_force_retire_keeps_running_session_then_removes_it(self):
    from types import SimpleNamespace
    path = self.write(self.projects / "p" / "s.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    sess = self.mon.sessions[str(path)]
    path.unlink()
    for guard in ("busy", "cli", "hosted"):
        if guard == "busy":
            self.mon.busy.add(sess.id)
        elif guard == "cli":
            sess.cli_live = True
        else:
            self.mon.hosted_by_sid[sess.id] = SimpleNamespace(alive=lambda: True)
        self.mon.request_reload()
        self.mon.scan_once()
        self.assertIn(str(path), self.mon.sessions)
        if guard == "busy":
            self.mon.busy.discard(sess.id)
        elif guard == "cli":
            sess.cli_live = False
        else:
            self.mon.hosted_by_sid.pop(sess.id, None)
    self.mon.request_reload()
    self.mon.scan_once()
    self.assertNotIn(str(path), self.mon.sessions)

def test_reload_removes_inactive_message_cache_only(self):
    a = self.write(self.projects / "p" / "a.jsonl")
    b = self.write(self.projects / "p" / "b.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    self.mon.msg_cache[str(a)] = {"bytes": 1}
    self.mon.msg_cache[str(b)] = {"bytes": 1}
    self.mon.msg_active[str(b)] += 1
    a.unlink(); b.unlink()
    self.mon.request_reload()
    self.mon.scan_once()
    self.assertNotIn(str(a), self.mon.msg_cache)
    self.assertIn(str(b), self.mon.msg_cache)

def test_reload_saves_cache_after_prune(self):
    old = self.write(self.projects / "old" / "s.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    new = self.projects / "new" / "s.jsonl"
    new.parent.mkdir(parents=True)
    old.replace(new)
    self.mon.request_reload()
    self.mon.scan_once()
    cache = json.loads((self.root / "claude-sessions" / "scan-cache.json").read_text())
    self.assertNotIn(str(old), cache["files"])
    self.assertIn(str(new), cache["files"])

def test_force_retire_keeps_session_when_stat_fails(self):
    path = self.write(self.projects / "p" / "s.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    path.unlink()                         # 不在 glob 里，才会进入强制清理候选
    self.mon.request_reload()
    real = Path.stat
    def guarded(target, *args, **kwargs):
        if target == path:
            raise PermissionError("busy")
        return real(target, *args, **kwargs)
    with patch.object(Path, "stat", guarded):
        self.mon.scan_once()
    self.assertIn(str(path), self.mon.sessions)

def test_reload_partial_when_archive_fails(self):
    path = self.write(self.projects / "p" / "s.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    path.unlink()
    with patch.object(self.mon, "_archive_dead_usage", return_value=False):
        self.mon.request_reload()
        self.mon.scan_once()
    self.assertIn(str(path), self.mon.sessions)
    event = None
    while not self.events.empty():
        event = self.events.get_nowait()
    self.assertEqual(event["type"], "sessions_reloaded")
    self.assertTrue(event["data"]["partial"])
    self.assertGreaterEqual(event["data"]["kept"], 1)

def test_reload_keeps_dead_entries_when_registration_incomplete(self):
    old = self.write(self.projects / "old" / "s.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    new = self.projects / "new" / "s.jsonl"
    new.parent.mkdir(parents=True)
    old.replace(new)
    real = self.mon._scan_path
    def blocked(path, sid, parent_id, is_subagent, register_only=False):
        if register_only and path == new:
            return False                 # 模拟暂时 stat/读取失败，未登记
        return real(path, sid, parent_id, is_subagent,
                    register_only=register_only)
    with patch.object(self.mon, "_scan_path", blocked):
        self.mon.request_reload()
        self.mon.scan_once()
    self.assertIn(str(old), self.mon.sessions)      # 保守保留，不归档不删除
    event = None
    while not self.events.empty():
        event = self.events.get_nowait()
    self.assertEqual(event["type"], "sessions_reloaded")
    self.assertTrue(event["data"]["partial"])
    self.assertGreaterEqual(event["data"]["kept"], 1)

def test_reload_partial_when_history_reconcile_fails(self):
    path = self.write(self.projects / "p" / "s.jsonl")
    self.mon.scan_once()
    self.mon.first_scan_done = True
    with patch.object(core.usage_history, "reconcile_online", return_value=False):
        self.mon.request_reload()
        self.mon.scan_once()
    event = None
    while not self.events.empty():
        event = self.events.get_nowait()
    self.assertEqual(event["type"], "sessions_reloaded")
    self.assertTrue(event["data"]["partial"])

def test_reload_keeps_lazy_subagent_whose_file_exists(self):
    self.write(self.projects / "p" / "s.jsonl")
    agent = self.projects / "p" / "s" / "subagents" / "agent-a.jsonl"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"type": "user", "isSidechain": True,
                                 "message": {"role": "user", "content": "x"}}) + "\n",
                     encoding="utf-8")
    self.mon._scan_path(agent, "s::agent-a", "s", True)
    self.mon.first_scan_done = True
    self.mon.request_reload()
    self.mon.scan_once()
    self.assertIn(str(agent), self.mon.sessions)

def test_reload_removes_deleted_lazy_subagent(self):
    self.write(self.projects / "p" / "s.jsonl")
    agent = self.projects / "p" / "s" / "subagents" / "agent-b.jsonl"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"type": "user", "isSidechain": True,
                                 "message": {"role": "user", "content": "x"}}) + "\n",
                     encoding="utf-8")
    self.mon._scan_path(agent, "s::agent-b", "s", True)
    self.mon.first_scan_done = True
    agent.unlink()
    self.mon.request_reload()
    self.mon.scan_once()
    self.assertNotIn(str(agent), self.mon.sessions)

def test_new_reload_request_interrupts_path_loop(self):
    a = self.write(self.projects / "p" / "a.jsonl")
    b = self.write(self.projects / "p" / "b.jsonl")
    self.mon.first_scan_done = True
    real = self.mon._scan_path
    armed = {"once": True}
    def wrapped(path, sid, parent_id, is_subagent, register_only=False):
        result = real(path, sid, parent_id, is_subagent, register_only=register_only)
        if not register_only and armed["once"]:
            armed["once"] = False
            self.mon.reload_pending = True
        return result
    with patch.object(self.mon, "_scan_path", wrapped):
        self.mon.scan_once()
    registered = set(self.mon.sessions) & {str(a), str(b)}
    self.assertEqual(len(registered), 1)
    self.mon.scan_once()                    # 下一轮先对账，再补扫
    self.assertIn(str(a), self.mon.sessions)
    self.assertIn(str(b), self.mon.sessions)
```

同时补两个归档回归：

- `test_normal_retire_does_not_archive_moved_sid`：移动文件后不点重载，把
  `self.mon.missing_since[str(old)] = 0` 后调用 `scan_once()`，断言
  `usage-history.json` 不含旧路径。
- `test_duplicate_dead_sids_archive_once`：在两个项目目录写同名 `s.jsonl`，
  先 `scan_once`，再删除两份，`request_reload()` + `scan_once()`，断言历史
  `files` 只有一条路径。

- [ ] **Step 2: 运行测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_sessions -v`

Expected: FAIL（`request_reload` / `_reload_reconcile` / `_force_retire` 不存在）。

- [ ] **Step 3: 实现**

1. `Monitor.__init__` 增加 `self.reload_pending = False`（归 `self.lock`）。

2. `request_reload()`：

```python
def request_reload(self):
    root = config.CLAUDE_DIR / "projects"
    if not root.is_dir():
        return 503, {"error": "转录目录不可用"}
    thread = self.scan_thread
    if thread is None or not thread.is_alive():
        return 503, {"error": "扫描线程未运行"}
    with self.lock:
        pending = self.reload_pending
        self.reload_pending = True
    self.maintenance_wakeup.set()
    return 202, {"queued": True, "pending": pending}

def _reload_queued(self):
    with self.lock:
        return self.reload_pending and self.first_scan_done
```

3. `scan_once`：

- 枚举 paths 后：

```python
with self.lock:
    reload_now = self.reload_pending and self.first_scan_done
    if reload_now:
        self.reload_pending = False
if reload_now:
    self._reload_reconcile(paths)
```

- 路径循环每轮开头检查是否有新的 pending：

```python
with self.lock:
    if self.reload_pending and self.first_scan_done:
        break
```

  只中断剩余文件的遍历；循环后的 `_archive_cleaned_transcripts`、`_retire_missing`、
  `_prune_turn_ledger`、`_merge_task_dirs`、`_refresh_liveness`、
  `maybe_save_cache` 仍照常执行。

- `run()` 里在 `maintenance_wakeup.wait(interval)` 之前加一次
  `if self._reload_queued() and projects.is_dir(): continue`。否则重载请求若落在
  `scan_once` 期间，会被紧随其后的 keep-awake 分支 `clear()` 掉共用的 wake 事件，
  扫描线程要等满一个轮询间隔才处理；`--interval` 较大时违背“立即安排”的承诺。
  `projects.is_dir()` 守卫避免请求后目录消失时 `continue` 形成空转。

- 在 `_archive_cleaned_transcripts` 设置 `_usage_archive_checked = True` 之后调用一次
  `usage_history.reconcile_online(self)`：重启后也清理旧版本留下的重复归档，且
  此时首轮路径已登记完，在线 SID 判定完整。

4. `_reload_reconcile(paths)`：

```python
def _reload_reconcile(self, paths):
    added = 0
    for path in paths:
        sid, parent_id, is_subagent = self._path_ids(path)
        if self._scan_path(path, sid, parent_id, is_subagent, register_only=True):
            added += 1
    present = {str(path) for path in paths}
    with self.lock:
        # 有路径没能登记（stat/读取暂时失败）：保守跳过归档与删除，
        # 否则可能把“暂时读不到的新路径”当成已删除，之后在线统计再双计。
        incomplete = bool(present - set(self.sessions))
    reconciled = usage_history.reconcile_online(self)  # 清理旧归档里的重复 SID
    removed, kept, partial = self._force_retire(
        present, allow_archive=not incomplete)
    partial = partial or incomplete or not reconciled
    if incomplete:
        util.safe_log("[scan] 重新加载登记不完整，本轮保留待清理会话", flush=True)
    with self.lock:
        self.cache_dirty = True
        total = len(self.sessions)
    self.save_scan_cache()
    stats = {"added": added, "removed": removed, "kept": kept,
             "partial": partial, "total": total}
    util.safe_log(
        f"[scan] 重新加载完成：新增 {added}、移除 {removed}、保留 {kept}"
        + ("（部分完成）" if partial else ""), flush=True)
    self.emit(None, "sessions_reloaded", stats, transient=True)
    return stats
```

5. `_force_retire(present, allow_archive=True)` 的关键顺序（实现时按这个顺序，
   不要先归档后检查运行状态）：

- 在 `mon.lock` 外 `stat` 候选；仅 `FileNotFoundError` 进入待清理，`OSError` 保留。
- 收集完 `missing` 后若 `allow_archive=False`：直接返回
  `(0, len(missing), True)`，不归档、不删除任何条目。
- 在 `mon.lock` 内：
  - 构造在线路径/SID：`online_paths` 与 `online_sids` 都只统计
    `str(s.path) not in missing` 的非子代理会话（避免待清理条目把自己算成在线）。
  - 逐个检查 `scan_baseline`、`cli_live`、`busy`、`starting_sids`、`hosted_by_sid`
    的 `alive()`；不可清理的计入 `kept`。
  - 子代理条目不归档；其余可清理主转录**整批**交给 `archive_dead_usage`：
    归档器在同一把锁下按 SID 排除仍在其它路径在线的条目，只归档每个 SID 的
    `last_event_ts` 最新一份，并清理同 SID 的旧历史（见 Task 1）。
  - 在锁内用 `sess.cache_state()`、`sess.offset`、`sess.tail_sample` 构造
    `dead_entries`（`tail_sha256 = hashlib.sha256(...)`）。
- 锁外 `with self.history_lock: self._archive_dead_usage(dead_entries)`；
  失败则 `partial = True`，这些条目保留并计入 `kept`。
- 重新持 `mon.lock` 删除：二次确认 identity 与运行状态；删除
  `self.sessions[key]`、`scan_cache_entries`、`missing_since`、`resume_attempts`、
  `secret_path_roots`；`secret_unassigned_paths.pop(key, None)`，并从其余值集合里
  `discard(key)`；已无对应会话的 `secret_writer_epochs` 条目删除；
  `cache_dirty = True`。
- `with self.msg_locks_guard:` 对每个删除路径，`key not in msg_active` 时清理
  `msg_cache` / `msg_locks` / `msg_lru`。
- 返回 `(removed, kept, partial)`。

6. `_retire_missing` 的补充保护：普通 30 秒清理也要避免把“同 SID 的新路径在本轮
   枚举里、但暂时读不到而没登记”的旧路径归档。只从 `present - set(self.sessions)`
   （未登记路径）的 stem 得到 `present_sids`（跳过 `subagents` 路径）；已登记的
   同 SID 路径不能算——同一 SID 出现在多个项目目录是既有情况，否则会误保留旧条目。
   主转录会话的 `sess.id` 命中时从 `dead` 移除并清 `missing_since`。这样即使重载
   那一轮之后普通轮询继续跑，也不会在新路径恢复前把旧用量归档。

- [ ] **Step 4: 运行测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_sessions -v`

Expected: PASS。

- [ ] **Step 5: 回归检查**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_sessions tests.test_scan_cache tests.test_usage_recovery tests.test_secret_monitor tests.test_liveness -v`

Expected: PASS。不要提交。

---

### Task 4: HTTP 接口

**Files:**
- Modify: `claude_sessions/http_api.py`
- Modify: `claude_sessions/app.py`（顶部用法说明）
- Test: `tests/test_reload_http.py`（新建）

**Interfaces:**
- Consumes: `mon.request_reload() -> (int, dict)`。
- Produces: `POST /sessions/reload`。
- 依赖说明：本任务的测试依赖 Task 3 的 `request_reload`。若并行执行时 Worker A
  尚未完成，测试暂时失败是预期；集中验证阶段必须复跑通过。

- [ ] **Step 1: 写失败测试**

参照 `tests/test_management_api.py` 的 `ThreadingHTTPServer` 写法新建
`tests/test_reload_http.py`：

```python
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import monitor
from claude_sessions import config


class ReloadHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = patch.object(config, "CLAUDE_DIR", self.root)
        cfg.start()
        self.addCleanup(cfg.stop)
        (self.root / "projects").mkdir()
        self.mon = monitor.Monitor(600)
        self.mon.scan_thread = threading.current_thread()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          monitor.make_handler(self.mon, 3))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post(self, body=b"{}", headers=None):
        req = Request(self.base + "/sessions/reload", data=body,
                      headers=headers or {"Content-Type": "application/json"},
                      method="POST")
        return urlopen(req)

    def test_reload_is_queued(self):
        with self.post() as response:
            self.assertEqual(response.status, 202)
            self.assertEqual(json.load(response), {"queued": True, "pending": False})
        self.assertTrue(self.mon.reload_pending)
        self.assertTrue(self.mon.maintenance_wakeup.is_set())

    def test_reload_requires_json_and_same_origin(self):
        for headers, code in (({}, 415),
                              ({"Content-Type": "application/json",
                                "Origin": "http://evil.invalid"}, 403)):
            with self.subTest(headers=headers), self.assertRaises(HTTPError) as error:
                self.post(headers=headers)
            self.assertEqual(error.exception.code, code)

    def test_reload_unavailable(self):
        self.mon.scan_thread = None
        with self.assertRaises(HTTPError) as error:
            self.post()
        self.assertEqual(error.exception.code, 503)
        self.mon.scan_thread = threading.current_thread()
        (self.root / "projects").rmdir()
        with self.assertRaises(HTTPError) as error:
            self.post()
        self.assertEqual(error.exception.code, 503)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_http -v`

Expected: FAIL（404）。

- [ ] **Step 3: 实现**

在 `do_POST` 里、`_safe_json_write()` 之后、通用 `parts` 处理之前加入：

```python
if u.path == "/sessions/reload":
    code, resp = mon.request_reload()
    return self._json(resp, code)
```

在 `claude_sessions/app.py` 顶部用法说明的远程发消息段落后补一行：

```
  POST /sessions/reload         重新扫描转录目录：登记新路径、移除已不在原路径的会话。
                                异步执行，返回 202；完成后通过 SSE sessions_reloaded 通知。
```

- [ ] **Step 4: 运行测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_http -v`

Expected: PASS。

- [ ] **Step 5: 回归检查**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_reload_http tests.test_management_api -v`

Expected: PASS。不要提交。

---

### Task 5: 前端按钮与 SSE

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: `POST /sessions/reload`、SSE `sessions_reloaded`。
- Produces: `#reloadbtn`、`SSE_TYPES` 中的 `"sessions_reloaded"`、`sessions_reloaded` 的完成处理。

- [ ] **Step 1: 写失败测试**

在 `tests/test_frontend_controls.js` 增加：

```js
test('重新加载按钮提交 JSON 请求、等待事件后刷新并恢复', async () => {
  const calls=[];
  const b=boot(async (url, opts={}) => {
    if(url==='/sessions/reload'){
      calls.push([opts.method, opts.headers['Content-Type'], opts.body]);
      return {ok:true, status:202, json:async()=>({queued:true, pending:false})};
    }
    if(url==='/sessions') return response([]);
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = () => 0;
  const btn=b.node('reloadbtn');
  assert.match(html, /id="reloadbtn"/);
  assert.equal(b.run('SSE_TYPES.includes("sessions_reloaded")'), true);
  btn.dispatchEvent({type:'click'});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [['POST', 'application/json', '{}']]);
  assert.equal(btn.disabled, true);
  b.run('handleSseMessage({type:"sessions_reloaded", data:{added:2,removed:1,kept:0,partial:false,total:1}})');
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));   // 等 load() 的 finally 写入结果
  assert.equal(btn.disabled, false);
  assert.match(b.node('updated').textContent, /新增 2/);
  assert.match(b.node('updated').textContent, /移除 1/);
});

test('重新加载失败写回错误并恢复按钮', async () => {
  const b=boot(async (url, opts={}) => {
    if(url==='/sessions/reload') return {ok:false, status:503, json:async()=>({error:'转录目录不可用'})};
    throw Error('unexpected fetch ' + url);
  });
  b.context.setTimeout = () => 0;
  const btn=b.node('reloadbtn');
  btn.dispatchEvent({type:'click'});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(btn.disabled, false);
  assert.match(b.node('err').textContent, /转录目录不可用/);
});
```

- [ ] **Step 2: 运行测试确认失败**

Run: `node --test tests/test_frontend_controls.js`

Expected: FAIL（按钮不存在或事件未处理）。

- [ ] **Step 3: 实现**

1. header 在 `#usagebtn` 前加：

```html
<button id="reloadbtn" class="back" aria-label="重新加载会话"
        title="按磁盘现状重新扫描转录目录，移除已不在原路径的会话">↻<span class="hdr-label"> 重载</span></button>
```

2. 窄屏会话视图隐藏：新增独立规则
   `body.insession #reloadbtn{display:none!important}`。不要修改现有
   `body.insession #notifybtn,...` 那一行，`tests/test_frontend_controls.js` 对它有
   精确断言。

3. `SSE_TYPES` 增加 `"sessions_reloaded"`。

4. 在 `handleSseMessage` 开头（`snapshot` 分支之前）加：

```js
if(msg.type === "sessions_reloaded"){ finishReload(msg.data || {}); return; }
```

5. 新增：

```js
const reloadState = {pending: false, timer: null};
function reloadButtonHtml(){ return '↻<span class="hdr-label"> 重载</span>'; }
function finishReload(data){
  reloadState.pending = false;
  clearTimeout(reloadState.timer);
  reloadState.timer = null;
  const btn = document.getElementById("reloadbtn");
  if(btn){ btn.disabled = false; btn.innerHTML = reloadButtonHtml(); }
  if(!data) return;
  const parts = [`新增 ${data.added || 0}`, `移除 ${data.removed || 0}`];
  if(data.partial) parts.push("部分完成");
  const text = "已重新加载：" + parts.join("、");
  if(btn){
    btn.textContent = data.partial ? "↻ 部分完成" : "↻ 已重载";
    setTimeout(() => { if(!reloadState.pending && btn) btn.innerHTML = reloadButtonHtml(); }, 4000);
  }
  const checkView = () => {
    const updated = document.getElementById("updated");
    if(updated) updated.textContent = text;
    if(view.secretCheck || !view.session || sessions.some(s => s.id === view.session)) return;
    const project = sessions.some(s => s.project === view.project) ? view.project : null;
    navigate({project, session: null, new: false});
  };
  // load() 成功后会写「更新于 …」，结果放它后面；若已有列表请求在途，
  // 等一个刷新间隔再取，避免用重载前的旧响应判断当前会话是否还在。
  if(loading) setTimeout(() => Promise.resolve(load()).finally(checkView), listGap());
  else Promise.resolve(load()).finally(checkView);
}
function reloadFailed(message){
  reloadState.pending = false;
  clearTimeout(reloadState.timer);
  reloadState.timer = null;
  const btn = document.getElementById("reloadbtn");
  if(btn){ btn.disabled = false; btn.innerHTML = reloadButtonHtml(); }
  const err = document.getElementById("err");
  if(err) err.textContent = "重新加载失败：" + message;
}
document.getElementById("reloadbtn").addEventListener("click", async () => {
  if(reloadState.pending) return;
  if(!window.confirm("重新加载会按磁盘现状重新登记会话；已不在原路径的会话会被移除并清理缓存。确定继续？")) return;
  reloadState.pending = true;
  const btn = document.getElementById("reloadbtn");
  btn.disabled = true; btn.textContent = "… 重载中";
  try{
    const r = await fetchT("/sessions/reload", {method:"POST",
      headers:{"Content-Type":"application/json"}, body:"{}"});
    const d = await r.json();
    if(!r.ok) throw Error(d.error || ("HTTP " + r.status));
    if(reloadState.pending)
      reloadState.timer = setTimeout(() => reloadFailed("重新加载仍未完成，稍后自动刷新"), 60000);
  }catch(e){ reloadFailed(e.message || String(e)); }
});
```

6. 当前会话被移除的检查已经在 `finishReload` 的 `checkView` 里：只在一次
   **重载事件之后发起的** `load()` 完成后判断，不修改 `applySessions`，避免被重载
   前已在途的旧响应消费掉检查。

- [ ] **Step 4: 运行测试确认通过**

Run: `node --test tests/test_frontend_controls.js`

Expected: PASS（含原有前端用例）。

- [ ] **Step 5: 检查窄屏规则**

Run: `node -e "const s=require('fs').readFileSync('templates/index.html','utf8'); if(!/body\\.insession #reloadbtn/.test(s)) process.exit(1)"`

Expected: 退出码 0。不要提交。

---

### Task 6: 文档与集中验证

**Files:**
- Modify: `CLAUDE.md`

**Interfaces:**
- Consumes: 前五个任务的最终实现。
- Produces: 项目文档与全量验证结果。

- [ ] **Step 1: 更新 `CLAUDE.md`**

在 HTTP 接口段落补：

- `POST /sessions/reload`：异步排队重载，202；`projects` 根不是目录或扫描线程
  未运行时 503；重复请求合并（`pending` 表示此前是否已在排队）。
- 重载流程：扫描线程在下一轮 `scan_once` 开头做只登记/stat 对账，强制移除转录
  已不在原路径的会话（忽略 30 秒宽限与项目目录存在性），保留 `scan_baseline` /
  `cli_live` / 托管存活 / `busy` / `starting_sids` / 正在脱敏的会话。登记时从文件头
  补出 `cwd`，避免短暂按存储目录名归组。
- 历史行静默：创建时间早于服务启动的文件与重载登记的新/换代会话首次回填不发事件；
  后续追加正常发。
- 用量归档：`archive_dead_usage` 按 SID 跳过仍在其它路径在线的旧条目，同一 SID
  的多份死转录只归档最新一份；普通 30 秒清理、启动归档和重载共用。
  `usage_history.reconcile_online` 在重载和每次启动时清理旧归档里 SID 已在新路径
  在线的条目。
- 缓存：重载结束前同步写 `scan-cache.json`；清理无活动请求的消息缓存。
- 事件：transient `sessions_reloaded`，data `{added, removed, kept, partial, total}`；
  前端 header「↻ 重载」按钮，完成后刷新列表。
- 遗留限制：实际项目工作目录改名不会重写转录 `cwd`。
- `/usage` 在线表按 SID 去重（最近活跃一份，与 `unique_sessions` 一致），并冲抵
  **所有**在线路径的归档贡献；登记遍历会从文件头补出 `cwd`，避免短暂按存储目录名
  归组。

- [ ] **Step 2: 运行全部 Python 测试**

Run:

```bash
PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v
```

Expected: 全部 PASS；记录任何与脱敏分支既有改动相关的失败并在计划里注明，不要为了通过而改动无关代码。

- [ ] **Step 3: 运行前端测试**

Run: `node --test tests/test_frontend_controls.js`

Expected: 全部 PASS。

- [ ] **Step 4: 隔离目录端到端验证**

用临时 `CLAUDE_CONFIG_DIR` 启动服务（不要动真实 `~/.claude`）：

1. 准备 `<tmp>/projects/p1/sid.jsonl`，写一条 user 行。
2. `CLAUDE_CONFIG_DIR=<tmp> uv run monitor.py --port <空闲端口>`。
3. 等首轮扫描后 `GET /sessions` 应看到会话。
4. 把 `p1/sid.jsonl` 移到 `<tmp>/projects/p2/sid.jsonl`，删除 `p1`。
5. `POST /sessions/reload`（`Content-Type: application/json`，body `{}`）应返回 202；
   监听 `/events` 或轮询 `GET /sessions`，确认旧条目消失、新条目出现、没有重复
   会话。
6. `GET /usage/stats` 确认用量没有翻倍。
7. 结束后停止服务并删除临时目录。

- [ ] **Step 5: 汇总**

向用户报告：改动的文件、测试结果、未提交状态、执行中与原计划的偏差（如有，
回写到本计划文件）。不要自行 commit。

---

## Self-Review Notes

- Spec 覆盖：异步触发（Task 3/4）、只登记对账（Task 2/3）、强制清理与运行中会话
  保护（Task 3）、历史静默（Task 2）、用量去重（Task 1）、前端入口与 SSE
  （Task 5）、文档与验证（Task 6）均有对应任务。
- 类型/名称一致性：`request_reload`、`_reload_reconcile`、`_force_retire`、
  `_scan_path(..., register_only)`、`_path_ids`、`_birth_ns`、`_path_sid`、
  `sessions_reloaded`、`reload_pending` 在所有任务中保持同一拼写。
- Review Focus 的五条分别落在：Task 3（OSError 保留、运行状态检查、归档失败）、
  Task 2（追加行正常发事件）、Task 3/回归（`ensure_subagent` 并发由每路径锁与
  删除时二次确认覆盖）、Task 3（连续重载中断遍历）。

---

## 执行偏差记录（实施后回写）

- `_force_retire` 最终把**全部可清理主转录**整批交给 `archive_dead_usage`，由归档器
  统一按 SID 排除在线条目、只归档最新死副本；不再在 `_force_retire` 里预选。原因：
  预选掉但仍留在 `self.sessions` 的同 SID 死副本会被归档器误判为“在线”，导致一份
  都不归档。
- `run()` 的 pending 唤醒增加 `projects.is_dir()` 守卫，目录消失时回落到正常等待，
  避免 `continue` 空转。
- 集中测试阶段补了 `_retire_missing` 的 `present_sids` 保护：只统计本轮枚举到但
  **没能登记**的路径，同 SID 时旧路径不归档、不移除；已登记的同 SID 路径不算
  （同一 SID 出现在多个项目目录是既有情况，否则会误保留旧条目）。对应测试
  `test_normal_retire_keeps_old_path_when_new_file_is_unreadable`。
- 事件顺序测试按实际行为调整：`sessions_reloaded` 在正常路径循环之前发出，测试在
  已排队事件里查找该事件，而不是断言“最后一个事件”。

## 集中验证结果

- `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`：
  **757 tests OK**。
- `node --test tests/test_frontend_controls.js`：**255 pass / 0 fail**。
- 隔离 `CLAUDE_CONFIG_DIR` + 真实扫描线程/HTTP 端到端：把
  `projects/p1/<sid>.jsonl` 移到 `projects/p2/` 并删除 `p1`，`POST /sessions/reload`
  返回 202；旧条目消失、新条目在线且 `cwd` 从文件头补出、`/usage/stats` 的 input
  合计仍为 7（只计一份）。
- 集中测试阶段修复：`_retire_missing` 的 `present_sids` 只统计**未登记**路径，避免
  同一 SID 出现在多个项目目录的既有情形被误保留（`test_pruned_parent_remembers...`）。
- 审查阶段补修：`run()` 在 `scan_once` 失败且 reload pending 时不再 `continue`，
  而是正常等待一个间隔（`scan_failed` 守卫），避免目录暂时不可读时空转热循环；
  新增 `test_run_throttles_failed_scan_with_pending_reload`。
- 审查阶段补修：register-only 时从文件头（≤64 KiB、≤8 行）补出 `cwd`，消除重载后
  短暂按存储目录名归组；新增 `test_register_only_primes_cwd_from_header`。
- 审查阶段补修：`usage_report` 在线表按 SID 去重（最近活跃一份，与
  `unique_sessions` 一致），并冲抵所有在线路径的归档贡献；新增
  `test_usage_report_dedupes_same_sid_online_copies`。
- 审查阶段补修：`secret_rewriting` 中的会话在 `_force_retire` / `_retire_missing`
  中保留；扩展运行中保护测试。
- 审查阶段补修：前端 `finishReload` 在 `loading` 时最多等待三个刷新间隔再取列表。
- 审查阶段补测：transient `sessions_reloaded` 不进 webhook、不进 `recent`；前端
  “重载后当前会话消失退回项目列表”。