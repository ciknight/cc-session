# token 用量按消息去重 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `Session.tokens` 与 `assistant_msgs` 按 `message.id` 去重，子代理用量单独记为 `subagent_tokens`，旧扫描缓存里的虚高数字由后台线程一次性校正。

**Architecture:** 新模块 `claude_sessions/usage.py` 提供唯一的去重算术（`usage_record` / `UsageSeen` / `recount`），`handle_line` 与旧缓存重算共用。`Session` 增加 `subagent_tokens`、`usage_seen`、`usage_v` 并随扫描缓存落盘；`Monitor` 恢复到没有 `usage_v` 的旧条目时登记重算任务，由单条守护线程处理，结果在 `mon.lock` 与 `sess.usage_lock` 内合并。

**Tech Stack:** Python 标准库；前端为现有自包含 SPA（无框架、无新依赖）。

**Spec:** `docs/superpowers/specs/2026-12-06-token-usage-dedupe-design.md`

**与设计文档的三处细化（Task 3 会同步写回 spec）：**

1. `usage_record` 对"没有 `usage` 的 assistant 行"返回全 0 而不是 `None`：这种行仍要计消息数。
2. 设计文档把 `summary()`/`detail()` 的断言列在 `tests/test_api_projection.py`；该文件测的是 `http_api` 的投影函数，断言放进 `tests/test_session_state.py` 更合适，新模块另配 `tests/test_usage.py`。
3. 会话卡与概览摘要里的"输出 X tok"、侧栏项目输出合计统一为"主对话 + 子代理"，否则几处数字对不上。

## Global Constraints

- 只用 Python 标准库，不新增依赖；前端不改构建方式。
- `config` 常量在使用处一律 `config.X` 访问（测试会 patch 模块属性）。
- 常量值：`USAGE_VERSION = 2`、`USAGE_SEEN_LIMIT = 32`、`USAGE_RECOUNT_CHUNK_BYTES = 8 * 1024 * 1024`。
- 扫描缓存的 `CACHE_VERSION` 保持 1，不整体提升。
- 代码注释与文档用中文；提交信息用中文 conventional commit，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`。
- 锁顺序只能是 `mon.lock` → `sess.usage_lock`；`handle_line` 只拿 `sess.usage_lock`。

## Review Focus

规格隐含、但容易被漏掉的输入，每条都钉在负责它的任务上：

1. **usage 数值类型异常**（字符串、None、负数、浮点）：当 0 或取整，不能让 `handle_line` 抛异常导致整批回放——Task 1。
2. **缓存 offset 落在半行中间**：重算必须忽略区域末尾的半行，那半行还在 `buf` 里等轮询线程解析——Task 1。
3. **旧条目的 offset 大于当前文件**（被截断）：走现有截断分支从头解析，不登记重算——Task 3。
4. **重算途中服务关闭**：不改动会话，下次启动重来——Task 1（`RECOUNT_ABORTED`）与 Task 3（应用时不动）。
5. **跨边界消息在重算完成后又来一行**：不重复计——Task 3。

---

### Task 1: 去重算术模块 `claude_sessions/usage.py`

**Files:**
- Create: `claude_sessions/usage.py`
- Modify: `claude_sessions/config.py`（扫描缓存常量之后）
- Test: `tests/test_usage.py`

**Interfaces:**
- Produces（后续任务都用这些名字）：
  - `CHANNELS = ("input", "output", "cache_read", "cache_creation")`
  - `usage_record(obj) -> tuple[str | None, tuple[int, int, int, int], bool] | None`
  - `class UsageSeen`：`UsageSeen(limit=None)`、属性 `limit`、`items`（有序字典
    `mid -> [input, output, cache_read, cache_creation, side]`）、
    `is_new(mid) -> bool`、`record(mid, values, side) -> tuple[int, int, int, int]`、
    `to_list() -> list`、`UsageSeen.from_list(items)`、
    `merge_tail(tail) -> (carried, msgs)`，其中
    `carried = {"tokens": (4 个 int), "subagent_tokens": (4 个 int)}`
  - `recount(path, limit, is_subagent=False, should_stop=None, pause=None) -> dict | None`，
    返回 `{"tokens": dict, "subagent_tokens": dict, "assistant_msgs": int, "tail": list}`
  - `RECOUNT_ABORTED`（模块级哨兵对象）

- [x] **Step 1: 写失败的测试**

新建 `tests/test_usage.py`：

```python
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_sessions import config, usage


def assistant(mid, values=(1, 2, 3, 4), sidechain=False, **extra):
    obj = {"type": "assistant", "message": {
        "id": mid, "model": "m", "usage": {
            "input_tokens": values[0], "output_tokens": values[1],
            "cache_read_input_tokens": values[2], "cache_creation_input_tokens": values[3]}},
        **extra}
    if sidechain:
        obj["isSidechain"] = True
    return obj


class UsageRecordTests(unittest.TestCase):
    def test_counts_plain_assistant_line(self):
        self.assertEqual(usage.usage_record(assistant("m1", (10, 2, 30, 4))),
                         ("m1", (10, 2, 30, 4), False))

    def test_skips_lines_that_are_not_countable(self):
        self.assertIsNone(usage.usage_record({"type": "user", "message": {"usage": {}}}))
        self.assertIsNone(usage.usage_record(assistant("m1", isApiErrorMessage=True)))
        synthetic = assistant("m1")
        synthetic["message"]["model"] = "<synthetic>"
        self.assertIsNone(usage.usage_record(synthetic))

    def test_line_without_usage_counts_zero_and_keeps_the_message(self):
        obj = assistant("m1")
        del obj["message"]["usage"]
        self.assertEqual(usage.usage_record(obj), ("m1", (0, 0, 0, 0), False))

    def test_flags_sidechain_and_tolerates_bad_numbers(self):
        self.assertEqual(usage.usage_record(assistant("m1", sidechain=True))[2], True)
        obj = assistant("m1")
        obj["message"]["usage"] = {"input_tokens": "12", "output_tokens": None,
                                   "cache_read_input_tokens": -5,
                                   "cache_creation_input_tokens": 7.0}
        self.assertEqual(usage.usage_record(obj), ("m1", (0, 0, 0, 7), False))

    def test_missing_or_malformed_id_becomes_none(self):
        self.assertIsNone(usage.usage_record(assistant(None))[0])
        self.assertIsNone(usage.usage_record(assistant(123))[0])
        self.assertIsNone(usage.usage_record(assistant(""))[0])


