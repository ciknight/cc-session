"""托管进程 stream-json 的 thinking / tool_use 流式预览。

这些事件只通过 transient SSE 推给网页，不进 recent；转录落盘后由前端对账移除。
"""
import io
import itertools
import json
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
from claude_sessions import config, hosted


class HostedStreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.root / "config")
        self.config_patch.start()
        self.mon = monitor.Monitor(600)
        self.host = hosted.Hosted(self.mon, str(self.root))
        self.host.session_id = "sid"
        self.events = []
        self.host._emit_session_event = self._capture
        self.job = {"id": "job-1", "session": "sid", "started_at": 1}
        with self.host.ready:
            self.host.current = self.job
            self.host.stream_job = self.job

    def tearDown(self):
        self.config_patch.stop()
        self.tmp.cleanup()

    def _capture(self, kind, data, transient=False):
        self.events.append((kind, data, transient))

    def _stream(self, event, **extra):
        obj = {"type": "stream_event", "event": event}
        obj.update(extra)
        self.host._on_stream_event(obj)

    def _parts(self, phase=None):
        return [data for kind, data, _ in self.events
                if kind == "stream_part" and (phase is None or data["phase"] == phase)]

    def test_text_frames_and_info_never_publish_split_secret(self):
        token_body = "SYNTHETIC012345678901234567"
        clock = itertools.count(1.0, 0.1)
        with patch.object(hosted.util, "now_ts", lambda: next(clock)):
            for chunk in ["普通文本 ", *"sk-ant-", *token_body, "\n完成"]:
                self._stream({"type": "content_block_delta", "index": 0,
                              "delta": {"type": "text_delta", "text": chunk}})
                text = self.host.info()["stream_text"]
                self.assertNotIn("sk-", text)
                self.assertNotIn("SYNT", text)
                self.assertTrue(text.startswith("普通文本 "))
        events = [data for name, data, _ in self.events if name == "turn_delta"]
        self.assertTrue(all("sk-" not in e["text"] and "SYNT" not in e["text"] for e in events))
        self.assertEqual(events[-1]["text"], "普通文本 <redacted-token>\n完成")
        self.assertEqual(self.host.info()["stream_revision"], events[-1]["revision"])
        self.assertTrue(all(a["revision"] < b["revision"] for a, b in zip(events, events[1:])))

    def test_independent_text_block_finishes_pending_prefix_without_joining_next(self):
        def start(index, text):
            self._stream({"type": "content_block_start", "index": index,
                          "content_block": {"type": "text", "text": text}})

        start(0, "start sk-ant-")
        self._stream({"type": "content_block_stop", "index": 0})
        start(1, "second block")
        self._stream({"type": "content_block_stop", "index": 1})
        self.assertEqual(self.host.info()["stream_text"], "start <redacted-token>second block")

    def test_preempted_turn_cannot_take_over_live_text_of_the_next_job(self):
        def write(text):
            self._stream({"type": "content_block_delta", "index": 0,
                          "delta": {"type": "text_delta", "text": text}})

        write("previous sk-a")
        self.host._on_turn_preempted({})
        write("nt-SYNTHETIC012345678901234567")
        self.assertEqual(self.host.info()["stream_text"], "")
        self.assertEqual([d["text"] for k, d, _ in self.events if k == "turn_delta"][-1], "")
        new_job = {"id": "job-next", "session": "sid"}
        with self.host.ready:
            self.host._start_turn_locked(new_job)
        write("next turn")
        # 先收到新回合输出，再收旧回合的终态，不能清掉新回合的状态。
        self.host._finish_job(self.job, "cancelled", notify=False)
        self.assertEqual(self.host.info()["stream_text"], "next turn")

    def test_thinking_is_masked_before_the_preview_limit_and_done(self):
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "thinking", "thinking": "plan sk-a"}})
        with patch.object(hosted, "_STREAM_TEXT_LIMIT", 25):
            for text in ("nt-", "SYNTHETIC012345678901234567", "\nend"):
                self._stream({"type": "content_block_delta", "index": 0,
                              "delta": {"type": "thinking_delta", "thinking": text}})
            self._stream({"type": "content_block_stop", "index": 0})
        self.assertTrue(all("sk-" not in e.get("text", "") and "SYNT" not in e.get("text", "")
                            for e in self._parts()))
        self.assertEqual(self._parts("done")[0]["text"], "plan <redacted-token>\nend")

    def test_tool_preview_and_task_snapshot_mask_before_clipping(self):
        self._task_tracker()
        token = "sk-ant-SYNTHETIC012345678901234567"
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "tool_use", "id": "toolu_b", "name": "Bash"}})
        raw = json.dumps({"command": "p" * 485 + " " + token + " tail"})
        for chunk in (raw[:495], raw[495:]):
            self._stream({"type": "content_block_delta", "index": 0,
                          "delta": {"type": "input_json_delta", "partial_json": chunk}})
        self._stream({"type": "content_block_stop", "index": 0})
        self.host._on_task_started({"task_id": "task-1", "tool_use_id": "toolu_b",
                                    "description": token})
        value = self.host.live_outputs()[0]
        self.assertEqual(value["input"], self._parts("done")[0]["input"])
        self.assertNotIn("sk-ant-", value["input"]["command"])
        self.assertEqual(value["description"], "<redacted-token>")

    def test_stderr_tail_masks_private_key_before_discarding_old_lines(self):
        secret = b"SYNTHETICPRIVATEPAYLOAD"
        self.host.proc = SimpleNamespace(stderr=io.BytesIO(
            b"-----BEGIN PRIVATE KEY-----\n" + (secret + b"\n") * 40
            + b"-----END PRIVATE KEY-----\nnormal error\n"), pid=123, poll=lambda: 0)
        self.host._read_err()
        tail = self.host.info()["stderr_tail"]
        self.assertNotIn(secret.decode(), "\n".join(tail))
        self.assertIn("normal error", tail)

    def test_api_retry_structured_error_is_masked_in_info_and_event(self):
        token = "ghp_" + "R" * 36
        line = json.dumps({"type": "system", "subtype": "api_retry", "attempt": 1,
                           "max_retries": 3, "error_status": 503,
                           "error": {"message": "boom " + token,
                                     "formatted": "网关错误 " + token}})
        self.host.proc = SimpleNamespace(
            stdout=io.BytesIO((line + "\n").encode()), poll=lambda: 0, pid=123)
        self.host._read_frames()
        retry = self.host.info()["last_api_retry"]
        self.assertNotIn(token, json.dumps(retry))
        self.assertIn("<redacted-token>", json.dumps(retry))
        events = [data for kind, data, _ in self.events if kind == "hosted_api_retry"]
        self.assertTrue(events)
        self.assertNotIn(token, json.dumps(events))

    def test_stream_parts_carry_strictly_increasing_revision(self):
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "thinking", "thinking": ""}})
        self._stream({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "thinking_delta", "thinking": "步骤一 "}})
        self._stream({"type": "content_block_stop", "index": 0})
        revisions = [part["revision"] for part in self._parts()]
        self.assertEqual(len(revisions), 3)
        self.assertTrue(all(a < b for a, b in zip(revisions, revisions[1:])),
                        revisions)

    def test_reused_text_index_finalizes_older_block_without_losing_newer(self):
        def start(text):
            self._stream({"type": "content_block_start", "index": 0,
                          "content_block": {"type": "text", "text": text}})

        self._stream({"type": "message_start", "message": {"id": "m1"}})
        start("first sk-an")
        self._stream({"type": "message_start", "message": {"id": "m2"}})
        start("second ")
        with self.host.ready:
            final = self.host._final_text_locked(self.job)
            remaining = [s for s in self.host.stream_blocks.values()
                         if s.get("kind") == "text"]
            index = dict(self.host.stream_index)
        self.assertEqual(final, "first <redacted-token>second ")
        self.assertEqual(remaining, [])
        self.assertEqual(index, {})

    def test_thinking_streams_cumulative_text_and_duration(self):
        clock = itertools.count(1.0, 0.1)
        with patch.object(hosted.util, "now_ts", lambda: next(clock)):
            self._stream({"type": "message_start",
                          "message": {"id": "msg-1"}})
            self._stream({"type": "content_block_start", "index": 0,
                          "content_block": {"type": "thinking", "thinking": ""}})
            for chunk in ("你", "好", "世界"):
                self._stream({"type": "content_block_delta", "index": 0,
                              "delta": {"type": "thinking_delta", "thinking": chunk}})
            self._stream({"type": "content_block_stop", "index": 0})

        starts = self._parts("start")
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["id"], "msg-1:0")
        self.assertEqual(starts[0]["kind"], "thinking")
        self.assertTrue(self.events[0][2], "流式事件必须是 transient")

        deltas = self._parts("delta")
        self.assertEqual([d["text"] for d in deltas], ["你", "你好", "你好世界"])

        done = self._parts("done")[0]
        self.assertEqual(done["text"], "你好世界")
        self.assertIsInstance(done["duration_ms"], int)
        self.assertEqual(self.host.stream_blocks["msg-1:0"]["done"], True)

        # done 之后的迟到增量不能恢复活动块
        self._stream({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "thinking_delta", "thinking": "！"}})
        self.assertEqual(self._parts("done")[0]["text"], "你好世界")

    def test_thinking_text_is_capped(self):
        with patch.object(hosted, "_STREAM_TEXT_LIMIT", 10):
            self._stream({"type": "message_start", "message": {"id": "msg-cap"}})
            self._stream({"type": "content_block_start", "index": 0,
                          "content_block": {"type": "thinking", "thinking": ""}})
            for chunk in ("1234567890", "abcdefghij"):
                self._stream({"type": "content_block_delta", "index": 0,
                              "delta": {"type": "thinking_delta",
                                        "thinking": chunk}})
            self._stream({"type": "content_block_stop", "index": 0})
        done = self._parts("done")[0]
        self.assertEqual(done["text"], "1234567890")
        self.assertTrue(done["truncated"])

    def test_repeated_index_without_message_id_starts_new_block(self):
        # 旧版 CLI 可能不发 message_start：同一 index 的第二段思考不能覆盖已结束的第一段
        for chunk in ("第一段", "第二段"):
            self._stream({"type": "content_block_start", "index": 0,
                          "content_block": {"type": "thinking", "thinking": ""}})
            self._stream({"type": "content_block_delta", "index": 0,
                          "delta": {"type": "thinking_delta", "thinking": chunk}})
            self._stream({"type": "content_block_stop", "index": 0})
        done = self._parts("done")
        self.assertEqual([d["text"] for d in done], ["第一段", "第二段"])
        self.assertNotEqual(done[0]["id"], done[1]["id"])

    def test_tool_input_is_buffered_until_block_stop(self):
        self._stream({"type": "message_start", "message": {"id": "msg-2"}})
        self._stream({"type": "content_block_start", "index": 1,
                      "content_block": {"type": "tool_use", "id": "toolu_1",
                                        "name": "Bash", "input": {}}})
        for chunk in ('{"command"', ': "ls"}', ""):
            self._stream({"type": "content_block_delta", "index": 1,
                          "delta": {"type": "input_json_delta",
                                    "partial_json": chunk}})
        self._stream({"type": "content_block_stop", "index": 1})

        start = self._parts("start")[0]
        self.assertEqual(start["kind"], "tool")
        self.assertEqual(start["name"], "Bash")
        self.assertEqual(start["tool_use_id"], "toolu_1")
        # 参数生成期间不转发半截 JSON
        self.assertEqual(self._parts("delta"), [])

        done = self._parts("done")[0]
        self.assertEqual(done["id"], "toolu_1")
        self.assertEqual(done["input"], {"command": "ls"})
        self.assertTrue(done["input_ok"])
        self.assertFalse(done["truncated"])

    def test_malformed_input_does_not_raise(self):
        self._stream({"type": "message_start", "message": {"id": "msg-3"}})
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "tool_use", "id": "toolu_bad",
                                        "name": "Edit", "input": {}}})
        self._stream({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "input_json_delta",
                                "partial_json": '{"file_path": '}})
        self._stream({"type": "content_block_stop", "index": 0})

        done = self._parts("done")[0]
        self.assertFalse(done["input_ok"])
        self.assertEqual(done["input"], {})

        # 畸形帧本身也不能抛异常（否则 stdout 读线程会死）
        self._stream(None)
        self._stream({"type": "content_block_delta", "index": 0, "delta": "bad"})
        self._stream({"type": "content_block_stop"})

    def test_subagent_and_stale_job_events_are_ignored(self):
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "thinking", "thinking": ""}},
                     parent_tool_use_id="agent-tool")
        self.assertEqual(self.events, [])

        with self.host.ready:
            self.host.current = None
        self._stream({"type": "content_block_start", "index": 1,
                      "content_block": {"type": "thinking", "thinking": ""}})
        self.assertEqual(self.events, [])

    def test_turn_cleanup_clears_preview_blocks(self):
        self._stream({"type": "message_start", "message": {"id": "msg-4"}})
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "thinking", "thinking": ""}})
        self.assertTrue(self.host.stream_blocks)

        self.host._on_conversation_reset({"new_conversation_id": "next"})
        self.assertEqual(self.host.stream_blocks, {})
        self.assertEqual(self.host.stream_index, {})

        # 重新建一个块，验证 _finish_job 也会清理
        with self.host.ready:
            self.host.current = self.job
            self.host.stream_job = self.job
        self._stream({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "thinking", "thinking": ""}})
        self.assertTrue(self.host.stream_blocks)
        with patch.object(self.mon, "_terminal_job_locked"), \
                patch.object(self.mon, "queue_changed"):
            self.host._finish_job(self.job, "completed", notify=False)
        self.assertEqual(self.host.stream_blocks, {})

    # ---------- 命令的实时输出 ----------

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


if __name__ == "__main__":
    unittest.main()