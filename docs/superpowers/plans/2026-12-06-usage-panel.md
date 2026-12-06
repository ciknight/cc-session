# 用量与缓存命中率面板 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 看板新增"用量"页面，按天、模型、项目汇总四个通道与缓存命中率；数字与 `tokens` 同一套去重与重启恢复，转录被清理后汇总仍保留。

**Architecture:** 每条可计的 assistant 行在解析时按"本地日期|模型"进一个小计数桶，随会话状态（主转录在 `Session.usage_buckets`，子代理转录在 `AgentUsage.buckets`）落盘；`GET /usage/stats` 把所有桶加上历史文件汇总成三张表；前端 `/usage` 视图用"表格 + 行内细分段条"呈现。用量版本升到 3，没有桶的旧条目走已有的后台重算补出桶。

**Tech Stack:** Python 标准库；现有自包含 SPA（无框架、无图表库）。

**Spec:** `docs/superpowers/specs/2026-12-06-usage-panel-design.md`

## Global Constraints

- 只用 Python 标准库；`config` 常量在使用处一律 `config.X` 访问；锁顺序只能是 `mon.lock` →
  `sess.usage_lock`。
- `USAGE_VERSION = 3`；扫描缓存的 `CACHE_VERSION` 保持 1。
- 桶键是 `"本地日期|模型"`（`YYYY-MM-DD`，缺失记 `?`），值是
  `[input, output, cache_read, cache_creation, messages]`。
- 恒等式：主会话各桶四通道之和 = `tokens + subagent_tokens`，各桶 `messages` 之和 = `assistant_msgs`；
  `AgentUsage` 各桶四通道之和 = `tokens`（已封口的部分）。
- 前端零依赖；图表只用设计里列出的颜色与尺寸（三段条 8px 高、段间 2px、无坐标轴）。
- 代码注释与文档用中文；提交信息用中文 conventional commit，末尾加
  `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

规格隐含、但容易被漏掉的输入，每条都钉在负责它的任务上：

1. **消息跨午夜、模型名或时间戳缺失**：按本地日期分桶，缺失记 `?`，不能抛错——Task 1。
2. **补桶时跨缓存边界的那条消息**：轮询线程和重算各计了一次，桶里只能留一次——Task 2。
3. **已去重但没有桶的条目（`usage_v == 2`）**：重算后总数一字不变，只多出桶——Task 2。
4. **转录清理后反复启动**：历史文件里同一条只并一次，报表不翻倍——Task 3。
5. **面板打开时后端还在补算**：标"统计中"，重新取数不闪骨架屏——Task 4。

---

### Task 1: `usage.py` 的桶、桶键与 `AgentUsage` 的桶

**Files:**
- Modify: `claude_sessions/usage.py`
- Test: `tests/test_usage.py`

**Interfaces:**
- Produces（后续任务都用这些名字）：
  - `bucket_key(epoch, model) -> str`：`epoch` 是已解析的秒数（`None` 记 `?`），日期用 `time.localtime`。
  - `buckets_to_list(mapping) -> list`（`[[键, 四通道, messages], …]`，按键排序）与
    `buckets_from_list(items) -> dict`（只收键为非空字符串、后跟 5 个非负整数的条目）。
  - `UsageSeen.record(mid, values, side, key=None)`：记录变成 `[input, output, cache_read,
    cache_creation, side, key]`（6 个元素）；`to_list()` 只在 `key` 不是 `None` 时带第 7 个元素；
    `from_list` 同时接受 6 个和 7 个元素的条目；`merge_tail` 并入后保留本侧记录的键。
  - `carried_buckets(seen, tail) -> dict`：跨缓存边界的消息在桶里已被轮询线程计入的量，
    与 `merge_tail` 的 `carried` 同口径（每通道取两半较小值；sidechain 行没有消息数可扣）。
  - `recount(...)` 的返回多一个 `"buckets"`（列表形式）；`tail` 的条目带键。
  - `AgentUsage(offset=0, tokens=(0, 0, 0, 0), buckets=None, has_buckets=True)`：新属性 `buckets`
    （dict）、`has_buckets`、`open_key`；`feed(line_start, line_end, mid, values, meta=None)`，
    `meta` 是 `(行时间戳字符串, 模型)`；新方法 `bucket_list()` 与 `pending_row()`（未封口消息的
    `(桶键, [*open, 1])`，没有则 `None`）。`to_list` 每份落盘 8 个元素
    `[name, offset, 四通道, buckets, open]`，`open` 是未封口消息的 `[桶键, 四通道]` 或 `None`；
    `from_list` 接受 6 个元素（旧格式，`has_buckets=False`）、7 个（没有 `open`）或 8 个。
    恢复出的未封口消息把 `open_id` 记成哨兵 `_UNKNOWN_OPEN`，重读到的第一行属于它。
  - `scan_usage_lines` 交给 `feed` 的第 5 个参数是 `meta`。

- [x] **Step 1: 写失败的测试**

`tests/test_usage.py` 顶部加 `import time`，在 `UsageSeenTests` 之后追加：

```python
class UsageBucketTests(unittest.TestCase):
    def setUp(self):
        # 日期按 UTC 折算，断言不依赖运行机器的时区
        local = patch.object(usage.time, "localtime", time.gmtime)
        local.start()
        self.addCleanup(local.stop)

    def test_bucket_key_is_local_day_and_model(self):
        self.assertEqual(usage.bucket_key(1_700_000_001, "gpt-6.2-sol"), "2023-11-14|gpt-6.2-sol")
        self.assertEqual(usage.bucket_key(None, "m"), "?|m")
        self.assertEqual(usage.bucket_key(1_700_000_001, None), "2023-11-14|?")
        self.assertEqual(usage.bucket_key(1_700_000_001, ""), "2023-11-14|?")

    def test_seen_keeps_bucket_key_per_message(self):
        seen = usage.UsageSeen()
        self.assertEqual(seen.record("a", (10, 2, 30, 4), False, "2023-11-14|m"), (10, 2, 30, 4))
        self.assertEqual(seen.record("a", (12, 2, 30, 4), False), (2, 0, 0, 0))
        self.assertEqual(seen.to_list(), [["a", 12, 2, 30, 4, 0, "2023-11-14|m"]])
        # 旧格式（6 个元素）照常恢复：没有键
        old = usage.UsageSeen.from_list([["b", 5, 0, 0, 0, 0]])
        self.assertEqual((old.to_list(), old.items["b"][5]), ([["b", 5, 0, 0, 0, 0]], None))
        # 键不是字符串的条目丢掉键、留下记录
        new = usage.UsageSeen.from_list([["c", 1, 1, 1, 1, 1, "2023-11-15|k"], ["d", 1, 1, 1, 1, 1, 7]])
        self.assertEqual(new.to_list(), [["c", 1, 1, 1, 1, 1, "2023-11-15|k"], ["d", 1, 1, 1, 1, 1]])

    def test_carried_buckets_follow_the_scan_side_key(self):
        seen = usage.UsageSeen(limit=8)
        # m9 跨缓存边界：区域里那一半较小；s1 是跨边界的 sidechain 行，没有消息数可扣
        seen.record("m9", (8, 2, 0, 0), False, "2023-11-14|a")
        seen.record("m10", (7, 2, 0, 0), False, "2023-11-15|a")
        seen.record("s1", (5, 1, 0, 0), True, "2023-11-14|b")
        tail = [["m9", 5, 1, 0, 0, 0], ["s1", 5, 1, 0, 0, 1]]
        self.assertEqual(usage.carried_buckets(seen, tail),
                         {"2023-11-14|a": [5, 1, 0, 0, 1], "2023-11-14|b": [5, 1, 0, 0, 0]})
        seen.merge_tail(tail)
        self.assertEqual(seen.items["m9"][5], "2023-11-14|a", "并入后仍留着键：后续补的差值进同一个桶")
        self.assertEqual(usage.carried_buckets(seen, tail),
                         {"2023-11-14|a": [5, 1, 0, 0, 1], "2023-11-14|b": [5, 1, 0, 0, 0]})

    def test_bucket_list_roundtrip_drops_malformed(self):
        self.assertEqual(usage.buckets_to_list({"b|x": [1, 2, 3, 4, 5], "a|y": [0, 0, 0, 0, 0]}),
                         [["a|y", 0, 0, 0, 0, 0], ["b|x", 1, 2, 3, 4, 5]])
        self.assertEqual(usage.buckets_from_list([
                ["k", 1, 2, 3, 4, 5], "bad", ["k2", 1, 2, 3, 4], ["k3", -1, 0, 0, 0, 0],
                ["", 1, 2, 3, 4, 5], [7, 1, 2, 3, 4, 5], ["k4", 1, 2, 3, 4, True]]),
            {"k": [1, 2, 3, 4, 5]})
        self.assertEqual(usage.buckets_from_list(None), {})