class UsageSeenTests(unittest.TestCase):
    def test_new_message_counts_in_full_and_repeat_only_tops_up(self):
        seen = usage.UsageSeen(limit=4)
        self.assertIs(seen.is_new("a"), True)
        self.assertEqual(seen.record("a", (10, 2, 30, 4), False), (10, 2, 30, 4))
        self.assertIs(seen.is_new("a"), False)
        self.assertEqual(seen.record("a", (10, 2, 30, 4), False), (0, 0, 0, 0))
        self.assertEqual(seen.record("a", (15, 1, 30, 4), False), (5, 0, 0, 0))
        # 记录取各通道出现过的最大值：输出此前最大是 2（中间降到 1 不影响），这里补 9 - 2
        self.assertEqual(seen.record("a", (20, 9, 30, 4), False), (5, 7, 0, 0))
        self.assertEqual(seen.record("a", (0, 0, 0, 0), False), (0, 0, 0, 0))

    def test_without_id_every_line_counts(self):
        seen = usage.UsageSeen()
        self.assertEqual(seen.record(None, (1, 1, 1, 1), False), (1, 1, 1, 1))
        self.assertEqual(seen.record(None, (1, 1, 1, 1), False), (1, 1, 1, 1))
        self.assertEqual(seen.to_list(), [])

    def test_limit_defaults_to_config_and_evicts_oldest(self):
        seen = usage.UsageSeen()
        with patch.object(config, "USAGE_SEEN_LIMIT", 2):
            for mid in "abc":
                seen.record(mid, (1, 1, 1, 1), False)
            self.assertEqual([mid for mid, _ in seen.items.items()], ["b", "c"])
            self.assertIs(seen.is_new("a"), True)

    def test_roundtrip_list_drops_malformed_items(self):
        seen = usage.UsageSeen()
        seen.record("a", (1, 2, 3, 4), True)
        self.assertEqual(seen.to_list(), [["a", 1, 2, 3, 4, 1]])
        restored = usage.UsageSeen.from_list([["b", 5, 0, 0, 0, 0], "bad", []])
        self.assertEqual(restored.to_list(), [["b", 5, 0, 0, 0, 0]])

    def test_merge_tail_separates_straddling_message(self):
        seen = usage.UsageSeen(limit=8)
        # 重启后轮询线程把被边界劈开的 m9 当成新消息计过一次，之后又来了新消息 m10
        seen.record("m9", (5, 1, 0, 0), True)
        seen.record("m10", (7, 2, 0, 0), False)
        carried, msgs = seen.merge_tail([["m8", 1, 1, 0, 0, 0], ["m9", 5, 1, 0, 0, 1]])
        self.assertEqual(carried, {"tokens": (0, 0, 0, 0), "subagent_tokens": (5, 1, 0, 0)})
        self.assertEqual(msgs, 0, "sidechain 行本就不计 assistant_msgs，跨边界时也没有消息数可扣")
        self.assertEqual([mid for mid, _ in seen.items.items()], ["m8", "m9", "m10"])
        # 跨边界的是主链消息：它的消息数被轮询线程计过一次，要报给调用方扣掉
        main = usage.UsageSeen(limit=8)
        main.record("m10", (7, 2, 0, 0), False)
        self.assertEqual(main.merge_tail([["m10", 7, 2, 0, 0, 0]]),
                         ({"tokens": (7, 2, 0, 0), "subagent_tokens": (0, 0, 0, 0)}, 1))
        # 重启后那一半的数值更大：只扣掉两半里较小的部分，这条消息最终按较大值计
        bigger = usage.UsageSeen(limit=8)
        bigger.record("m9", (8, 2, 0, 0), False)
        carried, msgs = bigger.merge_tail([["m9", 5, 1, 0, 0, 0]])
        self.assertEqual(carried, {"tokens": (5, 1, 0, 0), "subagent_tokens": (0, 0, 0, 0)})
        self.assertEqual(msgs, 1)
        self.assertEqual(bigger.to_list(), [["m9", 8, 2, 0, 0, 0]])
        self.assertEqual(bigger.record("m9", (8, 2, 0, 0), False), (0, 0, 0, 0))


class RecountTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "s.jsonl"

    def write(self, objs):
        self.path.write_text(
            "".join(json.dumps(o) + "\n" for o in objs), encoding="utf-8")

    def test_dedupes_and_splits_subagents(self):
        self.write([
            {"type": "user", "message": {"content": "hi"}},
            assistant("a", (10, 1, 100, 0)), assistant("a", (10, 1, 100, 0)),
            assistant("s1", (50, 5, 0, 0), sidechain=True),
            assistant("s1", (50, 5, 0, 0), sidechain=True),
            assistant("b", (20, 2, 0, 0)),
        ])
        result = usage.recount(self.path, self.path.stat().st_size)
        self.assertEqual(result["tokens"],
                         {"input": 30, "output": 3, "cache_read": 100, "cache_creation": 0})
        self.assertEqual(result["subagent_tokens"],
                         {"input": 50, "output": 5, "cache_read": 0, "cache_creation": 0})
        self.assertEqual(result["assistant_msgs"], 2)
        self.assertEqual([item[0] for item in result["tail"]], ["a", "s1", "b"])

    def test_ignores_partial_trailing_line(self):
        self.write([assistant("a", (10, 1, 0, 0)), assistant("b", (20, 2, 0, 0))])
        data = self.path.read_bytes()
        result = usage.recount(self.path, data.index(b"\n") + 1 + 5)
        self.assertEqual(result["tokens"]["input"], 10)
        self.assertEqual(result["assistant_msgs"], 1)

    def test_subagent_session_counts_its_own_lines_as_main(self):
        self.write([assistant("s1", (50, 5, 0, 0), sidechain=True)])
        result = usage.recount(self.path, self.path.stat().st_size, is_subagent=True)
        self.assertEqual(result["tokens"]["input"], 50)
        self.assertEqual(result["subagent_tokens"]["input"], 0)

    def test_missing_file_is_none_and_stop_is_aborted(self):
        self.assertIsNone(usage.recount(self.path, 100))
        self.write([assistant("a", (1, 1, 0, 0))])
        self.assertIs(usage.recount(self.path, 10_000, should_stop=lambda: True),
                      usage.RECOUNT_ABORTED)

    def test_pauses_between_chunks(self):
        self.write([assistant(f"m{i}", (1, 1, 0, 0)) for i in range(20)])
        pauses = []
        with patch.object(config, "USAGE_RECOUNT_CHUNK_BYTES", 64):
            usage.recount(self.path, self.path.stat().st_size, pause=pauses.append)
        self.assertGreater(len(pauses), 1)


