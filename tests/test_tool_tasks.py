"""ToolTaskTracker：跟着命令行写的任务输出文件读末尾，以 tool_output 事件发出。"""
import tempfile
import threading
import time
import unittest
import unittest.mock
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

    def test_truncation_does_not_expose_an_unknown_private_key_tail(self):
        self.start()
        payload = b"SYNTHETIC_PRIVATE_BODY"
        self.output("t-1.output", b"old\n-----BEGIN OPENSSH PRIVATE KEY-----\n" + payload)
        self.tracker.poll()
        first = self.tracker.snapshot()[0]
        self.assertNotIn(payload.decode(), first["text"])
        (self.folder / "t-1.output").write_bytes(payload + b"\n")
        self.tracker.poll()
        last = self.tracker.snapshot()[0]
        self.assertNotIn(payload.decode(), last["text"])
        self.assertEqual(last["generation"], first["generation"])
        self.assertGreater(last["revision"], first["revision"])
        self.assertEqual(last, self.outputs()[-1])
        self.assertTrue(self.tracker.finish("t-1"))
        self.assertGreater(self.outputs()[-1]["revision"], last["revision"])
        self.assertNotIn(payload.decode(), self.outputs()[-1]["text"])

    def test_different_open_file_is_never_read_at_old_offset(self):
        self.start()
        self.output("t-1.output", b"safe\n")
        self.tracker.poll()
        original = self.tracker.snapshot()[0]
        path = self.folder / "t-1.output"
        replacement = self.folder / "replacement"
        replacement.write_bytes(b"safe\nSYNTHETIC_PRIVATE_BODY\n")
        replacement.replace(path)
        self.tracker.poll()
        current = self.tracker.snapshot()[0]
        self.assertNotIn("SYNTHETIC_PRIVATE_BODY", current["text"])
        self.assertGreater(current["revision"], original["revision"])

    def test_changed_read_boundary_is_rejected_even_if_same_file_grows(self):
        self.start()
        self.output("t-1.output", b"plain\n")
        self.tracker.poll()
        (self.folder / "t-1.output").write_bytes(b"other\nSYNTHETIC_PRIVATE_BODY\n")
        self.tracker.poll()
        self.assertNotIn("SYNTHETIC_PRIVATE_BODY", self.tracker.snapshot()[0]["text"])

    def test_same_task_id_next_registration_has_a_different_generation(self):
        self.start()
        first = self.tracker.snapshot()[0]
        self.tracker.finish(first["task_id"])
        self.start()
        next_task = self.tracker.snapshot()[0]
        self.assertGreater(next_task["generation"], first["generation"])
        self.assertEqual(next_task["task_id"], first["task_id"])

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

    def test_tail_is_capped_after_masking_and_backlog_is_read_in_order(self):
        self.start()
        self.output("t-1.output", b"x" * 9000 + b"\n")
        self.tracker.poll()
        self.assertEqual(len(self.outputs()[-1]["text"]), tool_tasks.TAIL_CHARS)
        payload = b"DEFGHIJKLMNOPQRSTUVWXYZ0123456789" * 5
        newer = b"-----BEGIN OPENSSH PRIVATE KEY-----\n" + payload + b"\n"
        newer += b"-----END OPENSSH PRIVATE KEY-----\ntail\n"
        self.output("t-1.output", newer)
        with unittest.mock.patch.object(tool_tasks, "TICK_BYTES", 64):
            for consumed in range(64, len(newer) + 64, 64):
                self.tracker.poll()
                latest = self.tracker.snapshot()[0]
                self.assertNotIn(payload[:12].decode(), latest["text"])
                self.assertEqual(latest["bytes"], 9001 + min(consumed, len(newer)))
        self.assertEqual(latest["lines"], 5)
        self.assertTrue(latest["text"].endswith("<redacted-private-key>\ntail\n"))
        self.assertTrue(all(payload[:12].decode() not in e["text"] for e in self.outputs()))

    def test_token_across_ansi_and_decode_boundaries_is_never_published(self):
        self.start()
        chunks = [b"head\n\xe4", b"\xb8\xad sk-a\x1b[", b"32mnt-",
                  b"SYNTHETIC012345678901234567", b"\x1b[0m\ntail\n"]
        for chunk in chunks:
            self.output("t-1.output", chunk)
            self.tracker.poll()
            text = self.tracker.snapshot()[0]["text"]
            self.assertNotIn("sk-a", text)
            self.assertNotIn("SYNTHETIC", text)
        self.tracker.finish("t-1")
        self.assertEqual(self.outputs()[-1]["text"], "head\n中 <redacted-token>\ntail\n")
        self.assertEqual(self.outputs()[-1]["bytes"], sum(map(len, chunks)))
        self.assertTrue(all("sk-a" not in e["text"] for e in self.outputs()))

    def test_decoding_error_never_releases_pending_or_future_unknown_text(self):
        self.start()
        self.output("t-1.output", "中文\n-----BEGIN OPENSSH PRIVATE KEY-----\n".encode())
        self.tracker.poll()
        self.output("t-1.output", b"\xffSYNTHETIC_PRIVATE_BODY\n")
        self.tracker.poll()
        self.output("t-1.output", b"MORE_SYNTHETIC_PRIVATE_BODY\n")
        self.tracker.finish("t-1")
        self.assertTrue(all("SYNTHETIC_PRIVATE_BODY" not in e["text"] for e in self.outputs()))

    def test_finish_does_not_flush_unterminated_osc_payload(self):
        self.start()
        self.output("t-1.output", b"head\n\x1b]0;SYNTHETIC_OSC_PAYLOAD")
        self.tracker.finish("t-1")
        self.assertIn("head\n", self.outputs()[-1]["text"])
        self.assertNotIn("SYNTHETIC_OSC_PAYLOAD", self.outputs()[-1]["text"])
        self.assertNotIn("\x1b", self.outputs()[-1]["text"])

    def test_late_poll_does_not_revive_a_finished_task(self):
        self.start()
        self.output("t-1.output", b"line\n")
        self.tracker.finish("t-1", "completed")
        self.output("t-1.output", b"more\n")
        self.tracker.poll()
        self.tracker.note_status("t-1", "running")
        self.assertEqual(len(self.outputs()), 1)
        self.assertTrue(self.outputs()[0]["done"])

    def test_count_includes_a_task_until_its_done_event_is_delivered(self):
        # 看到 tool_output（哪怕是结束事件）的调用方随后查数量，两者要对得上
        seen = []

        def emit(data):
            seen.append((data["done"], self.tracker.count(), self.tracker.snapshot()))
        self.tracker.emit = emit
        self.start()
        self.output("t-1.output", b"line\n")
        self.tracker.poll()
        self.tracker.finish("t-1", "completed")
        self.assertEqual([(done, count) for done, count, _ in seen], [(False, 1), (True, 1)])
        self.assertEqual(seen[0][2][0]["task_id"], "t-1")
        self.assertEqual(seen[1][2], [])          # 结束事件发出时快照里已经没有它
        self.assertEqual(self.tracker.count(), 0)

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
        self.assertNotIn("�", "".join(e["text"] for e in self.outputs()))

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