```

`RecountTests` 追加：

```python
    def test_recount_returns_buckets_that_sum_to_totals(self):
        dated = assistant("c", (1, 1, 0, 0))
        dated["timestamp"] = "2023-11-14T22:13:21Z"
        dated["message"]["model"] = "kimi"
        self.write([
            {"type": "user", "message": {"content": "hi"}},
            assistant("a", (10, 1, 100, 0)), assistant("a", (10, 1, 100, 0)),
            assistant("s1", (50, 5, 0, 0), sidechain=True),
            assistant("b", (20, 2, 0, 5)), dated,
        ])
        with patch.object(usage.time, "localtime", time.gmtime):
            result = usage.recount(self.path, self.path.stat().st_size)
        self.assertEqual(result["buckets"], [
            ["2023-11-14|kimi", 1, 1, 0, 0, 1],
            ["?|m", 80, 8, 100, 5, 2],       # a（两行一条消息）、s1（sidechain，不计消息数）、b
        ], "按键排序；没有时间戳与模型名的行各记 ?")
        for i, name in enumerate(usage.CHANNELS):
            self.assertEqual(sum(row[i + 1] for row in result["buckets"]),
                             result["tokens"][name] + result["subagent_tokens"][name])
        self.assertEqual([row[0] for row in result["tail"]], ["a", "s1", "b", "c"])
        self.assertEqual(result["tail"][0], ["a", 10, 1, 100, 0, 0, "?|m"])
        self.assertEqual(result["tail"][-1], ["c", 1, 1, 0, 0, 0, "2023-11-14|kimi"], "尾部的 id 带着桶键")
```

`AgentUsageTests` 追加（并把 `test_state_roundtrip_drops_malformed` 里对 `listed` 的期望
改成 8 个元素——末尾是空列表 `[]` 和 `None`）：

```python
    def test_sealed_messages_fill_buckets_and_open_one_waits(self):
        with patch.object(usage.time, "localtime", time.gmtime):
            au = usage.AgentUsage()
            au.feed(0, 100, "X", (10, 1, 5, 0), ("2023-11-14T22:13:21Z", "gpt"))
            au.feed(100, 200, "X", (12, 1, 5, 0), ("2023-11-14T22:13:22Z", "gpt"))
            au.feed(200, 300, "Y", (20, 2, 0, 0), ("2023-11-15T01:00:00Z", "glm"))
            au.feed(300, 350, None, (3, 3, 3, 3), ("2023-11-15T01:00:05Z", "glm"))
        self.assertEqual(au.buckets, {"2023-11-14|gpt": [12, 1, 5, 0, 1], "2023-11-15|glm": [23, 5, 3, 3, 2]},
                         "X 在 Y 开始时封口；Y 在没有 id 的那一行到来时封口，没有 id 的行自己立即封口")
        self.assertEqual(au.total(), [35, 6, 8, 3])
        self.assertEqual(au.bucket_list(),
                         [["2023-11-14|gpt", 12, 1, 5, 0, 1], ["2023-11-15|glm", 23, 5, 3, 3, 2]])

    def test_buckets_survive_restart_without_double_count(self):
        lines = [
            (0, 100, "X", (12, 1, 5, 0), ("2023-11-14T22:13:21Z", "gpt")),
            (100, 200, "X", (10, 1, 5, 0), ("2023-11-14T22:13:22Z", "gpt")),
            (200, 300, "Y", (20, 2, 0, 0), ("2023-11-15T01:00:00Z", "glm")),
            (300, 350, None, (3, 3, 3, 3), ("2023-11-15T01:00:05Z", "glm")),
            (350, 500, "Z", (7, 8, 9, 10), ("2023-11-15T02:00:00Z", "glm")),
        ]
        with patch.object(usage.time, "localtime", time.gmtime):
            whole = usage.AgentUsage()
            for line in lines:
                whole.feed(*line)
            for cut in range(len(lines) + 1):
                au = usage.AgentUsage()
                for line in lines[:cut]:
                    au.feed(*line)
                state = au.state()
                restarted = usage.AgentUsage(state[0], state[1:], au.buckets)
                for line in lines:
                    if line[0] >= state[0]:
                        restarted.feed(*line)
                self.assertEqual((restarted.buckets, restarted.state()),
                                 (whole.buckets, whole.state()), f"在第 {cut} 行之后落盘")

    def test_old_state_without_buckets_is_flagged_for_reread(self):
        old = usage.AgentUsage.from_list([["agent-a.jsonl", 50, 5, 0, 0, 0]])
        self.assertIs(old["agent-a.jsonl"].has_buckets, False, "旧格式（6 个元素）：需要整份重读")
        listed = usage.AgentUsage.to_list({"agent-a.jsonl": usage.AgentUsage(
            50, (5, 0, 0, 0), {"2023-11-14|gpt": [5, 0, 0, 0, 1]})})
        self.assertEqual(listed, [["agent-a.jsonl", 50, 5, 0, 0, 0,
                                   [["2023-11-14|gpt", 5, 0, 0, 0, 1]], None]])
        new = usage.AgentUsage.from_list(listed + [["agent-b.jsonl", 1, 2, 3, 4, 5, "bad"]])
        self.assertEqual(set(new), {"agent-a.jsonl"})
        self.assertIs(new["agent-a.jsonl"].has_buckets, True)
        self.assertEqual(new["agent-a.jsonl"].buckets, {"2023-11-14|gpt": [5, 0, 0, 0, 1]})

    def test_open_message_is_persisted_for_reports(self):
        # 未封口的那条消息不在桶里，但报表与历史都要算上它：随状态落盘，重启后不必重读就能报出
        with patch.object(usage.time, "localtime", time.gmtime):
            au = usage.AgentUsage()
            au.feed(0, 100, "X", (10, 1, 5, 0), ("2023-11-14T22:13:21Z", "gpt"))
            au.feed(100, 200, "X", (12, 1, 5, 0), ("2023-11-14T22:13:22Z", "gpt"))
            au.feed(200, 300, "Y", (20, 2, 0, 0), ("2023-11-15T01:00:00Z", "glm"))
        self.assertEqual(au.pending_row(), ("2023-11-15|glm", [20, 2, 0, 0, 1]))
        listed = usage.AgentUsage.to_list({"agent-a.jsonl": au})
        self.assertEqual(listed, [["agent-a.jsonl", 200, 12, 1, 5, 0,
                                   [["2023-11-14|gpt", 12, 1, 5, 0, 1]], ["2023-11-15|glm", 20, 2, 0, 0]]])
        with patch.object(usage.time, "localtime", time.gmtime):
            restored = usage.AgentUsage.from_list(listed)["agent-a.jsonl"]
            self.assertEqual(restored.pending_row(), ("2023-11-15|glm", [20, 2, 0, 0, 1]),
                             "重启后不必重读就能报出未封口的消息")
            self.assertEqual(restored.total(), [32, 3, 5, 0])
            # 重读到的第一行属于这条未封口消息：不会把恢复出来的那条封口再计一次
            restored.feed(200, 300, "Y", (20, 2, 0, 0), ("2023-11-15T01:00:00Z", "glm"))
            restored.feed(300, 400, "Y", (25, 2, 0, 0), ("2023-11-15T01:00:01Z", "glm"))
        self.assertEqual((restored.total(), restored.buckets),
                         ([32, 3, 5, 0], {"2023-11-14|gpt": [12, 1, 5, 0, 1]}))
        self.assertEqual(restored.pending_row(), ("2023-11-15|glm", [25, 2, 0, 0, 1]))

    def test_copy_carries_buckets_independently(self):
        with patch.object(usage.time, "localtime", time.gmtime):
            au = usage.AgentUsage()
            au.feed(0, 100, "X", (10, 1, 5, 0), ("2023-11-14T22:13:21Z", "gpt"))
            dup = au.copy()
            dup.feed(100, 200, "Y", (1, 1, 1, 1), ("2023-11-14T22:13:23Z", "gpt"))
        self.assertEqual((au.buckets, au.open_key), ({}, "2023-11-14|gpt"), "原对象没动")
        self.assertEqual(dup.buckets, {"2023-11-14|gpt": [10, 1, 5, 0, 1]})