if __name__ == "__main__":
    unittest.main()
```

- [x] **Step 2: 运行测试，确认因模块不存在而失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage -v`
Expected: ERROR，`ModuleNotFoundError: No module named 'claude_sessions.usage'`

- [x] **Step 3: 在 `claude_sessions/config.py` 加三个常量**

放在 `SCAN_CACHE_BUF_LIMIT` 之后，带一行注释说明各自用途（值见 Global Constraints）。

- [x] **Step 4: 实现 `claude_sessions/usage.py`**

- `usage_record`：`type == "assistant"` 且不是 `isApiErrorMessage` 且 `message.model` 不以
  `<synthetic` 开头才可计；`usage` 缺失或不是字典时四通道为 0。数值只收非负的整数或
  有限浮点（取整），其余当 0；`message.id` 必须是非空字符串，否则为 `None`。
- `UsageSeen.limit` 在没传 `limit` 时每次读 `config.USAGE_SEEN_LIMIT`。`record` 对新 id
  存入 `[四通道, side]` 并淘汰最旧的，对重复 id 返回各通道 `max(0, 新值 - 已记录)` 并把
  差值累加进记录。`from_list` 只收长度为 6、`mid` 为字符串的条目。
- `merge_tail` 的算法（签名与测试定不出来）：

```python
    def merge_tail(self, tail):
        """把重算得到的尾部 id 并入，返回 (carried, msgs)。

        carried 是"跨缓存边界的消息"已被轮询线程计入、要从重算之后的增量里扣掉的
        数值（按主链/子代理分开，只扣两半里较小的部分，这条消息按较大值计一次）；
        msgs 是这类消息的条数。
        """
        merged = OrderedDict()
        for item in tail:
            merged[item[0]] = list(item[1:])
        carried = {"tokens": [0, 0, 0, 0], "subagent_tokens": [0, 0, 0, 0]}
        msgs = 0
        for mid, rec in self.items.items():
            if mid in merged:
                bucket = "subagent_tokens" if rec[4] else "tokens"
                for i in range(4):
                    carried[bucket][i] += min(rec[i], merged[mid][i])
                    merged[mid][i] = max(merged[mid][i], rec[i])
                if not rec[4]:
                    msgs += 1   # sidechain 行本就不计 assistant_msgs，只有主链消息有消息数可扣
            else:
                merged[mid] = list(rec)
        merged = OrderedDict(list(merged.items())[-self.limit:])
        self.items = merged
        return {k: tuple(v) for k, v in carried.items()}, msgs
```

- `recount` 的循环（签名与测试定不出来）：分块读 `[0, limit)`，每块 `min(config.USAGE_RECOUNT_CHUNK_BYTES, 剩余)`；
  每轮开头 `should_stop()` 为真即返回 `RECOUNT_ABORTED`，每块处理完调用一次 `pause(0.01)`；
  块与块之间用 `rfind(b"\n")` 切出完整行，末尾的半行留到下一块，区域结束时尚未换行的半行丢弃；
  只对含 `b"assistant"` 的行做 `json.loads`（失败即跳过）再交给 `usage_record`；
  归属 `side = 行是 sidechain 且不是 is_subagent`；`assistant_msgs` 只数非 sidechain 的新消息；
  `open` 或 `read` 抛 `OSError` 返回 `None`；`tail` 取累加器最后 32 个条目。

