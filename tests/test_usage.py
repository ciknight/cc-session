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

    def test_usage_seen_hold_keeps_ids_until_released(self):
        seen = usage.UsageSeen(limit=2)
        self.assertIs(seen.hold, False)
        seen.hold = True
        for mid in "abcde":
            seen.record(mid, (1, 1, 1, 1), False)
        self.assertEqual([mid for mid, _ in seen.items.items()], list("abcde"))
        self.assertEqual(seen.to_list(), [["d", 1, 1, 1, 1, 0], ["e", 1, 1, 1, 1, 0]],
                         "落盘仍只带最近 limit 个")
        seen.hold = False
        seen.trim()
        self.assertEqual([mid for mid, _ in seen.items.items()], ["d", "e"])
        seen.record("f", (1, 1, 1, 1), False)
        self.assertEqual([mid for mid, _ in seen.items.items()], ["e", "f"], "释放后恢复淘汰")


class AgentUsageTests(unittest.TestCase):
    def test_open_message_seals_when_next_message_starts(self):
        au = usage.AgentUsage()
        au.feed(0, 100, "X", (10, 1, 5, 0))
        au.feed(100, 200, "X", (10, 1, 5, 0))
        self.assertEqual(au.total(), [10, 1, 5, 0], "同一条消息的后续行不重复计")
        au.feed(200, 300, "Y", (20, 2, 0, 0))
        au.feed(300, 400, "Y", (25, 2, 0, 0))
        au.feed(400, 450, None, (3, 3, 3, 3))
        self.assertEqual(au.total(), [38, 6, 8, 3])
        self.assertEqual(au.state(), [450, 38, 6, 8, 3])

    def test_restart_rereads_open_message_exactly_once(self):
        # (行起点, 行终点, 消息 id, 四通道)：X 的最大值在第一行、Y 与 Z 在后续行，
        # 中间夹一条没有 id 的行
        lines = [
            (0, 100, "X", (12, 1, 5, 0)), (100, 200, "X", (10, 1, 5, 0)),
            (200, 300, "Y", (20, 2, 0, 0)), (300, 400, "Y", (25, 2, 0, 0)),
            (400, 450, None, (3, 3, 3, 3)),
            (450, 600, "Z", (7, 8, 9, 10)), (600, 650, "Z", (7, 9, 9, 10)),
        ]
        starts = {line[0] for line in lines} | {lines[-1][1]}
        whole = usage.AgentUsage()
        for line in lines:
            whole.feed(*line)
        for cut in range(len(lines) + 1):
            au = usage.AgentUsage()
            for line in lines[:cut]:
                au.feed(*line)
            state = au.state()
            nxt = lines[cut][0] if cut < len(lines) else lines[-1][1]
            # 落盘位置永远停在一条消息的起点（无 id 的行越过去），且不越过下一条未读的行
            self.assertIn(state[0], starts, cut)
            self.assertLessEqual(state[0], nxt, cut)
            restarted = usage.AgentUsage(state[0], state[1:])
            for line in lines:
                if line[0] >= state[0]:
                    restarted.feed(*line)
            self.assertEqual(restarted.total(), whole.total(), f"在第 {cut} 行之后落盘")
            self.assertEqual(restarted.state(), whole.state(), cut)

    def test_line_without_id_seals_immediately(self):
        au = usage.AgentUsage()
        au.feed(0, 10, None, (1, 1, 1, 1))
        au.feed(10, 20, None, (2, 0, 0, 0))
        self.assertEqual((au.total(), au.state()), ([3, 1, 1, 1], [20, 3, 1, 1, 1]))
        # 没有可用 id 的行不占"未封口"的位置：之后的消息照常从自己的起点开始
        au.feed(20, 30, "a", (5, 0, 0, 0))
        au.feed(30, 40, "b", (4, 0, 0, 0))
        self.assertEqual((au.total(), au.state()), ([12, 1, 1, 1], [30, 8, 1, 1, 1]))

    def test_state_roundtrip_drops_malformed(self):
        mapping = {"agent-b.jsonl": usage.AgentUsage(300, (1, 2, 3, 4)),
                   "agent-a.jsonl": usage.AgentUsage(50, (5, 0, 0, 0))}
        listed = usage.AgentUsage.to_list(mapping)
        self.assertEqual(listed, [["agent-a.jsonl", 50, 5, 0, 0, 0],
                                  ["agent-b.jsonl", 300, 1, 2, 3, 4]])
        restored = usage.AgentUsage.from_list(listed + [
            "bad", None, ["agent-c.jsonl", 1, 2], ["agent-c.jsonl", 1, 2, 3, 4, 5, 6],
            ["agent-c.jsonl", -1, 0, 0, 0, 0], ["agent-c.jsonl", 1, -1, 0, 0, 0],
            ["", 0, 0, 0, 0, 0], [7, 0, 0, 0, 0, 0], ["agent-c.jsonl", 1.5, 0, 0, 0, 0],
            ["agent-c.jsonl", True, 0, 0, 0, 0]])
        self.assertEqual(set(restored), {"agent-a.jsonl", "agent-b.jsonl"})
        self.assertEqual(restored["agent-a.jsonl"].state(), [50, 5, 0, 0, 0])
        self.assertEqual(restored["agent-b.jsonl"].state(), [300, 1, 2, 3, 4])
        self.assertEqual((restored["agent-b.jsonl"].total(), restored["agent-b.jsonl"].pos),
                         ([1, 2, 3, 4], 300))
        self.assertEqual(usage.AgentUsage.from_list(None), {})
        self.assertEqual(usage.AgentUsage.from_list("bad"), {})

    def test_copy_feeds_independently(self):
        au = usage.AgentUsage()
        au.feed(0, 100, "X", (10, 1, 5, 0))
        au.feed(100, 200, "X", (12, 1, 5, 0))
        dup = au.copy()
        dup.pos = 200
        dup.feed(200, 300, "Y", (20, 2, 0, 0))
        # pos 由调用方按 scan_usage_lines 的返回值推进，feed 不动它
        self.assertEqual((dup.state(), dup.pos), ([200, 12, 1, 5, 0], 200))
        self.assertEqual((au.state(), au.pos), ([0, 0, 0, 0, 0], 0))
        self.assertEqual(au.total(), [12, 1, 5, 0])


class ScanUsageLinesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "agent-x.jsonl"

    def test_scan_usage_lines_feeds_countable_lines_and_leaves_partial_line(self):
        lines = [json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n",
                 json.dumps(assistant("m1", (10, 1, 0, 0))) + "\n",
                 json.dumps(assistant("m2", (20, 2, 0, 0))) + "\n"]
        data = "".join(lines).encode()
        first_end = len(lines[0])
        second_end = first_end + len(lines[1])
        half = second_end + 5                        # 第三行只写到一半
        self.path.write_bytes(data[:half])
        got = []
        ret = usage.scan_usage_lines(self.path, 0, lambda *a: got.append(a))
        self.assertEqual(ret, second_end, "半行留置：返回它的起点")
        self.assertEqual(got, [(first_end, second_end, "m1", (10, 1, 0, 0))])
        # limit 切在行中间：这一行不交，返回它的起点
        got.clear()
        self.assertEqual(
            usage.scan_usage_lines(self.path, 0, lambda *a: got.append(a), limit=half + 3),
            second_end)
        self.assertEqual(got, [(first_end, second_end, "m1", (10, 1, 0, 0))])
        # 补全半行后从返回值接着扫：只收到第三行，读到文件末尾
        with self.path.open("ab") as f:
            f.write(data[half:])
        got.clear()
        end = usage.scan_usage_lines(self.path, ret, lambda *a: got.append(a))
        self.assertEqual(end, len(data))
        self.assertEqual(got, [(second_end, len(data), "m2", (20, 2, 0, 0))])
        got.clear()
        self.assertEqual(usage.scan_usage_lines(self.path, end, lambda *a: got.append(a)),
                         len(data))
        self.assertEqual(got, [])

    def test_scan_usage_lines_missing_file_and_stop(self):
        self.assertIsNone(usage.scan_usage_lines(self.path, 0, lambda *a: None))
        self.path.write_bytes(
            json.dumps(assistant("m1", (10, 1, 0, 0))).encode() + b"\n")
        self.assertIs(usage.scan_usage_lines(
            self.path, 0, lambda *a: self.fail("中止后不应再喂行"),
            should_stop=lambda: True), usage.RECOUNT_ABORTED)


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