```

`ScanUsageLinesTests.test_scan_usage_lines_feeds_countable_lines_and_leaves_partial_line` 里
三处对 `got` 的期望末尾各多一个 `(None, "m")`（`assistant()` 辅助函数没有时间戳、模型是 `m`），
例如 `[(first_end, second_end, "m1", (10, 1, 0, 0), (None, "m"))]`。

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage -v`
Expected: 新用例 ERROR（`bucket_key` 等不存在），改过期望的用例 FAIL

- [x] **Step 3: 实现**

- 顶部 `import time`，并 `from . import config, util`（`util._parse_iso` 把行时间戳解析成秒数）。
- `bucket_key`：`time.strftime("%Y-%m-%d", time.localtime(epoch))`，`epoch` 为假时日期记 `?`；
  模型不是非空字符串记 `?`。
- `_line_record` 返回 `(mid, values, side, obj.get("timestamp"), message.get("model"))`。
- `UsageSeen.record` 的新记录是 `[*values, side, key]`；`to_list` 仅在 `key is not None` 时带第 7 个
  元素；`from_list` 接受长度 6 或 7（第 7 个不是字符串就当 `None`）；`merge_tail` 先把区域记录
  补齐到 6 个元素，本侧记录有键时覆盖过去。
- `carried_buckets`：`region = {item[0]: item[1:5] for item in tail}`；遍历 `seen.items`，
  `mid` 既在区域里、记录又有键时，按 `min(rec[i], region[mid][i])` 累加到 `rec[5]` 的桶，
  `rec[4]` 为 0 时该桶 `messages` 加 1。
- `recount`：新消息的键是 `bucket_key(util._parse_iso(ts), model)` 并传给 `record`；重复行的键取
  `seen.items[mid][5]`。`delta` 四通道加进该键的桶，新消息且非原始 sidechain 行时 `messages` 加 1。
- `AgentUsage`：`buckets`、`has_buckets`、`open_key`；`_seal()` 把未封口消息加进 `open_key` 的桶
  （`messages` 加 1）后清空 `open_key`；`feed` 打开新消息时由 `meta` 算 `open_key`（`meta` 为空
  则是 `None`，不进桶）；`bucket_list()` 即 `buckets_to_list(self.buckets)`；`pending_row()` 见
  Interfaces；`to_list` 每份 `[name, *state(), bucket_list(), open]`（有未封口消息且有键时
  `open = [open_key, *open]`，否则 `None`）；`from_list` 见 Interfaces——恢复出的未封口消息
  `open_id` 记成 `_UNKNOWN_OPEN`，`feed` 遇到它先把这一行认作同一条消息（换上 id、取最大）再
  返回；`copy()` 深拷贝桶并带上 `open_key`、`open_id`、`has_buckets`。
- `buckets_to_list` / `buckets_from_list`：宽松解析，同 `UsageSeen.from_list` 的写法。
- `scan_usage_lines`：`feed(base, end, rec[0], rec[1], (rec[3], rec[4]))`。

- [x] **Step 4: 运行测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_usage -v`
Expected: OK

- [x] **Step 5: 提交**

```bash
git add claude_sessions/usage.py tests/test_usage.py
git commit -m "feat: 用量按日期与模型分桶的去重算术"
```

---

### Task 2: 会话按天与模型累计用量，重算时补出桶

**Files:**
- Modify: `claude_sessions/session.py`、`claude_sessions/core.py`、`claude_sessions/config.py`
- Test: `tests/test_session_state.py`、`tests/test_scan_cache.py`

**Interfaces:**
- Consumes: Task 1 的全部接口。
- Produces:
  - `Session.usage_buckets: dict[str, list[int]]`；`cache_state()` 多返回 `"usage_buckets"`
    （列表形式）。
  - `config.USAGE_VERSION = 3`。
  - `Monitor._count_usage(self, sess, obj, sidechain, ts_epoch=None) -> tuple | None`。
  - `_apply_usage_recount` 的合并：`新桶 = 重算桶 + 当前桶 − 基线桶 − carried_buckets`
    （逐键、逐通道相加，结果裁到不小于 0，全 0 的键丢掉）。

- [x] **Step 1: 写失败的测试**

`tests/test_session_state.py` 顶部加 `import time`，导入改成 `from claude_sessions import config, usage, util`，
在 `test_usage_seen_keeps_only_most_recent_ids` 之后追加：

```python
    def test_usage_buckets_split_by_day_and_model_and_sum_to_totals(self):
        u = {"input_tokens": 10, "output_tokens": 2,
             "cache_read_input_tokens": 30, "cache_creation_input_tokens": 4}
        with patch.object(usage.time, "localtime", time.gmtime):
            self.line("assistant", [{"type": "text", "text": "a"}], usage=u, mid="m1", model="gpt",
                      timestamp=self.timestamp(1_700_000_001))
            self.line("assistant", [{"type": "text", "text": "b"}], usage=u, mid="m1", model="gpt",
                      timestamp=self.timestamp(1_700_000_002))      # 同一条消息的续行：不重复计
            grown = dict(u, input_tokens=15)
            self.line("assistant", [{"type": "text", "text": "c"}], usage=grown, mid="m1", model="gpt",
                      timestamp=self.timestamp(1_700_000_003))      # 补的差值进同一个桶
            self.line("assistant", [{"type": "text", "text": "d"}], usage=u, mid="m2", model="glm",
                      timestamp=self.timestamp(1_700_090_001))      # 第二天、另一个模型
            self.line("assistant", [{"type": "text", "text": "s"}], usage=u, mid="s1", model="haiku",
                      timestamp=self.timestamp(1_700_090_002), isSidechain=True)   # 计用量、不计消息数
        self.assertEqual(self.sess.usage_buckets, {
            "2023-11-14|gpt": [15, 2, 30, 4, 1], "2023-11-15|glm": [10, 2, 30, 4, 1],
            "2023-11-15|haiku": [10, 2, 30, 4, 0]})
        for i, name in enumerate(usage.CHANNELS):
            self.assertEqual(sum(b[i] for b in self.sess.usage_buckets.values()),
                             self.sess.tokens[name] + self.sess.subagent_tokens[name])
        self.assertEqual(sum(b[4] for b in self.sess.usage_buckets.values()), self.sess.assistant_msgs)
        restored = monitor.Session("sid-1", self.sess.path)
        restored.restore_cache(json.loads(json.dumps(self.sess.cache_state())))
        self.assertEqual(restored.usage_buckets, self.sess.usage_buckets)
```

`tests/test_scan_cache.py` 顶部加 `import shutil`、`import time`，在"旧缓存重算：读失败重试、hold、
线程空闲退出"那一组之前追加：

```python
    # ---- 用量桶：旧条目补桶、跨边界消息只算一次 ----
    def test_old_entry_gets_buckets_from_recount(self):
        self.legacy_setup()
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            sess = mon.by_sid("sid-1")
            self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [20, 4, 60, 0, 2]})
            self.assertEqual(sess.usage_v, config.USAGE_VERSION)

    def test_straddling_message_is_counted_once_in_buckets(self):
        self.split_setup()
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
                mon.scan_once()
                sess = mon.by_sid("sid-1")
                self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [20, 4, 60, 0, 2]},
                                 "重算前：重启后的两行各算一条")
                job = mon.usage_recount_queue.get_nowait()
                self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.transcript, job[2])))
            self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [30, 6, 90, 0, 3]},
                             "被边界劈开的 m2 在桶里只算一次")

    def test_deduped_entry_without_buckets_is_recounted_unchanged(self):
        # 上一版的缓存：已经按消息去重、没有桶（usage_v == 2）。重算后总数一字不变，只多出桶
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        mon.save_scan_cache()
        data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        state = data["files"][str(self.transcript)]["session"]
        state["usage_v"] = 2
        state.pop("usage_buckets")
        state["usage_seen"] = [item[:6] for item in state["usage_seen"]]
        self.cache_path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime):
            again = monitor.Monitor(600)
            again.usage_recount_inline = True
            again.scan_once()
        sess = again.by_sid("sid-1")
        self.assertEqual((sess.tokens, sess.assistant_msgs, sess.usage_v),
                         ({"input": 10, "output": 2, "cache_read": 30, "cache_creation": 0}, 1,
                          config.USAGE_VERSION))
        self.assertEqual(sess.usage_buckets, {"2023-11-14|?": [10, 2, 30, 0, 1]})

    def test_agent_state_without_buckets_is_reread_once(self):
        self.write([self.user_line("hello")])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        mon.save_scan_cache()
        data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        agents = data["files"][str(self.transcript)]["session"]["agent_usage"]
        self.assertEqual(len(agents[0]), 8, "新写入的状态带桶与未封口消息")
        data["files"][str(self.transcript)]["session"]["agent_usage"] = [item[:6] for item in agents]
        self.cache_path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime):
            again = monitor.Monitor(600)
            again.usage_recount_inline = True
            again.scan_once()
            sess = again.by_sid("sid-1")
            state = sess.agent_usage["agent-a.jsonl"]
            self.assertIs(state.has_buckets, True)
            self.assertEqual((state.buckets, state.total()), ({"2023-11-14|?": [10, 1, 0, 0, 1]}, [30, 3, 0, 0]))
            self.assertEqual(again.agent_usage_scanned, 1)
            again.scan_once()
            self.assertEqual(again.agent_usage_scanned, 1, "补过一次就不再重读")