- [x] **Step 5: 运行测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage -v`
Expected: OK（15 个用例）

- [x] **Step 6: 提交**

```bash
git add claude_sessions/usage.py claude_sessions/config.py tests/test_usage.py
git commit -m "feat: 新增用量去重算术模块 usage"
```

---

### Task 2: Session 字段与解析去重

**Files:**
- Modify: `claude_sessions/session.py`（`__init__`、`cache_state`、`restore_cache`、`summary`）
- Modify: `claude_sessions/core.py`（`handle_line` 的 assistant 分支，约 1093–1107 行）
- Test: `tests/test_session_state.py`、`tests/test_scan_cache.py`

**Interfaces:**
- Consumes: Task 1 的 `usage.CHANNELS`、`usage.usage_record`、`usage.UsageSeen`、`config.USAGE_VERSION`。
- Produces:
  - `Session.subagent_tokens: dict[str, int]`（四通道）
  - `Session.usage_seen: usage.UsageSeen`
  - `Session.usage_v: int`（新会话为 2，从旧缓存恢复为 1）
  - `Session.usage_lock: threading.Lock`
  - `Monitor._count_usage(self, sess, obj, sidechain) -> None`
  - `summary()` 与 `detail()` 多一个键 `subagent_tokens`

- [x] **Step 1: 扩展测试辅助函数并写失败的测试**

`tests/test_session_state.py`：导入改为 `from claude_sessions import config, util`；`line()` 增加两个
可选参数 `mid=None, model=None`，给出时写进 `message["id"]` / `message["model"]`。在
`test_context_tokens_use_latest_usage_not_sum` 之后追加：

```python
    def test_malformed_usage_numbers_are_zero_and_do_not_break_the_line(self):
        # 数值类型异常：当 0 计入（有限浮点取整），同一行的其余处理照常完成，
        # 不让这行每轮从同一位置报错重放
        self.line("assistant", [{"type": "text", "text": "ok"}], stop_reason="end_turn",
                  usage={"input_tokens": "12", "output_tokens": None,
                         "cache_read_input_tokens": -5, "cache_creation_input_tokens": 7.0},
                  mid="m1", model="m")
        self.assertEqual(self.sess.tokens,
                         {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 7})
        self.assertEqual(self.sess.assistant_msgs, 1)
        self.assertEqual(self.sess.last_assistant, "ok")
        self.assertEqual(self.sess.state, "idle")

    def test_repeated_message_id_counts_once_and_only_tops_up(self):
        u1 = {"input_tokens": 10, "output_tokens": 2,
              "cache_read_input_tokens": 30, "cache_creation_input_tokens": 4}
        self.line("assistant", [{"type": "text", "text": "a"}], usage=u1, mid="m1", model="m")
        self.line("assistant", [{"type": "text", "text": "b"}], usage=u1, mid="m1", model="m")
        self.assertEqual(self.sess.assistant_msgs, 1)
        self.assertEqual(self.sess.tokens,
                         {"input": 10, "output": 2, "cache_read": 30, "cache_creation": 4})
        grown = dict(u1, input_tokens=15, output_tokens=5)
        self.line("assistant", [{"type": "text", "text": "c"}], usage=grown, mid="m1", model="m")
        self.assertEqual((self.sess.tokens["input"], self.sess.tokens["output"]), (15, 5))
        self.line("assistant", [{"type": "text", "text": "d"}],
                  usage=dict(u1, input_tokens=1), mid="m1", model="m")
        self.assertEqual(self.sess.tokens["input"], 15, "数值变小不回退")
        self.line("assistant", [{"type": "text", "text": "e"}], usage=u1, mid="m2", model="m")
        self.assertEqual(self.sess.assistant_msgs, 2)
        self.assertEqual(self.sess.tokens["input"], 25)

    def test_synthetic_and_api_error_lines_are_not_counted(self):
        u = {"input_tokens": 10, "output_tokens": 2}
        self.line("assistant", [{"type": "text", "text": "x"}],
                  usage=u, mid="s1", model="<synthetic>")
        self.assertEqual((self.sess.tokens["input"], self.sess.assistant_msgs), (0, 0))
        self.mon.first_scan_done = True
        self.line("assistant", [{"type": "text", "text": "API Error: boom"}],
                  usage=u, mid="s2", model="<synthetic>",
                  isApiErrorMessage=True, error="server_error")
        self.assertEqual((self.sess.tokens["input"], self.sess.assistant_msgs), (0, 0))

    def test_sidechain_usage_goes_to_subagent_tokens(self):
        u = {"input_tokens": 50, "output_tokens": 5, "cache_read_input_tokens": 7}
        self.line("assistant", [{"type": "text", "text": "sub"}],
                  usage=u, mid="s1", model="m", isSidechain=True)
        self.assertEqual(self.sess.tokens["input"], 0)
        self.assertEqual(self.sess.subagent_tokens,
                         {"input": 50, "output": 5, "cache_read": 7, "cache_creation": 0})
        self.assertEqual(self.sess.assistant_msgs, 0)
        self.line("assistant", [{"type": "text", "text": "main"}],
                  usage=u, mid="m1", model="m")
        self.assertEqual(self.sess.tokens["input"], 50)
        self.assertEqual(self.sess.summary(300)["subagent_tokens"]["output"], 5)
        self.assertEqual(self.sess.detail(300)["subagent_tokens"]["input"], 50)

    def test_subagent_session_counts_its_own_sidechain_lines_as_main(self):
        self.sess.is_subagent = True
        self.line("assistant", [{"type": "text", "text": "sub"}],
                  usage={"input_tokens": 50, "output_tokens": 5}, mid="s1", model="m",
                  isSidechain=True)
        self.assertEqual(self.sess.tokens["input"], 50)
        self.assertEqual(self.sess.subagent_tokens["input"], 0)

    def test_lines_without_message_id_each_count(self):
        u = {"input_tokens": 3, "output_tokens": 1}
        self.line("assistant", [{"type": "text", "text": "a"}], usage=u)
        self.line("assistant", [{"type": "text", "text": "b"}], usage=u)
        self.assertEqual((self.sess.assistant_msgs, self.sess.tokens["input"]), (2, 6))

    def test_usage_seen_keeps_only_most_recent_ids(self):
        with patch.object(config, "USAGE_SEEN_LIMIT", 2):
            for mid in ("a", "b", "c"):
                self.line("assistant", [{"type": "text", "text": mid}],
                          usage={"input_tokens": 1}, mid=mid, model="m")
            self.line("assistant", [{"type": "text", "text": "a again"}],
                      usage={"input_tokens": 1}, mid="a", model="m")
        self.assertEqual(self.sess.assistant_msgs, 4, "a 已被淘汰，再次出现按新消息计")
```

`tests/test_scan_cache.py` 追加：

```python
    def test_usage_seen_survives_restart_across_split_message(self):
        u = {"input_tokens": 10, "output_tokens": 2,
             "cache_read_input_tokens": 30, "cache_creation_input_tokens": 0}

        def part(text, epoch):
            return {"type": "assistant", "timestamp": _ts(epoch),
                    "message": {"id": "m1", "content": [{"type": "text", "text": text}],
                                "usage": u}}
        self.write([self.user_line("hello"), part("part 1", 1_700_000_001)])
        monitor.Monitor(600).scan_once()
        self.append(part("part 2", 1_700_000_002))
        second = monitor.Monitor(600)
        second.scan_once()
        sess = second.by_sid("sid-1")
        self.assertEqual(sess.assistant_msgs, 1)
        self.assertEqual(sess.tokens["input"], 10)
        self.assertEqual(sess.usage_v, config.USAGE_VERSION)
```

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_state tests.test_scan_cache -v`
Expected: 新增用例 FAIL（`AttributeError: subagent_tokens`、计数不符或 `TypeError`；个别用例在旧逻辑下
恰好也成立），其余照常通过

- [x] **Step 3: 改 `claude_sessions/session.py`**

- `__init__` 在 `self.tokens` 之后加四个字段（含义见 Interfaces）；`import threading`，并从 `.` 导入 `usage`。
- `cache_state()` 在 `self.usage_lock` 内读取并多返回 `subagent_tokens`、`usage_seen`（`to_list()`）、`usage_v`。
- `restore_cache()`：`subagent_tokens` 宽松恢复（坏值当 0）；`usage_seen = usage.UsageSeen.from_list(...)`；
  `usage_v` 仅在缓存里等于 `config.USAGE_VERSION` 时取 2，否则取 1。
- `summary()` 多返回 `"subagent_tokens": dict(self.subagent_tokens)`。

- [x] **Step 4: 改 `claude_sessions/core.py` 的 assistant 分支**

- 删除 `sess.assistant_msgs += 1` 与四行 `sess.tokens[...] += ...`；`ctx` 改为 `sum(values)`（清洗后的
  数值，类型异常的用量当 0，不让这一行中途抛错），`context_tokens` 的口径不变。
- 新增方法：