```

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_state tests.test_scan_cache -v`
Expected: 新用例 FAIL 或 ERROR（`usage_buckets` 不存在），其余照常通过

- [x] **Step 3: `Session` 与常量**

- `config.py`：`USAGE_VERSION = 3`（注释补一句"3：带按日期与模型的用量桶"）。
- `session.py`：`__init__` 在 `usage_lock` 之后加 `self.usage_buckets = {}`；`cache_state()` 在
  `usage_lock` 内多返回 `"usage_buckets": usage.buckets_to_list(self.usage_buckets)`；
  `restore_cache()` 用 `usage.buckets_from_list(data.get("usage_buckets"))` 宽松恢复。

- [x] **Step 4: 解析时进桶**

- `handle_line` 的 assistant 分支改成 `self._count_usage(sess, obj, sidechain, ts_epoch)`。
- `_count_usage`：新消息的键是 `usage.bucket_key(ts_epoch, (obj.get("message") or {}).get("model"))`
  （`ts_epoch` 为空、或 `obj` 没有 `message` 字典时传 `None`），传给 `record`；重复行的键取
  `sess.usage_seen.items[mid][5]`。在同一个 `usage_lock` 内把本次应加的数值
  （新消息是 `values`，重复行是 `delta`）加进 `sess.usage_buckets[键]`，新消息且非原始
  sidechain 行时该桶 `messages` 加 1。没有键的行（旧缓存恢复的记录没有键）不进桶。

- [x] **Step 5: 重算应用时合并桶；子代理旧状态重读**

- `_schedule_usage_recount`：基线快照多一份 `"usage_buckets": {k: list(v) for …}`。
- `_apply_usage_recount`：在 `merge_tail` **之前**算 `carried = usage.carried_buckets(sess.usage_seen,
  result["tail"])`，然后逐键合并重算桶、当前桶、基线桶（减）、`carried`（减），裁到不小于 0，
  全 0 的键丢掉，赋回 `sess.usage_buckets`。
- `_scan_agent_usage`：取到 `au` 后，`au.has_buckets` 为假且名字不在 `agent_pending` 时登记一次
  重读（把 `au` 作为待替换的旧对象带进任务）；这条分支排在截断与增量读取之前。
- 任务形状改成 `("agent", sess, path, name, old)`（首读时 `old` 为 `None`）；
  `_apply_agent_backfill` 在 `old is not None` 且 `sess.agent_usage.get(name) is not old` 时
  丢弃结果、把名字移出 `agent_pending`（下一次看目录会再排一次）并返回 `False`。

- [x] **Step 6: 运行全部后端测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
Expected: OK

- [x] **Step 7: 提交**

```bash
git add claude_sessions/session.py claude_sessions/core.py claude_sessions/config.py tests/test_session_state.py tests/test_scan_cache.py
git commit -m "feat: 会话按天与模型累计用量，旧缓存重算时补出桶"
```

---

### Task 3: 汇总接口与清理后的历史

**Files:**
- Modify: `claude_sessions/core.py`、`claude_sessions/http_api.py`
- Test: `tests/test_scan_cache.py`

**Interfaces:**
- Consumes: Task 1、Task 2。
- Produces:
  - `Monitor.usage_report(self, days=None) -> dict`：结构见 spec 的「接口」；`days` 是 1–365 的
    整数或 `None`。
  - `Monitor._usage_history_path() -> Path`（`CLAUDE_DIR/claude-sessions/usage-history.json`）、
    `Monitor._load_usage_history() -> {"merged": set, "rows": dict}`、
    `Monitor._archive_dead_usage(dead_keys) -> None`。
  - `Monitor._archive_cleaned_transcripts() -> None`（首轮扫描结束后做一次）。
  - `GET /usage/stats[?days=N]`；`/usage` 是看板页面，与 `/pending`、`/hosted` 一样回看板模板——
    同一路径不能既是页面又是 JSON，所以接口放在子路径上。

- [x] **Step 1: 写失败的测试**

`tests/test_scan_cache.py` 追加：

```python
    # ---- 用量汇总与历史 ----
    def usage_line(self, mid, model, vals, epoch):
        row = self.assistant_line(mid, mid, vals[0], vals[1], epoch)
        row["message"]["model"] = model
        row["message"]["usage"].update(cache_read_input_tokens=vals[2],
                                       cache_creation_input_tokens=vals[3])
        return row

    @staticmethod
    def usage_row(key, vals):
        return {key: vals[0], "input": vals[1], "output": vals[2], "cache_read": vals[3],
                "cache_creation": vals[4], "messages": vals[5]}

    def test_usage_report_sums_days_models_and_projects(self):
        a, b = str(self.root / "a"), str(self.root / "b")
        # 项目 a：主对话跨两天、两个模型，另有一份子代理转录（模型 haiku）
        self.write([dict(self.user_line("hello"), cwd=a),
                    self.usage_line("m1", "gpt", (10, 1, 100, 0), 1_700_000_001),
                    self.usage_line("m2", "glm", (20, 2, 0, 5), 1_700_090_001)])
        agent = self.agent_line("s1", "s1", 50, 5, 1_700_000_002)
        agent["message"]["model"] = "haiku"
        still_open = self.agent_line("s2", "s2", 1, 1, 1_700_000_002)     # 未封口的消息也要算进去
        still_open["message"]["model"] = "haiku"
        self.write_agent("agent-a.jsonl", [agent, still_open])
        # 项目 b：另一个会话，在第二天
        other = self.proj.parent / "p2" / "sid-2.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text(self.encoded(dict(self.user_line("hi"), cwd=b)) + self.encoded(
            self.usage_line("q1", "kimi", (100, 5, 300, 20), 1_700_090_001)), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime), \
                patch.object(util, "now_ts", lambda: 1_700_090_500.0):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            report, week, everything = mon.usage_report(), mon.usage_report(days=1), mon.usage_report(days=None)
        self.assertEqual((report["today"], report["first_day"], report["pending"]), ("2023-11-15", "2023-11-14", 0))
        self.assertEqual(report["days"], [self.usage_row("day", ["2023-11-14", 61, 7, 100, 0, 3]),
                                          self.usage_row("day", ["2023-11-15", 120, 7, 300, 25, 2])])
        self.assertEqual(report["models"], [
            self.usage_row("model", ["kimi", 100, 5, 300, 20, 1]),
            self.usage_row("model", ["haiku", 51, 6, 0, 0, 2]),
            self.usage_row("model", ["glm", 20, 2, 0, 5, 1]),
            self.usage_row("model", ["gpt", 10, 1, 100, 0, 1])])
        self.assertEqual(report["projects"], [self.usage_row("project", [b, 100, 5, 300, 20, 1]),
                                              self.usage_row("project", [a, 81, 9, 100, 5, 4])])
        self.assertEqual([r["day"] for r in week["days"]], ["2023-11-15"], "最近 1 天只含今天")
        self.assertEqual([m["model"] for m in week["models"]], ["kimi", "glm"], "范围管到全部三张表")
        self.assertEqual(len(everything["days"]), 2, "不给 days 就是全部")

    def test_usage_report_marks_sessions_still_migrating(self):
        self.legacy_setup()
        mon = monitor.Monitor(600)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread", lambda self: None):
            mon.scan_once()
            self.assertEqual(mon.usage_report()["pending"], 1)
            job = mon.usage_recount_queue.get_nowait()
            mon._apply_usage_recount(job, usage.recount(self.transcript, job[2]))
            self.assertEqual(mon.usage_report()["pending"], 0)

    def test_cleaned_transcript_usage_is_archived_once(self):
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        self.write_agent("agent-a.jsonl", [self.agent_line("a1", "a1", 10, 1),
                                           self.agent_line("a2", "a2", 20, 2, 1_700_000_002)])
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            before = mon.usage_report()
            # Claude 清理了转录（连同子代理目录；项目目录本身还在）：缓存条目还在
            shutil.rmtree(self.transcript.parent / "sid-1")
            self.transcript.unlink()
            for _ in range(2):                      # 之后每次启动都只并一次
                again = monitor.Monitor(600)
                again.scan_once()
                report = again.usage_report()
                self.assertEqual((report["days"], report["models"], report["projects"]),
                                 (before["days"], before["models"], before["projects"]))
            self.assertEqual(report["pending"], 0)
        history = json.loads((self.cache_path.parent / "usage-history.json").read_text(encoding="utf-8"))
        self.assertEqual(history["merged"], [str(self.transcript)])
        self.assertEqual(len(history["rows"]), 1)

    def test_cleaned_session_stays_in_the_merged_project_row(self):
        # 子目录里的会话在线时归并到祖先项目：被清理后也要落在同一行，而不是换成自己的目录名
        root, sub = str(self.root / "big"), str(self.root / "big" / "web")
        self.write([dict(self.user_line("hello"), cwd=root), self.legacy_line("m1", "a", 1_700_000_001)])
        other = self.proj / "sid-2.jsonl"
        other.write_text(self.encoded(dict(self.user_line("hi"), cwd=sub)) + self.encoded(
            self.legacy_line("n1", "b", 1_700_000_001)), encoding="utf-8")
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            live = mon.usage_report()["projects"]
            other.unlink()                          # 只清理了子目录那个会话的转录
            again = monitor.Monitor(600)
            again.scan_once()
            after = again.usage_report()["projects"]
        self.assertEqual([(r["project"], r["input"]) for r in live], [(root, 20)], "在线时归并到祖先项目")
        self.assertEqual([(r["project"], r["input"]) for r in after], [(root, 20)], "清理后仍在同一行")

    def test_transcripts_on_an_unavailable_drive_are_not_archived(self):
        self.write([self.user_line("hello"), self.legacy_line("m1", "a", 1_700_000_001)])
        with patch.object(usage.time, "localtime", time.gmtime):
            mon = monitor.Monitor(600)
            mon.usage_recount_inline = True
            mon.scan_once()
            mon.save_scan_cache()
            content = self.transcript.read_bytes()
            shutil.rmtree(self.proj.parent)         # 整个 projects 目录暂时不可见（盘没挂上）
            again = monitor.Monitor(600)
            again.scan_once()
            self.assertFalse((self.cache_path.parent / "usage-history.json").exists(),
                             "项目目录本身都不在：不算清理")
            saved = json.loads(self.cache_path.read_text(encoding="utf-8"))["files"]
            self.assertIn(str(self.transcript), saved, "缓存条目原样留着")
            self.proj.mkdir(parents=True)
            self.transcript.write_bytes(content)    # 盘回来了：沿用缓存，不重复计
            again.scan_once()
            report = again.usage_report()
        self.assertEqual([(r["day"], r["input"]) for r in report["days"]], [("2023-11-14", 10)])
        self.assertFalse((self.cache_path.parent / "usage-history.json").exists())
```

- [x] **Step 2: 运行测试，确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_scan_cache -v`
Expected: 新用例 ERROR（`usage_report` 不存在、历史文件不存在）

- [x] **Step 3: 实现 `usage_report`**

- 在 `mon.lock` 内取 `pmap` 与主会话清单（跳过 `is_subagent`：它们的用量已经在父会话的
  `agent_usage` 里），项目取 `self.project_of(sess, pmap)`，回落到 `util.project_root(sess.cwd)`、
  再回落到 `sess.path.parent.name`，统一成字符串。
- 逐个会话在 `usage_lock` 内拷出桶（`sess.usage_buckets` 加名下每份 `AgentUsage.buckets` 与
  `pending_row()`——未封口的那条消息不在桶里，但报表要算上它，否则每份子代理转录的最后一条
  永远不在面板里）；
  同一把锁内判断是否"未补齐"：`usage_v` 不是当前版本、`agent_pending` 非空、或名下有
  `has_buckets` 为假的状态。
- 加上历史文件的行。按 `键.split("|", 1)` 拆出日期与模型，累加进三张表。
- `days` 为真时：`today = 本地日期(util.now_ts())`，`since = 本地日期(now − (days − 1) × 86400)`，
  只保留 `day >= since` 的行（日期未知的行丢掉）。`days` 先夹到 1–365。
- 三张表各自排序后输出（见 spec）。

- [x] **Step 4: 实现历史**

- `_load_usage_history`：文件不存在或损坏时返回空；`rows` 的键是 `(日期, 模型, 项目)`。
- `_archive_dead_usage(dead)`：对每个没并过的路径——路径在 `subagents/` 目录下（子代理会话
  自己的条目）只记路径不并桶；否则项目取 `util.project_root(state.get("cwd"))`、回落到
  `Path(key).parent.name`，把 `usage_buckets` 与 `agent_usage` 里第 7 个元素的桶并进 `rows`
  （条目长度不是 6、数值不是整数的丢弃）；`agent_usage` 条目的第 8 个元素非空时是未封口消息的
  `[桶键, 四通道]`，按 `messages = 1` 并入。最后原子写入
  `{"version": 1, "merged": 排序后的列表, "rows": [[日期, 模型, 项目, 四通道, messages], …]}`。
- `_archive_cleaned_transcripts`：每次启动在**首轮扫描结束后**做一次（放在 `scan_once` 的扫描
  循环之后）。找出 `Path(key).stat()` 报 `FileNotFoundError` 且项目目录（`Path(key).parent`）
  还在的条目——目录整个不在的不算清理（盘没挂上时文件还会回来，并进历史就重复了）。非空就调用
  `_archive_dead_usage`，把这些条目从 `self.scan_cache_entries` 摘掉并置 `cache_dirty`；并入失败
  的留给 `_unarchived_usage`，随缓存落盘、下次启动再并。
- 项目归并与在线会话同一套规则：`self.project_map([root])`（`project_map` 多一个可选参数
  `extra`，把不在会话表里的 cwd 也纳入归并），取 `pmap.get(root)`，回落到 `root`、再回落到目录名。

- [x] **Step 5: 接口**

- `http_api.py`：`do_GET` 里在 `/system` 之后加 `/usage/stats`（`days` 取 `parse_qs`，不是 1–365 的
  整数就当没给），返回 `mon.usage_report(days)`；回看板模板的路径列表加上 `"/usage"`。接口不能
  用 `/usage` 本身：它排在模板前面，地址栏打开或刷新 `/usage` 就成了 JSON。

- [x] **Step 6: 运行全部后端测试，确认通过**

Run: `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`
Expected: OK

- [x] **Step 7: 提交**

```bash
git add claude_sessions/core.py claude_sessions/http_api.py tests/test_scan_cache.py
git commit -m "feat: 用量汇总接口，转录清理后保留历史"
```

---

### Task 4: 前端——用量页面

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: `GET /usage/stats[?days=N]`（结构见 spec）。
- Produces:
  - `usageHit(r) -> number | null`、`usageTotals(rows) -> {input, output, cache_read, cache_creation, messages}`、
    `usagePct(rate) -> string`（`null` 是 `"–"`，否则整数百分比）。
  - `usageBarHtml(r, maxTotal) -> string`、`usageRowHtml(name, r, maxTotal) -> string`、
    `usageTableHtml(rows, head, nameOf) -> string`、`usageHtml(data) -> string`、
    `usageShellHtml(state) -> string`（只有标题、范围下拉和状态位的空壳，`state` 是状态位文字）。
  - `renderUsage() -> None`、`loadUsage() -> Promise`、`paintUsage() -> None`（把 `usageHtml(usageData)`
    写进 `main` 并调 `bindUsageRange`）、`bindUsageRange() -> None`（恢复下拉选中项并绑 `onchange`）、
    `scheduleUsage() -> None`、`showUsageTip(el) -> None`、`hideUsageTip() -> None`。
  - 状态：`usageRange`（`"7" | "14" | "30" | "all"`）、`usageData`、`usageLoading`、`usageTimer`、
    `usageSeq`；视图标志 `view.usage`；header 按钮 `#usagebtn`；提示框 `#viztip`。

- [x] **Step 1: 写失败的测试**

追加到 `tests/test_frontend_controls.js` 末尾：