```python
    def _count_usage(self, sess, obj, sidechain):
        """按 message.id 去重后累计用量与 assistant 消息数（子代理行单独记）。"""
```

  规则：`usage_record` 返回 `None` 时方法返回 `None`；归属 `side = 行是 sidechain 且不是 sess.is_subagent`；
  在 `sess.usage_lock` 内先判断是否新消息、再 `record` 得到本次应加的数值；新消息且非 sidechain
  行（按行上原始的 `isSidechain` 判断，子代理自身转录维持 0）才 `assistant_msgs += 1`；数值加进
  `subagent_tokens`（`side` 为真）或 `tokens`；返回清洗后的四通道数值。
- 导入处加上 `usage`（`from . import config, liveness, system, usage, util`）。

- [x] **Step 5: 运行全部后端测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`
Expected: OK，无 FAIL / ERROR

- [x] **Step 6: 提交**

```bash
git add claude_sessions/session.py claude_sessions/core.py tests/test_session_state.py tests/test_scan_cache.py
git commit -m "fix: token 与消息数按 message.id 去重，子代理用量单独统计"
```

---

### Task 3: 旧缓存迁移

**Files:**
- Modify: `claude_sessions/core.py`（`__init__`、`_scan_path_locked` 的恢复分支、`save_scan_cache`、
  新增 `_schedule_usage_recount` / `_start_usage_recount_thread` / `_usage_recount_worker` /
  `_run_usage_recount` / `_apply_usage_recount`）
- Test: `tests/test_scan_cache.py`
- Modify: `CLAUDE.md`（"关键设计决策"一节）、`docs/superpowers/specs/2026-12-06-token-usage-dedupe-design.md`

**Interfaces:**
- Consumes: Task 1 的 `usage.recount`、`usage.RECOUNT_ABORTED`、`usage.CHANNELS`；Task 2 的 `Session` 字段。
- Produces:
  - `Monitor.usage_recount_inline: bool`（默认 `False`；测试置真则登记时同步执行）
  - `Monitor.usage_recount_queue: queue.Queue`，元素是 `job = (sess, path, limit, base)`，
    `base = {"tokens": dict, "subagent_tokens": dict, "assistant_msgs": int}`
  - `Monitor.usage_recounted: int`
  - `Monitor._schedule_usage_recount(self, sess, limit) -> None`
  - `Monitor._start_usage_recount_thread(self) -> None`
  - `Monitor._apply_usage_recount(self, job, result) -> bool`（是否实际校正）

- [x] **Step 1: 写失败的测试**

`tests/test_scan_cache.py`：顶部加 `import hashlib`，导入改为 `from claude_sessions import config, core, usage`。
在 `ScanCacheTests` 里加两个辅助函数与七个用例。前五个不依赖线程时序（把
`_start_usage_recount_thread` 换成空操作，任务留在队列里由测试自己取），第六个真正走后台线程，
第七个走截断分支：

```python
    def legacy_line(self, mid, text, epoch):
        return {"type": "assistant", "timestamp": _ts(epoch),
                "message": {"id": mid, "content": [{"type": "text", "text": text}], "usage": {
                    "input_tokens": 10, "output_tokens": 2,
                    "cache_read_input_tokens": 30, "cache_creation_input_tokens": 0}}}

    def write_legacy_cache(self):
        """按旧格式落一份扫描缓存：tokens 与 assistant_msgs 是虚高值，没有 usage_v。"""
        data = self.transcript.read_bytes()
        entry = {"offset": len(data),
                 "tail_sha256": hashlib.sha256(data[-config.SCAN_TAIL_SAMPLE_BYTES:]).hexdigest(),
                 "buf": "", "session": {
                     "tokens": {"input": 90, "output": 18, "cache_read": 270, "cache_creation": 0},
                     "user_msgs": 1, "assistant_msgs": 9, "state": "idle"}}
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(
            {"version": 1, "files": {str(self.transcript): entry}}), encoding="utf-8")

    def legacy_setup(self):
        # 两条不同消息各 10 input：重算后是 (20, 2)
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    self.legacy_line("m2", "b", 1_700_000_002)])
        self.write_legacy_cache()

    def split_setup(self):
        """旧缓存停在 m2 的第一行之后，重启后又追加了两行：m2 被缓存边界劈开。"""
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    self.legacy_line("m1", "b", 1_700_000_002),
                    self.legacy_line("m2", "c", 1_700_000_003)])
        self.write_legacy_cache()
        self.append(self.legacy_line("m2", "d", 1_700_000_004))
        self.append(self.legacy_line("m3", "e", 1_700_000_005))

    def test_legacy_cache_is_recounted_before_new_lines(self):
        self.split_setup()
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual(sess.usage_v, config.USAGE_VERSION)
        self.assertEqual(sess.tokens,
                         {"input": 30, "output": 6, "cache_read": 90, "cache_creation": 0})
        self.assertEqual(sess.assistant_msgs, 3)
        self.assertEqual(sess.subagent_tokens["input"], 0)
        self.append(self.legacy_line("m2", "f", 1_700_000_006))
        mon.scan_once()
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (30, 3),
                         "跨边界消息的后续行不再重复计")

    def test_straddling_message_is_removed_from_post_restore_delta(self):
        self.split_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (110, 11),
                         "重算前：旧值加上重启后新增")
        job = mon.usage_recount_queue.get_nowait()
        self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        self.assertEqual(sess.tokens,
                         {"input": 30, "output": 6, "cache_read": 90, "cache_creation": 0})
        self.assertEqual(sess.assistant_msgs, 3)
        self.append(self.legacy_line("m2", "f", 1_700_000_006))
        mon.scan_once()
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (30, 3))

    def test_legacy_entry_stays_frozen_until_recount_applies(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        mon.save_scan_cache()
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        saved = saved[str(self.transcript)]["session"]
        self.assertNotIn("usage_v", saved, "重算完成前沿用旧条目")
        self.assertEqual(saved["assistant_msgs"], 9)
        job = mon.usage_recount_queue.get_nowait()
        self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        mon.save_scan_cache()
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
        saved = saved[str(self.transcript)]["session"]
        self.assertEqual(saved["usage_v"], config.USAGE_VERSION)
        self.assertEqual((saved["tokens"]["input"], saved["assistant_msgs"]), (20, 2))

    def test_recount_leaves_session_untouched_on_abort_and_gives_up_on_read_error(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        job = mon.usage_recount_queue.get_nowait()
        self.assertFalse(mon._apply_usage_recount(job, usage.RECOUNT_ABORTED))
        self.assertEqual(sess.usage_v, 1, "服务关闭时不改动会话，下次重来")
        self.assertFalse(mon._apply_usage_recount(job, None))
        self.assertEqual(sess.usage_v, config.USAGE_VERSION, "读取失败：放弃校正但推进版本")
        self.assertEqual(sess.tokens["input"], 90, "旧值保留")

    def test_recount_skips_session_reset_by_truncation(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        fresh = monitor.Session("sid-1", self.transcript)   # 模拟截断重置换出的新会话
        mon.sessions[str(self.transcript)] = fresh
        job = mon.usage_recount_queue.get_nowait()
        self.assertFalse(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        self.assertIs(mon.sessions[str(self.transcript)], fresh)
        self.assertEqual((fresh.tokens["input"], mon.usage_recounted), (0, 0))

    def test_background_worker_corrects_legacy_session(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        self.addCleanup(mon.shutdown_event.set)
        mon.scan_once()
        mon.usage_recount_queue.join()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (20, 2))
        self.assertEqual((sess.usage_v, mon.usage_recounted), (config.USAGE_VERSION, 1))

    def test_truncated_legacy_cache_reparses_from_scratch(self):
        self.legacy_setup()
        # 文件被换成更短的新内容：旧条目的 offset 比文件还长
        self.write([self.user_line("new", 1_700_000_009),
                    self.legacy_line("m9", "z", 1_700_000_010)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.assistant_msgs), (10, 1))
        self.assertEqual((sess.usage_v, mon.usage_recounted),
                         (config.USAGE_VERSION, 0))
        self.assertTrue(mon.usage_recount_queue.empty(), "截断分支不登记重算")

    def test_straddling_sidechain_line_does_not_reduce_message_count(self):
        # 旧格式的主转录里夹着内联 sidechain 行：它本就不计 assistant_msgs，
        # 被缓存边界劈开时只扣用量，不能把消息数也扣掉
        def side(text, epoch):
            line = self.legacy_line("s1", text, epoch)
            line["isSidechain"] = True
            return line
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001),
                    side("x", 1_700_000_002)])
        self.write_legacy_cache()
        self.append(side("y", 1_700_000_003))
        self.append(self.legacy_line("m3", "e", 1_700_000_004))
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
        sess = mon.by_sid("sid-1")
        self.assertEqual((sess.tokens["input"], sess.subagent_tokens["input"],
                          sess.assistant_msgs), (100, 10, 10), "重算前")
        job = mon.usage_recount_queue.get_nowait()
        self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
        # 主链：区域内的 m1 加重启后的 m3；子代理 s1 被边界劈开，只算一次
        self.assertEqual((sess.tokens["input"], sess.subagent_tokens["input"]), (20, 10))
        self.assertEqual(sess.assistant_msgs, 2, "主链消息 m1 与 m3 各一条")
```

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -v`
Expected: 新增的 7 个用例 FAIL 或 ERROR（`usage_recount_inline` 属性不存在；`tokens` 仍是 90）

- [x] **Step 3: `Monitor.__init__` 加重算状态**

在扫描缓存相关属性之后加：`self.usage_recount_inline = False`、`self.usage_recount_queue = queue.Queue()`、
`self.usage_recount_thread = None`、`self.usage_recount_thread_lock = threading.Lock()`、
`self.usage_recounted = 0`，带一行注释说明用途。

- [x] **Step 4: 登记任务（`_scan_path_locked` 的缓存命中分支）**

在 `sess = self._restore_or_new(...)` 且会话登记进 `self.sessions` 之后加：
`if sess.usage_v != config.USAGE_VERSION: self._schedule_usage_recount(sess, entry["offset"])`。
截断分支（`size < entry["offset"]`）不动。

- [x] **Step 5: 实现重算的登记、线程与应用**

- `_schedule_usage_recount`：在 `sess.usage_lock` 内拍基线快照并组 `job`；`usage_recount_inline`
  为真时直接调 `_run_usage_recount(job)`，否则入队后调 `_start_usage_recount_thread()`。
- `_start_usage_recount_thread`：在 `usage_recount_thread_lock` 内只启动一次（`daemon=True`，
  线程名 `usage-recount`）；线程闲置退出后再有登记时重新启动（判断 `is_alive()`，不能只看是否为 `None`）。
- `_usage_recount_worker`：循环 `queue.get(timeout=1)`；连续约 10 秒取不到任务才退出（首轮扫描会跨
  多个轮次登记任务，不能一空就退），退出前若本次运行校正过就打印 `[usage] 已校正 N 个旧会话的用量`
  （N 取累计值 `self.usage_recounted`）；`shutdown_event` 置位即退出；每个任务在 `finally` 里
  `task_done()`，异常只打印 `[usage] 重算失败 (<path>): <e>`。
- `_run_usage_recount(job)`：调用 `usage.recount(path, limit, is_subagent=sess.is_subagent,
  should_stop=self.shutdown_event.is_set, pause=self.shutdown_event.wait)` 再交给
  `_apply_usage_recount`。
- `_apply_usage_recount` 的算法（签名与测试定不出来）：

```python
    def _apply_usage_recount(self, job, result):
        """把重算结果并回会话；返回是否实际校正了数字。"""
        sess, path, limit, base = job
        key = str(path)
        if result is usage.RECOUNT_ABORTED:
            return False
        with self.lock:
            if self.sessions.get(key) is not sess or sess.usage_v == config.USAGE_VERSION:
                return False
            if result is None:
                # 读取失败：放弃校正但推进版本，避免该条目的缓存被永久冻结
                sess.usage_v = config.USAGE_VERSION
                self.cache_dirty = True
                return False
            with sess.usage_lock:
                carried, msgs = sess.usage_seen.merge_tail(result["tail"])
                for i, name in enumerate(usage.CHANNELS):
                    sess.tokens[name] = max(0, result["tokens"][name]
                        + sess.tokens[name] - base["tokens"][name] - carried["tokens"][i])
                    sess.subagent_tokens[name] = max(0, result["subagent_tokens"][name]
                        + sess.subagent_tokens[name]
                        - base["subagent_tokens"][name] - carried["subagent_tokens"][i])
                sess.assistant_msgs = max(0, result["assistant_msgs"]
                    + sess.assistant_msgs - base["assistant_msgs"] - msgs)
            sess.usage_v = config.USAGE_VERSION
            self.usage_recounted += 1
            self.cache_dirty = True
            return True
```

- [x] **Step 6: `save_scan_cache` 冻结旧版本条目**

在循环开头（跳过不缓存的子代理之后）加：`sess.usage_v != config.USAGE_VERSION` 时沿用
`self.scan_cache_entries.get(key)` 的旧条目并 `continue`；找不到旧条目就不写这一条。
带两行注释：重算完成前不推进 offset，中途退出下次仍从干净的旧条目重来。

- [x] **Step 7: 运行测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`
Expected: OK

- [x] **Step 8: 在真实转录上做只读冒烟**

Run:

```bash
uv run python - <<'PY'
import json, pathlib
from claude_sessions import usage
cache = json.loads((pathlib.Path.home() / ".claude/claude-sessions/scan-cache.json").read_text(encoding="utf-8"))
ok = bad = 0
for path, entry in cache["files"].items():
    try:
        ok += usage.recount(path, entry["offset"]) is not None
    except Exception as e:
        bad += 1
        print("失败", path, e)
print("条目", len(cache["files"]), "可重算", ok, "异常", bad)
PY
```

Expected: `异常 0`；`可重算` 等于条目数（文件已被 Claude 清理的个别条目除外）。这一步不写任何文件。

- [x] **Step 9: 更新文档**

`CLAUDE.md` 的"关键设计决策"里，在"双时钟"条目之后加一条：

```markdown
- **用量按消息去重**：Claude Code 把同一条 assistant 消息按 content block 写成多行、每行带一份
  相同的 `usage`，`handle_line` 按 `message.id` 只计一次（`claude_sessions/usage.py`；同一 id
  数值变大时只补差值，`<synthetic>` 与 `isApiErrorMessage` 不计，没有 id 的行各算一次），每个会话
  只记最近 `config.USAGE_SEEN_LIMIT` 个 id 并随扫描缓存落盘。sidechain 行进 `subagent_tokens`，
  `tokens` 只算主对话（子代理自身转录仍记在 `tokens`）；`assistant_msgs` 同样按消息计。
  旧缓存条目没有 `usage_v`：恢复后由后台线程把缓存 offset 之前的 usage 重算一遍一次性校正
  （跨缓存边界的消息从增量里扣掉、尾部 id 并入 `usage_seen`），完成前 `save_scan_cache`
  沿用旧条目，读取失败则直接标记版本以免条目被永久冻结；测试用 `usage_recount_inline` 同步执行。
```

把本计划开头列的三处细化写回 spec：解析一节补"没有 `usage` 的 assistant 行计消息数、用量按 0"；
测试一节把 `tests/test_api_projection.py` 换成 `tests/test_session_state.py` 并加上 `tests/test_usage.py`；
前端一节补"会话卡与概览摘要的输出 X tok 也含子代理"。

- [x] **Step 10: 提交**

```bash
git add claude_sessions/core.py tests/test_scan_cache.py CLAUDE.md docs/superpowers/specs/2026-12-06-token-usage-dedupe-design.md
git commit -m "fix: 旧扫描缓存的用量由后台重算校正"
```

---

### Task 4: 前端显示子代理用量

**Files:**
- Modify: `templates/index.html`（`fmtTok` 之后、`groupByProject` 约 2078 行、`#tokchip` 约 1736 行、
  会话卡约 2260 行、`infoHtml` 约 2277 行、`overviewSummary` 约 2305 行）
- Modify: `CLAUDE.md`（"前端"一节）
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: 会话详情与列表项上的 `subagent_tokens`（没有该字段时按 0 处理，兼容旧服务端）。
- Produces: `agentTokens(d) -> {has: bool, input: string, output: string, cache_read: string}`、
  `sessionOutput(s) -> number`。

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
test('子代理用量：上下文提示与概览列出子代理，全为 0 时不显示', () => {
  const b = boot();
  b.run('convState.detail={state:"idle",subagents:[]}');
  b.run('applySessionDetail({id:"sid",state:"idle",context_tokens:12000,tokens:{input:100,output:200,cache_read:50},' +
    'subagent_tokens:{input:1000,output:3000,cache_read:0},subagents:[],tasks:[]})');
  assert.match(b.node('tokchip').title, /子代理 输入 1\.0k 输出 3\.0k 缓存读 0$/);
  assert.match(b.node('overviewwrap').innerHTML, /子代理 输入 <b>1\.0k<\/b> 输出 <b>3\.0k<\/b> 缓存读 <b>0<\/b>/);
  const none = boot();
  none.run('convState.detail={state:"idle",subagents:[]}');
  none.run('applySessionDetail({id:"sid",state:"idle",context_tokens:12000,tokens:{input:100,output:200,cache_read:50},' +
    'subagent_tokens:{input:0,output:0,cache_read:0},subagents:[],tasks:[]})');
  assert.doesNotMatch(none.node('tokchip').title, /子代理/);
  assert.doesNotMatch(none.node('overviewwrap').innerHTML, /子代理 输入/);
});

test('输出口径：概览摘要与项目输出合计都是主对话加子代理', () => {
  const b = boot();
  assert.match(b.run('overviewSummary({tokens:{output:200},subagent_tokens:{output:3000}})'), /输出 3\.2k tok/);
  assert.match(b.run('overviewSummary({tokens:{output:200}})'), /输出 200 tok/);
  const list = boot(frontendFetch);
  list.run('sessions=[{id:"a",title:"A",project:"/p",state:"idle",tokens:{output:10},subagent_tokens:{output:5}},' +
    '{id:"b",title:"B",project:"/p",state:"idle",tokens:{output:20}}]; navigate({project:"/p",session:null})');
  // listmeta 沿用现有格式“<项目路径> · <N> 会话 · 输出合计 X tok”，只核对合计
  assert.match(list.node('listmeta').textContent, /输出合计 35 tok/);
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 两个新用例 FAIL（`tokchip.title` 不含"子代理"；输出合计是 30）

- [x] **Step 3: 实现**

- `fmtTok` 之后加 `agentTokens(d)`（三个通道任一大于 0 才 `has`，数值经 `fmtTok`）与
  `sessionOutput(s)`（`tokens.output + subagent_tokens.output`）。
- `#tokchip` 的 `title` 末尾在 `has` 时追加 ` · 子代理 输入 X 输出 Y 缓存读 Z`。
- `infoHtml` 的 token 行末尾在 `has` 时追加 ` 子代理 输入 <b>X</b> 输出 <b>Y</b> 缓存读 <b>Z</b>`。
- 会话卡、`overviewSummary`、`groupByProject` 的"输出"都改用 `sessionOutput`。

- [x] **Step 4: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 5: 更新 `CLAUDE.md`**

"前端"一节里找到"模型行内的 `#tokchip` 显示上下文 token，点击展开概览"，把这一句改为
"模型行内的 `#tokchip` 显示上下文 token（悬停提示与详情概览另列子代理用量），点击展开概览"。

- [x] **Step 6: 提交**

提交前对照最终代码，把执行中出现的偏差写回本计划文件，并勾选已完成的步骤。

```bash
git add templates/index.html tests/test_frontend_controls.js CLAUDE.md docs/superpowers/plans/2026-12-06-token-usage-dedupe.md
git commit -m "feat: 看板显示子代理用量，输出口径统一为主对话加子代理"
```

---

## 收尾核对

- 全部测试：`PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v` 与
  `node --test tests/test_frontend_controls.js` 都通过。
- 重启一次真实服务：启动日志出现 `[usage] 已校正 N 个旧会话的用量`，N 与
  `scan-cache.json` 里的旧条目数一致；任选一个长会话，详情里"消息 N/M"的 M 明显小于
  修复前，`#tokchip` 悬停提示与第 1 批实测口径一致。

## 实施说明（2026-12-06）

按用户指定的方式执行：后端由一个子代理按 Task 1–3 顺序实施，Task 4 由另一个子代理与第 2 批并行
实施，各自只跑本任务的测试；全部落地后集中测试、修复，不走逐任务审查。提交依次为 `3425067`、
`ad970a4`、`c3c2a53`、`dd5ff0c`，集中审查后的修正为 `37c5b3a`，文档单独提交。

### 与原计划的偏差（上面的代码块已改成最终版本）

1. **重复 id 的记录取最大值**：原测试期望 `(5, 8, 0, 0)`，对应"记录换成该行数值"；正文写的是
   "把差值累加进记录"。取最大值才保证同一消息累计进来的正好是它最终的用量（数值先降后升时不多计），
   实现与测试都按此订正为 `(5, 7, 0, 0)`。`merge_tail` 相应改为只扣两半里较小的部分，跨缓存边界的
   消息按较大值计一次。
2. `for mid, _ in seen.items` 对有序字典迭代得到的是键，无法解包，改为 `seen.items.items()`。
3. `legacy_setup` 原来两行都是 `m1`，按去重应是 `(10, 1)`，与期望的 `(20, 2)` 矛盾；把第二行改成
   `m2`（两条不同消息）。
4. 子代理会话自身转录的 `assistant_msgs` 按行上原始的 `isSidechain` 判断，维持 0（设计文档"明确不做"）。
5. `handle_line` 的上下文 token 改用去重时清洗过的数值：类型异常的用量原先会在累加后、算 `ctx` 时
   抛 `TypeError`，这一行余下的处理被跳过。新增用例
   `test_malformed_usage_numbers_are_zero_and_do_not_break_the_line`。
6. 重算线程连续约 10 秒取不到任务才退出（首轮扫描跨多个轮次登记任务），汇总行打印累计数。
7. `listmeta` 是"`<项目路径>` · `<N>` 会话 · 输出合计 X tok"的现有格式，断言由精确相等改为匹配。
8. 文档改动（`CLAUDE.md`、设计文档回写、本文件的勾选）不由子代理完成，统一放在最后的文档提交里。

### 集中测试记录

- 全量后端单测 394 个通过（基线 364）；前端 189 个通过（基线 179）。
- 只读核对真实扫描缓存：286 个条目里 273 个可重算（13 个转录已被清理），
  `usage.recount` 与一份独立的逐行实现逐条目比较，0 处不一致、0 异常，两种实现合计 20 秒。
  去重后合计：输入是旧值的 1/2.55、输出 1/3.74、缓存读 1/2.32、消息数 1/2.35。
- 隔离实例演练（缓存复制一份、转录经目录联接只读）：迁移进行到 6 秒时硬杀，缓存里 3 个条目已校正、
  270 个仍是冻结的旧条目；重启后 25 秒全部校正完，日志 `[usage] 已校正 270 个旧会话的用量`；
  271 个会话的接口数字与独立实现完全一致（另 2 个是演练期间仍在增长的会话）；再次重启不再重算、
  数字不变。缓存文件 4.69 MB → 5.09 MB，`usage_seen` 最长 32 条。
- 没有在用户正在运行的 8765 实例上重启验证：真实的 `~/.claude/claude-sessions/scan-cache.json`
  仍是旧格式，等用户重启时才会迁移，预期日志为 `[usage] 已校正 273 个旧会话的用量`（13 个已删除
  转录的旧条目会在首次落盘时丢弃）。

### 实施中发现的事实（影响"子代理用量"的预期）

本机 273 个主转录的已缓存部分里**没有任何内联的 sidechain 行**：当前版本的 CLI 把子代理对话存成
独立转录（`<parent>/subagents/agent-*.jsonl`，本机 2340 个、4.67 GB）。所以 `subagent_tokens`
在这批数据上恒为 0，看板的"子代理 输入 …"不会出现；把独立子代理转录的用量并入父会话需要另外
设计（留待第 3 批"用量与缓存命中率面板"决定）。

### 审查后补充（2026-12-06，`/review-session-plan`）

9. `merge_tail` 报出的 `msgs` 原先把跨边界的 sidechain 行也算进去，而 sidechain 行本就不计
   `assistant_msgs`，会让含内联 sidechain 行的旧格式主转录消息数少 1。改为只数主链消息，新增用例
   `test_straddling_sidechain_line_does_not_reduce_message_count`（本机数据没有内联 sidechain 行，
   实际未触发）。
10. 重算失败的日志带上异常类名。
- 并发探针：5 组试验里后台重算在第 6–12 次追加时应用，同时轮询线程持续追加（消息劈成两次写入、
  夹内联 sidechain 行、旧缓存偏移切在行中间），最终累计值与整份文件的独立重算全部一致。
- 另用探针确认：重算线程空闲约 10 秒退出、再次登记能重启、出错任务不影响出队、关闭后退出。
- 后端单测增至 395 个。

### 后续

审查修复（独立子代理转录的用量并入父会话、重算读失败重试、`usage_seen.hold`、重算线程空闲时间
可测、`fmtTok` 的 B 单位）单独成文：`docs/superpowers/specs|plans/2026-12-06-review-fixes*.md`。
本文件里"`subagent_tokens` 在这批数据上恒为 0"的说法自此过时——它现在是内联行与全部子代理
转录之和。