```js
const usageFixture = {today:'2026-12-06', first_day:'2026-12-04', pending:0,
  days:[{day:'2026-12-04',input:10,output:1,cache_read:30,cache_creation:10,messages:2},
        {day:'2026-12-05',input:20,output:2,cache_read:0,cache_creation:20,messages:1},
        {day:'2026-12-06',input:70,output:7,cache_read:0,cache_creation:0,messages:3}],
  models:[{model:'gpt-6.2-sol',input:90,output:9,cache_read:0,cache_creation:0,messages:4},
          {model:'glm-5.4',input:10,output:1,cache_read:30,cache_creation:20,messages:2}],
  projects:[{project:'/p/a',input:100,output:10,cache_read:30,cache_creation:20,messages:6}]};
const usageFetch = (calls, data) => async url => {
  calls.push(url);
  if(url.startsWith('/usage')) return response(data);
  if(url === '/sessions') return response([]);
  return response({});
};

test('用量面板：命中率与合计', () => {
  const b = boot();
  assert.equal(b.run('usageHit({input:25,cache_read:75,cache_creation:0})'), 0.75);
  assert.equal(b.run('usageHit({input:0,cache_read:0,cache_creation:0})'), null, '没有提示词就没有命中率');
  assert.deepEqual(b.run('usageTotals([{input:1,output:2,cache_read:3,cache_creation:4,messages:5},' +
    '{input:10,output:20,cache_read:30,cache_creation:40,messages:50}])'),
    {input:11,output:22,cache_read:33,cache_creation:44,messages:55});
  assert.equal(b.run('usagePct(null)'), '–');
  assert.equal(b.run('usagePct(0.784)'), '78%');
});

test('用量面板：路由与入口', () => {
  const b = boot();
  assert.equal(b.run('routePath({usage:true,project:null,session:null,new:false})'), '/usage');
  assert.equal(b.run('parseRoute("/usage").usage'), true);
  assert.equal(b.run('parseRoute("/usage/x")'), null);
  b.node('usagebtn').click();
  assert.equal(b.run('view.usage'), true);
  assert.equal(b.location.pathname, '/usage');
  assert.equal(b.node('main').classList.contains('convview'), false);
});

test('用量面板：概览、图例与三张表', async () => {
  const calls = [];
  const b = boot(usageFetch(calls, usageFixture));
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.deepEqual(calls, ['/usage/stats?days=14'], '默认取最近 14 天');
  const markup = b.node('main').innerHTML;
  assert.match(markup, /<section class="usage" id="usage">/);
  assert.match(markup, /<span>命中率<\/span><b>20%<\/b>/, '30 ÷ (100 + 30 + 20)');
  for(const [label, value] of [['输入', '100'], ['输出', '10'], ['缓存读', '30'], ['缓存写', '20'], ['消息', '6']])
    assert.ok(markup.includes(`<span>${label}</span><b>${value}</b>`), label);
  assert.match(markup, /<i class="us1"><\/i>缓存读<span><i class="us2"><\/i>缓存写<span><i class="us3"><\/i>未命中输入/);
  assert.match(markup, /id="usagestate">统计完成</);
  assert.match(markup, /<h3>按天<\/h3>[\s\S]*<h3>按模型<\/h3>[\s\S]*<h3>按项目<\/h3>/);
  assert.match(markup, /<th scope="row">12-04<\/th><td class="ucell-bar"><span class="ubar" tabindex="0" role="img" aria-label="[^"]*" data-tip="30 缓存读 · 60%\n10 缓存写 · 20%\n10 未命中输入 · 20%" style="width:71\.43%"><span class="ubar-in"><i class="us1" style="width:60\.00%"><\/i><i class="us2" style="width:20\.00%"><\/i><i class="us3" style="width:20\.00%"><\/i><\/span><\/span><\/td><td class="unum">10<\/td><td class="unum u-opt">1<\/td><td class="unum">30<\/td><td class="unum u-opt">10<\/td><td class="unum"><span class="umeter"><i style="width:60%"><\/i><\/span>60%<\/td>/,
    '条形长度是相对本表最大值的比例、三段是占比，数值为 0 的段不画；悬停提示数值在前');
  assert.match(markup, /<th scope="row">12-05<\/th>[\s\S]*?<i class="us2" style="width:50\.00%"><\/i><i class="us3" style="width:50\.00%"><\/i>/);
  assert.doesNotMatch(markup.match(/<th scope="row">12-05<\/th>[\s\S]*?<\/tr>/)[0], /us1/, '缓存读为 0 不画');
  assert.match(markup, /<th scope="row">12-06<\/th>[\s\S]*?style="width:100\.00%"/, '最大的一天占满');
  assert.match(markup, /<span class="umeter"><i style="width:60%"><\/i><\/span>60%/);
  assert.match(markup, /<span class="umeter"><i style="width:0%"><\/i><\/span>0%/);
  assert.ok(markup.indexOf('12-06') < markup.indexOf('12-05') && markup.indexOf('12-05') < markup.indexOf('12-04'),
    '按天最近的在最上面');
  assert.ok(markup.indexOf('gpt-6.2-sol') < markup.indexOf('glm-5.4'), '按模型按输入量降序');
  assert.match(markup, /<th scope="col" class="u-opt">输出<\/th>/, '手机上隐藏次要列');
  // 定时刷新会再次走到 renderMain：保留现有内容，不重复取数
  b.run('renderMain()');
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(b.node('main').innerHTML, markup);
});

test('用量面板：统计中与取数失败都有提示', async () => {
  const busy = boot(usageFetch([], {...usageFixture, pending:3}));
  busy.context.setTimeout = () => 0;
  busy.context.clearTimeout = () => {};
  busy.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.match(busy.node('main').innerHTML, /统计中：还有 3 个会话未补齐/);
  const broken = boot(async () => ({ok:false, status:503, json:async () => ({})}));
  broken.context.setTimeout = () => 0;
  broken.context.clearTimeout = () => {};
  broken.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.match(broken.node('main').innerHTML, /用量数据取不到：HTTP 503/);
});

test('用量面板：切换时间范围会重新取数并记住', async () => {
  const calls = [], store = {usage_range:'30'};
  const b = boot(usageFetch(calls, usageFixture));
  b.context.localStorage = {getItem:k => store[k] ?? null, setItem:(k,v) => {store[k] = String(v);}};
  b.context.setTimeout = () => 0;
  b.context.clearTimeout = () => {};
  b.run('navigate({usage:true,project:null,session:null,new:false})');
  await flush();
  assert.deepEqual(calls, ['/usage/stats?days=30'], '沿用上次选的范围');
  assert.equal(b.node('usrange').value, '30');
  b.node('usrange').value = 'all';
  b.node('usrange').onchange();
  await flush();
  assert.equal(calls[1], '/usage/stats', '全部不加参数');
  assert.equal(b.run('usageRange'), 'all');
  assert.equal(store.usage_range, 'all', '记住选择');
  assert.match(b.node('main').innerHTML, /<option value="all" selected>/);
});

test('用量面板：样式遵循图表规范', () => {
  assert.match(html, /\.usage\{[^}]*--viz1:#257de0;--viz2:#f47230;--viz3:#00b894/);
  assert.match(html, /--viz1:#338ced;--viz2:#e76624;--viz3:#00a888/, '深色背景另选一组');
  assert.match(html, /\.ubar-in\{[^}]*height:8px[^}]*gap:2px|\.ubar-in\{[^}]*gap:2px[^}]*height:8px/);
  assert.match(html, /\.utable (th|td),\.utable (th|td)\{[^}]*tabular-nums/);
  assert.match(html, /<div id="viztip" role="tooltip" hidden><\/div>/);
  assert.match(html, /body\.insession #notifybtn,body\.insession #sysbtn,body\.insession #usagebtn\{display:none!important\}/);
});
```

- [x] **Step 2: 运行测试，确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 新用例 FAIL（函数未定义、`usagebtn` 不存在）

- [x] **Step 3: 路由、入口与状态**

- `routePath` 开头加 `if(v?.usage) return "/usage";`；`parseRoute` 加
  `if(pathname === "/usage") return {usage: true, project: null, session: null, new: false};`。
- header 在 `#err` 之后、`#notifybtn` 之前加
  `<button id="usagebtn" class="back" title="按天、模型、项目汇总用量与缓存命中率">📊<span class="hdr-label"> 用量</span></button>`；
  窄屏隐藏规则里补上 `body.insession #usagebtn`（保持测试里断言的书写顺序：`…#notifybtn,body.insession #sysbtn,body.insession #usagebtn{display:none!important}`）。
- `#sysbtn` 的绑定旁边：`document.getElementById("usagebtn").onclick = () => navigate({usage: true, project: null, session: null, new: false});`
- `renderMain`：`convview` 的条件与遗留 URL 兜底的条件都加上 `!view.usage`；函数开头若是离开
  用量视图（`!view.usage` 且定时器在）就清掉定时器并把 `usageSeq` 加一；在 `view.hosted` 分支之后加
  `if(view.usage){ renderUsage(); return; }`。
- 状态与 `renderUsage` / `loadUsage` / `scheduleUsage`：

```js
const USAGE_RANGES = ["7", "14", "30", "all"];
let usageRange = "14", usageData = null, usageLoading = false, usageTimer = 0, usageSeq = 0;
try{ const saved = localStorage.getItem("usage_range"); if(USAGE_RANGES.includes(saved)) usageRange = saved; }catch(e){}
function scheduleUsage(){
  if(usageTimer) return;                       // 列表刷新会反复走到这里，不重置已在倒计时的那一次
  usageTimer = setTimeout(() => { usageTimer = 0; loadUsage(); }, 10000);
}
function renderUsage(){
  curPanel = {type: "usage", key: "usage"};
  if(document.getElementById("usage")){ scheduleUsage(); return; }   // 已在页面上：保留内容
  document.getElementById("main").innerHTML = usageShellHtml("正在统计…");
  loadUsage();
}
function bindUsageRange(){
  const sel = document.getElementById("usrange");
  if(!sel) return;
  sel.value = usageRange;
  sel.onchange = () => {
    usageRange = sel.value;
    try{ localStorage.setItem("usage_range", usageRange); }catch(e){}
    loadUsage();
  };
}
function paintUsage(){
  hideUsageTip();
  document.getElementById("main").innerHTML = usageHtml(usageData);
  bindUsageRange();
}
async function loadUsage(){
  if(usageLoading) return;
  usageLoading = true;
  const seq = ++usageSeq;
  const box = document.getElementById("usage");
  if(box && box.classList) box.classList.add("is-loading");
  try{
    const r = await fetchT("/usage/stats" + (usageRange === "all" ? "" : "?days=" + usageRange));
    const data = await r.json();
    if(!r.ok || !data || data.error) throw Error((data && data.error) || ("HTTP " + r.status));
    if(seq !== usageSeq || !view.usage) return;       // 期间换了范围或离开了面板
    usageData = data;
    paintUsage();
  }catch(e){
    if(seq === usageSeq && view.usage)
      document.getElementById("main").innerHTML =
        usageShellHtml("用量数据取不到：" + esc(e.message));
  }finally{
    usageLoading = false;
    if(box && box.classList) box.classList.remove("is-loading");
    if(view.usage) scheduleUsage();
  }
}
```

- [x] **Step 4: 页面与图表**

`paintUsage()` 见上面的代码。`usageShellHtml(state)` 是只有标题、范围下拉和状态位的空壳
（`<section class="usage" id="usage">` 里放 `uhead`，状态位 `#usagestate` 的文字是 `state`），
首次进入先显示"正在统计…"，取数失败时显示失败原因。

`usageHtml(data)` 的结构（测试断言的是这个形态）：

```html
<section class="usage" id="usage">
  <div class="uhead"><h2>用量</h2>
    <label class="ctl">最近 <select id="usrange" aria-label="时间范围">
      <option value="7">7 天</option><option value="14" selected>14 天</option>
      <option value="30">30 天</option><option value="all">全部</option></select></label>
    <span class="mut" id="usagestate">统计完成</span></div>
  <div class="utiles">
    <div class="utile"><span>命中率</span><b>20%</b></div>
    <div class="utile"><span>输入</span><b>100</b></div> …输出、缓存读、缓存写、消息
  </div>
  <div class="ulegend"><span><i class="us1"></i>缓存读</span><span><i class="us2"></i>缓存写</span>
    <span><i class="us3"></i>未命中输入</span>
    <span class="mut">条形长度 = 提示词总量（输入 + 缓存读 + 缓存写）</span></div>
  <h3>按天</h3> …usageTableHtml(data.days.slice().reverse(), "日期", r => r.day.slice(5))…
  <h3>按模型</h3> …usageTableHtml(data.models, "模型", r => r.model)…
  <h3>按项目</h3> …usageTableHtml(data.projects, "项目", r => projName(r.project))…
</section>
```

- `usageHtml(data)` 里的下拉按 `usageRange` 给对应 `<option>` 加 `selected`。
- 概览：`usageTotals(data.days)`；命中率取 `usagePct(usageHit(totals))`；数值用 `fmtTok`。
- `pending > 0` 时状态位是 `统计中：还有 N 个会话未补齐，数字会继续变化`，否则 `统计完成`。
- `usageTableHtml(rows, head, nameOf)`：`<div class="utable-wrap"><table class="utable">`，
  表头依次是 `head`、`提示词`、`输入`、`输出`（`class="u-opt"`）、`缓存读`、`缓存写`（`u-opt`）、
  `命中率`，都是 `<th scope="col">`（次要列带 `class="u-opt"`）。每行：
  `<tr><th scope="row">名称</th><td class="ucell-bar">条形</td><td class="unum">输入</td>
  <td class="unum u-opt">输出</td><td class="unum">缓存读</td><td class="unum u-opt">缓存写</td>
  <td class="unum"><span class="umeter"><i style="width:60%"></i></span>60%</td></tr>`。
  名称、条形的 `data-tip` 与 `aria-label` 都过 `esc()`。`maxTotal` 是本表各行提示词总量的最大值。
  没有行时输出 `<div class="empty">暂无数据</div>`。
- `usageBarHtml(r, maxTotal)`：`total = 输入 + 缓存读 + 缓存写`；
  `<span class="ubar" tabindex="0" role="img" aria-label="与 data-tip 相同的文字" data-tip="…" style="width:71.43%">
  <span class="ubar-in">`（属性按这个顺序）+ 三段 `<i class="usN" style="width:60.00%">`（占比保留
  两位小数、值为 0 的段不输出）+ `</span></span>`；`data-tip` 三行依次是
  `${fmtTok(缓存读)} 缓存读 · 60%`、缓存写、`未命中输入`（占比取整，`total` 为 0 时是
  `暂无用量`，条宽 0%）。外层宽度是 `total / maxTotal` 的百分比（两位小数）。
- 悬停与聚焦：`main` 上委托 `pointerover` / `pointerout` / `focusin` / `focusout`，目标是
  `[data-tip]` 时 `showUsageTip(el)` / 离开时 `hideUsageTip()`。`showUsageTip` 把
  `el.dataset.tip` 用 `textContent` 写进 `#viztip`，定位在该元素上方（上方放不下就放下方），
  并夹在视口内；元素量不到位置（没有 `getBoundingClientRect`）时只显示不定位。
- 样式（放在 `#syspop[hidden]` 规则之后；深色背景的变量写进一个独立的
  `@media(prefers-color-scheme:dark)` 块）：

```css
/* 用量面板：三段条与计量条的颜色（两组都在 #ffffff / #1b1b1a 上过了色盲与对比度校验） */
.usage{--viz1:#257de0;--viz2:#f47230;--viz3:#00b894;--viz-track:#cce3fd;max-width:1100px}
@media(prefers-color-scheme:dark){.usage{--viz1:#338ced;--viz2:#e76624;--viz3:#00a888;--viz-track:#0e3d7e}}
.usage.is-loading{opacity:.6;transition:opacity .15s}
.uhead{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.uhead h2{margin:0}
.utiles{display:flex;gap:12px 28px;flex-wrap:wrap;margin:14px 0 16px}
.utile>span{display:block;font-size:12px;color:var(--mut)}
.utile>b{font-size:22px;font-weight:600;line-height:1.3}
.ulegend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin:4px 0}
.ulegend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px;vertical-align:-1px}
.usage h3{margin:20px 0 6px;font-size:14px}
.utable-wrap{overflow-x:auto}
.utable{width:100%;border-collapse:collapse;font-size:13px}
.utable th,.utable td{padding:6px 12px 6px 0;text-align:right;white-space:nowrap;font-weight:400;
  font-variant-numeric:tabular-nums;border-bottom:1px solid var(--bd)}
.utable th:first-child,.utable thead th{text-align:left}
.utable thead th{color:var(--mut);font-size:12px;border-bottom:none}
.ucell-bar{width:36%;min-width:120px}
.ubar{display:inline-block;max-width:100%;padding:8px 0;cursor:default;outline:none}
.ubar-in{display:flex;gap:2px;height:8px;border-radius:999px;overflow:hidden}
.ubar:focus-visible .ubar-in,.ubar:hover .ubar-in{filter:brightness(1.12)}
.ubar:focus-visible{outline:2px solid var(--acc);outline-offset:0}
.us1{background:var(--viz1)}.us2{background:var(--viz2)}.us3{background:var(--viz3)}
.ubar i{display:block;height:100%;flex:none}
.umeter{display:inline-block;width:64px;height:6px;border-radius:3px;background:var(--viz-track);
  overflow:hidden;vertical-align:middle;margin-right:6px}
.umeter>i{display:block;height:100%;background:var(--viz1);border-radius:0 3px 3px 0}
#viztip{position:fixed;z-index:210;max-width:280px;padding:6px 10px;border-radius:6px;background:var(--fg);
  color:var(--bg);font-size:12px;line-height:1.5;white-space:pre;pointer-events:none;
  box-shadow:0 4px 14px rgba(0,0,0,.18)}
#viztip[hidden]{display:none}
@media(max-width:768px){.u-opt{display:none}.ucell-bar{width:28%}}
```

- 模板 body 里 `#toasts` 之前加 `<div id="viztip" role="tooltip" hidden></div>`。
- 窄屏隐藏规则改成（保持这个书写顺序）：`body.insession #pendingbadge,body.insession #hostedbadge,\n  body.insession #notifybtn,body.insession #sysbtn,body.insession #usagebtn{display:none!important}`。

- [x] **Step 5: 运行测试，确认通过**

Run: `node --test tests/test_frontend_controls.js`
Expected: 全部 pass

- [x] **Step 6: 提交**

```bash
git add templates/index.html tests/test_frontend_controls.js
git commit -m "feat: 用量与缓存命中率面板"
```

---

## 收尾核对（主控）

- 全量后端单测与前端测试通过。
- 用独立实现对真实转录按天、按模型核对 `/usage/stats` 的三张表；隔离实例演练补算耗时（旧条目重算 +
  子代理重读）与重启后数字不变。
- 真实浏览器：浅色、深色、375px 窄屏各看一眼；悬停与 Tab 聚焦的提示框；统计中提示。
- `CLAUDE.md` 与设计、计划同步。

## 实施说明（2026-12-06）

后端 Task 1–3 由一个子代理实施，前端 Task 4 由另一个子代理同时做（文件不重叠）；全部落地后
集中测试、修复。提交依次为 `ee3ef2f`、`da5a5f4`、`f219e27`（Task 1–3）、`276961d`（Task 4），
集中测试前后的修正 `1160037`、`95156ed`，文档单独提交。

### 实施中修订的设计（上面的步骤与测试已按最终版本核对）

1. **未封口的那条消息也要进报表与历史**（主控在子代理实施期间发现并通知）：子代理转录里
   还没封口的消息不在桶里，报表和历史都会永久漏掉它——每份转录的最后一条，本机 2350 份。
   `AgentUsage` 落盘多存它的 `[桶键, 四通道]`，重启后不必重读就能报出；重读到的第一行被认作
   同一条消息，不会被当成新消息把恢复出来的那条封口再计一次。新增 `pending_row()`。
2. **接口路径改为 `/usage/stats`**：`GET /usage` 原先被汇总接口抢在模板前面，在地址栏打开或
   刷新 `/usage` 看到的是 JSON（补模板路由用例时发现）。页面与接口不能共用一个路径。
3. **并入历史的时机挪到首轮扫描之后**：这时在线会话都已登记，被清理的会话按与它们相同的
   规则归并项目（`project_map` 多一个可选参数 `extra`），清理前后落在同一行。
4. **项目目录整个不在的不算清理**：盘没挂上时转录只是"暂时不见"，并进历史后文件回来会被
   重新扫描，就重复了。

### 与原计划的偏差

5. 旧版本条目恢复时清空 `usage_seen`（`session.py`）：`usage_v == 2` 的条目带着区域末尾的
   `usage_seen`，`merge_tail` 会把里面的消息当成跨缓存边界的扣掉，重算后数字归零。清空后与
   最旧的条目走同一条流程。这是计划遗漏的迁移问题。
6. `AgentUsage.to_list` 对还没有桶的旧状态仍写 6 个元素：写成带空桶的 8 个元素的话，重读
   尚未应用或读失败时落盘，重启后会被当成已有桶、永不重读。
7. 并入历史失败时条目随缓存落盘、下次启动再并（`_unarchived_usage`）——`save_scan_cache`
   只写当前会话，不留着的话首轮末尾的强制落盘会把它们直接丢掉。
8. `usage.local_day` / `bucket_add` / `UsageSeen.key_of` 是实现时提炼的辅助函数；`first_day`
   不受 `days` 范围影响，无数据时为 `null`；历史文件在内存里缓存一次；没有 id 的行各进各的桶。
9. 前端：提示框的事件监听绑在面板节点 `section#usage` 上（重画后重绑）而不是 `main`——既有
   回归用例要求 `main` 不带 `focusin` 监听（队列浮层只在点击时展开）。触屏点按条形也能看提示。
10. 前端：条形各段 `flex:1 1 auto`——三段合计 100% 再加两处 2px 间隔会溢出，被
    `overflow:hidden` 裁掉的正是右端圆角。
11. 前端：范围在首次使用时才读 localStorage（计划里的测试在 boot 之后才替换存储）；
    切换范围或离开又返回时，在途请求的结果作废后立即重取。
12. 计划测试的订正：`usageTotals` 的 `deepEqual` 加 `{...}`（跨 realm 原型不同）；"路由与入口"
    补定时器桩；图例正则补两个 `</span>`；夹具的 `models` / `projects` 里缓存写 20 → 30（与按天
    表一致），概览期望相应是 19%；`test_open_message_is_persisted_for_reports` 里两次 feed 后的
    `total()` 是 `[37, 3, 5, 0]`（订正时写错了）。
13. 前端（集中测试后）：数字表头与数据一律靠右、条形从左边基线起画（原先表头靠左、条形靠右）；
    提示框在滚动后跟着条形重新定位而不是收起；窄屏收紧列距、条形列与计量条，按天表不用滑动
    就能看到命中率（条形改靠左后列宽变大，命中率被挤出了可视区）。
14. 既有用例的改动：`test_agent_usage_survives_cache_roundtrip`、`test_state_roundtrip_drops_malformed`、
    `test_scan_usage_lines_feeds_…`（落盘与喂行格式变化）；清理转录的两个用例改成只删转录
    与子代理目录、保留项目目录（与 Claude 的清理一致）。新增用例：
    `test_open_message_is_persisted_for_reports`、`test_cleaned_transcript_waits_for_history_when_write_fails`、
    `test_cleaned_session_stays_in_the_merged_project_row`、
    `test_transcripts_on_an_unavailable_drive_are_not_archived`、
    `test_usage_stats_endpoint_passes_days_and_treats_bad_days_as_all`、`/usage` 进模板路由用例；
    前端另加提示框显隐与离开面板清理两条。

### 集中测试记录

- 后端全量 440 个通过（此前 418），连跑多次稳定；前端 200 个通过（此前 192）。
- 隔离实例演练（缓存复制一份、转录经目录联接只读；本机 279 份主转录 + 2350 份子代理转录）：
  - 启动 0.5 秒可响应，此时 261 个会话待补；后台补算 44.9 秒结束（旧条目重算 3.67 GB、
    子代理转录首读 4.67 GB）。
  - 与独立实现核对：今天以前 33 天的按天数字与两遍独立实现**完全一致**；按模型 13 行、
    按项目 19 行，接口数值全部落在"接口取数之前、之后各跑一遍"的独立实现之间（活动中的
    会话只会让用量增长）。全量：输入 455.5 亿、输出 1.437 亿、缓存读 712.1 亿、缓存写 8874 万，
    命中率 60.9%。
  - `?days=14` 返回 14 天；重启后今天以前的数字全部不变、不再有重算日志；14 条已清理的
    转录并进了历史文件（它们是没有桶的旧条目，所以 0 行汇总）。
- 真实浏览器（系统 Chrome，连隔离实例）：63 项核对全部通过、无页面错误——浅色 / 深色 ×
  桌面 / 375px 窄屏四种外观；入口与路由；概览、图例、三张表的行数；数字表头靠右、条形靠左
  且左边缘对齐；条形 8px、可聚焦、带提示；悬停 / 键盘聚焦 / 移开的提示框；切换范围重新取数
  并记住；自动刷新内容仍在、离开后不再取数；直链 `/usage` 回看板页面；"统计中"与接口失败
  两种状态的提示；窄屏次要列隐藏、按天表不用横向滑动。
- 首次核对时"按项目"有 123 行不一致，是核对脚本自己的问题（找父转录的路径写错，退化成用
  会话目录名当项目名），修正后全部成立。

### 已知限制

- 升级后还没补算出桶就被清理的条目，并进历史的是空桶。
- 子代理转录读失败的会话会让 `pending` 常驻，面板一直显示"统计中"直到重启（沿用既有语义）。
- 夏令时切换当天，`?days=N` 的起点可能多含一天。
- 升级后第一次启动约 1 分钟内，面板标"统计中"并逐份补齐；之后每次启动直接从缓存恢复。
