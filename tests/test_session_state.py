import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import monitor
from claude_sessions import config, usage, util


class SessionStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.sess = monitor.Session("sid-1", Path(self.temp.name) / "session.jsonl")
        self.mon = monitor.Monitor(stale_after=300)
        self.now = 1_700_000_000
        self.clock = patch.object(util, "now_ts", return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.addCleanup(self.temp.cleanup)

    def line(self, typ, content, timestamp=None, stop_reason=None, usage=None,
             mid=None, model=None, **fields):
        message = {"content": content}
        if stop_reason is not None:
            message["stop_reason"] = stop_reason
        if usage is not None:
            message["usage"] = usage
        if mid is not None:
            message["id"] = mid
        if model is not None:
            message["model"] = model
        obj = {
            "type": typ,
            "timestamp": timestamp or self.timestamp(self.now),
            "message": message,
            **fields,
        }
        self.mon.handle_line(self.sess, json.dumps(obj))

    @staticmethod
    def timestamp(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")

    def start_agent_and_finish_main_turn(self, agent_id="agent-call-1"):
        self.line("assistant", [{
            "type": "tool_use",
            "id": agent_id,
            "name": "Agent",
            "input": {"description": "Run a subagent"},
        }], stop_reason="tool_use")
        self.line("assistant", [{"type": "text", "text": "Done"}], stop_reason="end_turn")

    def test_image_only_user_message_advances_input_state_without_base64_event(self):
        events = []
        self.mon.first_scan_done = True
        self.mon.emit = lambda sess, kind, data, transient=False: events.append((kind, data))
        self.line("user", [{"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": "aW1hZ2U="}}])
        self.assertEqual(self.sess.user_msgs, 1)
        self.assertEqual(self.sess.last_input_ts, self.now)
        self.assertEqual(self.sess.first_user, "[图片 1 张]")
        self.assertEqual(self.sess.last_user, "[图片 1 张]")
        self.assertEqual(self.sess.state, "working")
        user_events = [data for kind, data in events if kind == "user_message"]
        self.assertEqual(user_events, [{"text": "[图片 1 张]"}])

    def test_turn_finished_event_includes_duration(self):
        events = []
        self.mon.first_scan_done = True
        self.mon.emit = lambda sess, kind, data, transient=False: events.append((kind, data))
        self.line("user", "hello")
        self.sess.last_input_ts = self.now - 42
        self.line("assistant", [{"type": "text", "text": "done"}], stop_reason="end_turn")
        finished = [d for k, d in events if k == "turn_finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["duration"], 42)

    def test_task_tool_is_tracked_as_subagent(self):
        self.line("assistant", [{
            "type": "tool_use",
            "id": "task-call-1",
            "name": "Task",
            "input": {"description": "Run a subagent", "prompt": "do work"},
        }], stop_reason="tool_use")
        self.line("assistant", [{"type": "text", "text": "waiting"}], stop_reason="end_turn")
        self.assertEqual(len(self.sess.subagents), 1)
        entry = self.sess.subagents[0]
        self.assertEqual(entry["tid"], "task-call-1")
        self.assertEqual(entry["description"], "Run a subagent")
        self.assertEqual(entry["prompt"], "do work")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")

        self.line("user", [{"type": "tool_result", "tool_use_id": "task-call-1",
                            "content": "finished"}])
        self.line("assistant", [{"type": "text", "text": "All done"}], stop_reason="end_turn")
        self.assertEqual(entry["state"], "done")

    def test_active_agent_keeps_session_working_after_main_turn_ends(self):
        self.start_agent_and_finish_main_turn()

        self.assertEqual(self.sess.state, "idle")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")

    def test_matching_agent_result_allows_idle_after_main_turn_ends(self):
        self.start_agent_and_finish_main_turn()
        self.line("user", [{"type": "tool_result", "tool_use_id": "agent-call-1", "content": "Finished"}])
        self.line("assistant", [{"type": "text", "text": "All done"}], stop_reason="end_turn")

        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "idle")

    def test_unmatched_tool_result_does_not_clear_active_agent(self):
        self.start_agent_and_finish_main_turn()
        self.line("user", [{"type": "tool_result", "tool_use_id": "other-call", "content": "Finished"}])
        self.line("assistant", [{"type": "text", "text": "Still waiting"}], stop_reason="end_turn")

        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")

    def test_error_tool_result_clears_matching_active_agent(self):
        self.start_agent_and_finish_main_turn()
        self.line("user", [{
            "type": "tool_result",
            "tool_use_id": "agent-call-1",
            "content": "Agent failed",
            "is_error": True,
        }])
        self.line("assistant", [{"type": "text", "text": "Agent failure handled"}], stop_reason="end_turn")

        self.assertNotIn("agent-call-1", self.sess.active_agents)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "idle")

    def test_stale_state_takes_precedence_over_active_agent(self):
        stale_ts = self.now - self.mon.stale_after - 1
        self.line("assistant", [{
            "type": "tool_use",
            "id": "agent-call-1",
            "name": "Agent",
            "input": {"description": "Run a subagent"},
        }], timestamp=self.timestamp(stale_ts), stop_reason="tool_use")

        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "stale")

    def test_stale_threshold_is_strictly_greater_than_elapsed_time(self):
        boundary_ts = self.now - self.mon.stale_after
        self.line("assistant", [{
            "type": "tool_use",
            "id": "agent-call-1",
            "name": "Agent",
            "input": {"description": "Run a subagent"},
        }], timestamp=self.timestamp(boundary_ts), stop_reason="tool_use")

        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")

    def test_subagent_entry_running_then_done(self):
        self.line("assistant", [{
            "type": "tool_use", "id": "a1", "name": "Agent",
            "input": {"description": "scan code", "subagent_type": "Explore"},
        }], stop_reason="tool_use")
        sub = self.sess.subagents[0]
        self.assertEqual(sub["tid"], "a1")
        self.assertEqual(sub["state"], "running")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["subagents_running"], 1)

        self.line("user", [{"type": "tool_result", "tool_use_id": "a1", "content": "ok"}])
        self.assertEqual(self.sess.subagents[0]["state"], "done")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["subagents_running"], 0)

    def test_interrupted_agent_collected_at_turn_duration(self):
        # 回合被中断时不会有 tool_result：turn_duration 权威结束时把运行中条目收尾
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "scan"}}], stop_reason="tool_use")
        self.mon.handle_line(self.sess, json.dumps({
            "type": "system", "subtype": "turn_duration", "durationMs": 1234,
            "timestamp": self.timestamp(self.now),
        }))
        self.assertEqual(self.sess.subagents[0]["state"], "done")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["subagents_running"], 0)

    def test_async_agent_launch_result_keeps_running(self):
        # 后台异步 Agent 的 tool_result 只是"已启动"确认（行级 toolUseResult.isAsync），
        # 真正的完成信号是后续 task-notification；期间条目保持 running、会话保持 working
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "bg"}}], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "launched"}],
                  toolUseResult={"isAsync": True, "status": "async_launched"})
        self.assertEqual(self.sess.subagents[0]["state"], "running")
        self.assertTrue(self.sess.subagents[0].get("async"))
        self.assertIn("a1", self.sess.active_agents)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["subagents_running"], 1)

    def test_task_notification_finishes_async_agent(self):
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "bg"}}], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "launched"}],
                  toolUseResult={"isAsync": True})
        self.line("user", [{"type": "text", "text":
                            "<task-notification>\n<task-id>x</task-id>\n"
                            "<tool-use-id>a1</tool-use-id>\n<status>completed</status>\n"
                            "</task-notification>"}])
        self.assertEqual(self.sess.subagents[0]["state"], "done")
        self.assertNotIn("a1", self.sess.active_agents)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["subagents_running"], 0)

    def test_turn_duration_sweep_skips_async_agent(self):
        # 异步子代理跨回合运行：主回合 turn_duration 不能把它当中断残留收尾
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "bg"}}], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "launched"}],
                  toolUseResult={"isAsync": True})
        self.mon.handle_line(self.sess, json.dumps({
            "type": "system", "subtype": "turn_duration", "durationMs": 1234,
            "timestamp": self.timestamp(self.now),
        }))
        self.assertEqual(self.sess.subagents[0]["state"], "running")
        self.line("user", [{"type": "text", "text":
                            "<task-notification>\n<tool-use-id>a1</tool-use-id>\n"
                            "</task-notification>"}])
        self.assertEqual(self.sess.subagents[0]["state"], "done")

    def test_interrupted_agent_active_set_cleared_at_turn_duration(self):
        # 中断的同步 Agent 不会再有 tool_result：turn_duration 清扫条目的同时
        # 必须收敛 active_agents，否则 _set_idle 永不触发、会话永久 working
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "scan"}}], stop_reason="tool_use")
        for _ in range(2):
            self.mon.handle_line(self.sess, json.dumps({
                "type": "system", "subtype": "turn_duration", "durationMs": 1234,
                "timestamp": self.timestamp(self.now),
            }))
        self.assertEqual(self.sess.subagents[0]["state"], "done")
        self.assertEqual(self.sess.active_agents, set())
        self.assertEqual(self.sess.state, "idle")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "idle")

    def test_async_agent_survives_turn_duration_in_active_set(self):
        # 异步子代理跨回合运行：turn_duration 后仍留在 active_agents 保持 working，
        # 直到 task-notification 才解除；随后回合结束可正常回到 idle
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "bg"}}], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "launched"}],
                  toolUseResult={"isAsync": True})
        self.mon.handle_line(self.sess, json.dumps({
            "type": "system", "subtype": "turn_duration", "durationMs": 1234,
            "timestamp": self.timestamp(self.now),
        }))
        self.assertIn("a1", self.sess.active_agents)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")
        self.line("user", [{"type": "text", "text":
                            "<task-notification>\n<tool-use-id>a1</tool-use-id>\n"
                            "</task-notification>"}])
        self.assertEqual(self.sess.active_agents, set())
        self.mon.handle_line(self.sess, json.dumps({
            "type": "system", "subtype": "turn_duration", "durationMs": 1234,
            "timestamp": self.timestamp(self.now),
        }))
        self.assertEqual(self.sess.state, "idle")

    def test_stale_session_downgrades_sync_running_subagent_in_output(self):
        # 父进程异常退出会留下截断转录：tool_result/turn_duration 都不会再来。
        # 输出层把会话已停滞时的非 async 运行条目降级为 stale，累计状态不动
        stale_ts = self.now - self.mon.stale_after - 1
        self.line("assistant", [{
            "type": "tool_use", "id": "a1", "name": "Agent",
            "input": {"description": "scan", "subagent_type": "Explore"},
        }], timestamp=self.timestamp(stale_ts), stop_reason="tool_use")
        s = self.sess.summary(self.mon.stale_after)
        self.assertEqual(s["state"], "stale")
        self.assertEqual(s["subagents_running"], 0)
        detail = self.sess.detail(self.mon.stale_after)
        self.assertEqual(detail["subagents"][0]["state"], "stale")
        # 内部累计状态保持 running，会话恢复活跃时不误报 done
        self.assertEqual(self.sess.subagents[0]["state"], "running")

    def test_stale_output_keeps_async_subagent_running(self):
        # 异步子代理没有回合寿命：父会话停滞时仍可能在后台运行，不降级
        stale_ts = self.now - self.mon.stale_after - 1
        self.line("assistant", [{
            "type": "tool_use", "id": "a1", "name": "Agent",
            "input": {"description": "bg"}},
        ], timestamp=self.timestamp(stale_ts), stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "launched"}],
                  timestamp=self.timestamp(stale_ts),
                  toolUseResult={"isAsync": True})
        s = self.sess.summary(self.mon.stale_after)
        self.assertEqual(s["state"], "stale")
        self.assertEqual(s["subagents_running"], 1)
        detail = self.sess.detail(self.mon.stale_after)
        self.assertEqual(detail["subagents"][0]["state"], "running")

    def test_task_notification_in_queue_operation_line_finishes_async_agent(self):
        # 新版 CLI 把 task-notification 写成 queue-operation 行（content 为字符串），
        # 而不是 user 消息；同样要按 tool-use-id 配对收尾异步子代理
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "bg"}}], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "launched"}],
                  toolUseResult={"isAsync": True})
        self.mon.handle_line(self.sess, json.dumps({
            "type": "queue-operation", "operation": "enqueue",
            "content": "<task-notification>\n<task-id>x</task-id>\n"
                       "<tool-use-id>a1</tool-use-id>\n<status>completed</status>\n"
                       "</task-notification>",
            "timestamp": self.timestamp(self.now),
        }))
        self.assertEqual(self.sess.subagents[0]["state"], "done")
        self.assertNotIn("a1", self.sess.active_agents)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["subagents_running"], 0)

    def test_subagent_entry_error_on_error_result(self):
        self.line("assistant", [{
            "type": "tool_use", "id": "a1", "name": "Agent",
            "input": {"description": "scan"},
        }], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1",
                            "content": "boom", "is_error": True}])
        self.assertEqual(self.sess.subagents[0]["state"], "error")

    def test_detail_orders_running_subagents_first(self):
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Agent",
                                 "input": {"description": "first"}}], stop_reason="tool_use")
        self.line("user", [{"type": "tool_result", "tool_use_id": "a1", "content": "ok"}])
        self.line("assistant", [{"type": "tool_use", "id": "a2", "name": "Agent",
                                 "input": {"description": "second"}}], stop_reason="tool_use")
        subs = self.sess.detail(self.mon.stale_after)["subagents"]
        self.assertEqual([s["description"] for s in subs], ["second", "first"])

    def test_detail_lists_subagents_newest_first_without_reordering_internal_list(self):
        older = {"type": "general-purpose", "description": "older", "ts": 100}
        newer = {"type": "general-purpose", "description": "newer", "ts": 200}
        self.sess.subagents.extend([older, newer])

        detail = self.sess.detail(self.mon.stale_after)

        self.assertEqual([agent["ts"] for agent in detail["subagents"]], [200, 100])
        self.assertEqual([agent["ts"] for agent in self.sess.subagents], [100, 200])

    def test_turn_duration_wins_over_end_turn(self):
        self.line("user", [{"type": "text", "text": "do it"}])
        self.line("assistant", [{"type": "text", "text": "working"}], stop_reason="end_turn")
        self.line("system", [], subtype="turn_duration")
        self.assertTrue(self.sess.saw_turn_duration)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "idle")

    def test_end_turn_is_fallback_without_turn_duration(self):
        self.line("user", [{"type": "text", "text": "hi"}])
        self.line("assistant", [{"type": "text", "text": "done"}], stop_reason="end_turn")
        self.assertFalse(self.sess.saw_turn_duration)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "idle")

    def test_end_turn_fallback_records_when_the_turn_finished(self):
        # 托管（SDK）模式的命令行不写 turn_duration：回合什么时候正常收尾只有这个信号
        self.line("user", [{"type": "text", "text": "hi"}], timestamp=self.timestamp(self.now))
        self.assertIsNone(self.sess.last_end_turn_ts)
        self.line("assistant", [{"type": "text", "text": "done"}], stop_reason="end_turn",
                  timestamp=self.timestamp(self.now + 5))
        self.assertEqual(self.sess.last_end_turn_ts, self.now + 5)
        # 回合里有工具还没回传：不算收尾
        self.line("assistant", [{"type": "tool_use", "id": "a1", "name": "Bash", "input": {}}],
                  stop_reason="end_turn", timestamp=self.timestamp(self.now + 9))
        self.assertEqual(self.sess.last_end_turn_ts, self.now + 5)
        # 见过 turn_duration 的会话之后改走托管（不再写 turn_duration）：收尾时间照样记录
        self.line("system", [], subtype="turn_duration", timestamp=self.timestamp(self.now + 12))
        self.line("user", [{"type": "text", "text": "again"}], timestamp=self.timestamp(self.now + 20))
        self.line("assistant", [{"type": "text", "text": "ok"}], stop_reason="end_turn",
                  timestamp=self.timestamp(self.now + 25))
        self.assertEqual((self.sess.last_turn_end_ts, self.sess.last_end_turn_ts),
                         (self.now + 12, self.now + 25))
        # 状态照旧只认 turn_duration（既有设计）：这里只记录收尾时间，不改状态机
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")
        # 随扫描缓存保存与恢复；旧缓存没有这个键时保持为空
        restored = monitor.Session("sid-1", self.sess.path)
        restored.restore_cache(self.sess.cache_state())
        self.assertEqual(restored.last_end_turn_ts, self.now + 25)
        legacy = monitor.Session("sid-1", self.sess.path)
        legacy.restore_cache({})
        self.assertIsNone(legacy.last_end_turn_ts)

    def test_tool_result_and_meta_do_not_advance_last_input(self):
        self.line("user", [{"type": "text", "text": "real input"}], timestamp=self.timestamp(self.now))
        self.assertEqual(self.sess.last_input_ts, self.now)
        later = self.now + 10
        self.line("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
                  timestamp=self.timestamp(later))
        self.line("user", [{"type": "text", "text": "injected"}], isMeta=True,
                  timestamp=self.timestamp(later + 10))
        self.assertEqual(self.sess.last_input_ts, self.now)

    def test_injected_prompt_does_not_advance_last_input(self):
        self.line("user", [{"type": "text", "text": "injected"}],
                  origin={"kind": "coordinator"}, timestamp=self.timestamp(self.now))
        self.assertIsNone(self.sess.last_input_ts)

    def test_sdk_and_typed_prompt_sources_are_real_input(self):
        for i, source in enumerate(("sdk", "typed", "queued")):
            self.line("user", [{"type": "text", "text": "real"}],
                      promptSource=source, timestamp=self.timestamp(self.now + i))
            self.assertEqual(self.sess.last_input_ts, self.now + i)
        self.line("user", [{"type": "text", "text": "system"}],
                  promptSource="system", timestamp=self.timestamp(self.now + 10))
        self.assertEqual(self.sess.last_input_ts, self.now + 2, "system 注入不应推进 last_input")

    def test_pending_tool_keeps_working_after_end_turn(self):
        self.line("user", [{"type": "text", "text": "go"}])
        self.line("assistant", [{"type": "tool_use", "id": "tool-1", "name": "Bash",
                                 "input": {"command": "sleep 1"}}], stop_reason="tool_use")
        self.line("assistant", [{"type": "text", "text": "waiting"}], stop_reason="end_turn")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")
        self.line("user", [{"type": "tool_result", "tool_use_id": "tool-1", "content": "ok"}])
        self.line("system", [], subtype="turn_duration")
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "idle")

    def test_reply_events_include_latest_context_tokens(self):
        self.mon.first_scan_done = True
        self.line("user", "你好")
        self.line("assistant", [{"type": "text", "text": "完成"}], stop_reason="end_turn",
                  usage={"input_tokens": 20, "cache_read_input_tokens": 1000,
                         "cache_creation_input_tokens": 5, "output_tokens": 8})
        self.assertEqual([(ev["type"], ev["data"].get("context_tokens"))
                          for ev in self.sess.recent if ev["type"] in ("assistant_message", "turn_finished")],
                         [("assistant_message", 1033), ("turn_finished", 1033)])

    def test_context_tokens_use_latest_usage_not_sum(self):
        self.line("assistant", [{"type": "text", "text": "a"}], usage={
            "input_tokens": 10, "output_tokens": 2,
            "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4})
        self.assertEqual(self.sess.context_tokens, 19)
        self.line("assistant", [{"type": "text", "text": "b"}], usage={
            "input_tokens": 5, "output_tokens": 1})
        self.assertEqual(self.sess.context_tokens, 6)
        self.assertEqual(self.sess.tokens["input"], 15)

    def test_compact_boundary_resets_context_to_post_tokens(self):
        # /compact 成功后到下一条回复之前没有 assistant 行，上下文只能取压缩边界自带的
        # postTokens；否则一直停在压缩前的大小（手动压缩后会一直停到用户再发消息）
        self.mon.first_scan_done = True
        self.line("user", "你好")
        self.line("assistant", [{"type": "text", "text": "完成"}], stop_reason="end_turn",
                  usage={"input_tokens": 175, "cache_read_input_tokens": 419840,
                         "cache_creation_input_tokens": 0, "output_tokens": 513})
        self.assertEqual(self.sess.context_tokens, 420528)
        self.line("system", [], subtype="compact_boundary",
                  compactMetadata={"trigger": "manual", "preTokens": 420528, "postTokens": 15510})
        self.assertEqual(self.sess.context_tokens, 15510)
        self.assertEqual(self.sess.compacted_at, self.now)
        self.assertEqual([(ev["type"], ev["data"]) for ev in self.sess.recent
                          if ev["type"] == "context_compacted"],
                         [("context_compacted", {"at": self.now, "context_tokens": 15510})])
        # 下一条回复的 usage 是实际值（含系统提示与工具定义），照常覆盖
        self.line("assistant", [{"type": "text", "text": "继续"}], stop_reason="end_turn",
                  usage={"input_tokens": 400, "cache_read_input_tokens": 42000, "output_tokens": 30})
        self.assertEqual(self.sess.context_tokens, 42430)

    def test_compact_boundary_without_usable_post_tokens_keeps_context(self):
        # 旧版 CLI 没有 compactMetadata，或数值损坏：保持原值，不能变成 0 让 chip 消失
        self.line("assistant", [{"type": "text", "text": "完成"}],
                  usage={"input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 5})
        for meta in (None, {}, {"postTokens": None}, {"postTokens": 0}, {"postTokens": True},
                     {"postTokens": -3}, {"postTokens": "15510"}, "x"):
            self.line("system", [], subtype="compact_boundary", compactMetadata=meta)
            self.assertEqual(self.sess.context_tokens, 1005, meta)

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

    def test_summary_adds_agent_transcripts_to_subagent_tokens(self):
        self.line("assistant", [{"type": "text", "text": "sub"}],
                  usage={"input_tokens": 50, "output_tokens": 5}, mid="s1", model="m",
                  isSidechain=True)
        first, second = usage.AgentUsage(), usage.AgentUsage()
        first.feed(0, 100, "a1", (0, 10, 0, 0))
        second.feed(0, 100, "b1", (0, 7, 0, 0))
        self.sess.agent_usage = {"agent-a.jsonl": first, "agent-b.jsonl": second}
        self.assertEqual(self.sess.subagent_tokens["output"], 5, "内联行自己不受影响")
        for view in (self.sess.summary(300), self.sess.detail(300)):
            self.assertEqual(view["subagent_tokens"]["output"], 22)
            self.assertEqual(view["subagent_tokens"]["input"], 50)
        self.assertEqual(self.sess.summary(300)["tokens"]["output"], 0, "主对话 tokens 不受影响")

    def test_agent_usage_survives_cache_roundtrip(self):
        first = usage.AgentUsage()
        first.feed(0, 100, "a1", (10, 2, 3, 4))
        first.feed(100, 220, "a2", (5, 6, 7, 8))
        second = usage.AgentUsage()
        second.feed(0, 50, None, (1, 1, 1, 1))
        self.sess.agent_usage = {"agent-a.jsonl": first, "agent-b.jsonl": second}
        saved = json.loads(json.dumps(self.sess.cache_state()))
        self.assertEqual(saved["agent_usage"],
                         [["agent-a.jsonl", 100, 10, 2, 3, 4, [], None],
                          ["agent-b.jsonl", 50, 1, 1, 1, 1, [], None]])
        restored = monitor.Session("sid-1", self.sess.path)
        restored.restore_cache(dict(saved, agent_usage=saved["agent_usage"] + ["bad", ["x", 1, 2]]))
        self.assertEqual(set(restored.agent_usage), {"agent-a.jsonl", "agent-b.jsonl"})
        self.assertEqual(restored.agent_usage["agent-a.jsonl"].state(), [100, 10, 2, 3, 4])
        self.assertEqual(restored.agent_usage["agent-b.jsonl"].state(), [50, 1, 1, 1, 1])
        # 落盘只含已封口的 tokens：未封口的 a2 不在其中，由扫描从 offset 重读回来
        self.assertEqual(restored.summary(300)["subagent_tokens"],
                         {"input": 11, "output": 3, "cache_read": 4, "cache_creation": 5})
        bare = monitor.Session("sid-1", self.sess.path)
        bare.restore_cache({"user_msgs": 1})
        self.assertEqual((bare.agent_usage, bare.agent_pending, bare.agent_checked_at),
                         ({}, set(), 0.0))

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

    def test_meta_source_tool_is_not_user_input(self):
        self.line("user", [{"type": "text", "text": "skill body"}],
                  isMeta=True, sourceToolUseID="tool-9", timestamp=self.timestamp(self.now))
        self.assertIsNone(self.sess.last_input_ts)
        self.assertEqual(self.sess.user_msgs, 0)

    def test_boilerplate_meta_is_ignored(self):
        self.line("user", [{"type": "text", "text": "system boilerplate"}],
                  isMeta=True, timestamp=self.timestamp(self.now))
        self.assertIsNone(self.sess.last_input_ts)

    def test_interrupt_marker_is_system(self):
        self.line("user", [{"type": "text", "text": "[Request interrupted by user]"}])
        self.assertIsNone(self.sess.last_input_ts)
        self.assertEqual(self.sess.user_msgs, 0)

    def test_api_retry_is_recorded_and_cleared_by_reply(self):
        # 上游 503 时 CLI 只写 system/api_error，不写 assistant，网页需要能看到原因
        self.line("system", [], subtype="api_error",
                  error={"message": "503 model temporarily unavailable"},
                  retryAttempt=3, maxRetries=10, retryInMs=2302)
        self.assertEqual(self.sess.state, "working")
        err = self.sess.summary(self.mon.stale_after)["last_api_error"]
        self.assertEqual(err["text"], "503 model temporarily unavailable")
        self.assertEqual(err["retry_attempt"], 3)
        self.assertEqual(err["max_retries"], 10)
        self.assertEqual(err["retry_in_ms"], 2302)

        self.line("assistant", [{"type": "text", "text": "好了"}])
        self.assertIsNone(self.sess.last_api_error)

    def test_api_retry_cleared_by_new_user_message(self):
        self.line("system", [], subtype="api_error",
                  error={"message": "503 busy"}, retryAttempt=1)
        self.line("user", [{"type": "text", "text": "再试一次"}])
        self.assertIsNone(self.sess.last_api_error)

    def test_api_retry_cleared_by_interrupt_marker(self):
        self.line("system", [], subtype="api_error",
                  error={"message": "503 busy"}, retryAttempt=7)
        self.line("user", [{"type": "text", "text": "[Request interrupted by user]"}])
        self.assertIsNone(self.sess.last_api_error)

    def test_api_error_prefers_formatted_and_sets_retry_activity(self):
        self.line("system", [], subtype="api_error",
                  error={"message": "Connection error.",
                         "formatted": "Can't reach the API server (ENOTFOUND)",
                         "connection": {"code": "ENOTFOUND"},
                         "isNetworkDown": True},
                  retryAttempt=2, maxRetries=10, retryInMs=1000)
        err = self.sess.last_api_error
        self.assertEqual(err["kind"], "network")
        self.assertIn("ENOTFOUND", err["text"])
        self.assertNotEqual(err["text"], "Connection error.")
        self.assertEqual(self.sess.activity["kind"], "retry")
        self.assertEqual(self.sess.activity["attempt"], 2)
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")

    def test_api_error_message_ends_turn_and_keeps_real_model(self):
        self.sess.model = "opus"
        self.sess.state = "working"
        self.mon.first_scan_done = True
        events = []
        self.mon.emit = lambda sess, kind, data, transient=False: events.append((kind, data))
        self.mon.handle_line(self.sess, json.dumps({
            "type": "assistant",
            "timestamp": self.timestamp(self.now),
            "isApiErrorMessage": True,
            "error": "server_error",
            "message": {
                "model": "<synthetic>",
                "role": "assistant",
                "content": [{"type": "text",
                             "text": "API Error: Connection dropped (ECONNRESET)."}],
            },
        }))
        # 合成错误消息不能覆盖真实模型，也不能把会话永久留在 working
        self.assertEqual(self.sess.model, "opus")
        self.assertEqual(self.sess.state, "idle")
        self.assertEqual(self.sess.last_api_error["kind"], "network")
        # 失败回合不算“新回复”：不推进回合结束水位，通知带错误原因
        self.assertIsNone(self.sess.last_turn_end_ts)
        self.assertTrue(any(kind == "api_error" for kind, _ in events))
        finished = [d for kind, d in events if kind == "turn_finished"]
        self.assertEqual(len(finished), 1)
        self.assertTrue(finished[0]["api_error"])
        self.assertIn("ECONNRESET", finished[0]["error"])

    def test_sidechain_error_does_not_affect_main_session(self):
        self.sess.state = "working"
        self.mon.first_scan_done = True
        events = []
        self.mon.emit = lambda sess, kind, data, transient=False: events.append((kind, data))
        self.mon.handle_line(self.sess, json.dumps({
            "type": "assistant",
            "timestamp": self.timestamp(self.now),
            "isSidechain": True,
            "isApiErrorMessage": True,
            "error": "server_error",
            "message": {"model": "<synthetic>", "role": "assistant",
                        "content": [{"type": "text", "text": "API Error: ECONNRESET"}]},
        }))
        # 主转录里夹带的子代理错误不应打断主会话，也不应显示在主会话横幅
        self.assertEqual(self.sess.state, "working")
        self.assertIsNone(self.sess.last_api_error)
        self.assertEqual(events, [])

    def test_activity_tracks_waiting_tool_and_turn_end(self):
        self.line("user", "hello")
        self.assertEqual(self.sess.activity["kind"], "model")
        self.line("assistant", [{"type": "tool_use", "id": "t1",
                                 "name": "Bash", "input": {}}],
                  stop_reason="tool_use")
        self.assertEqual(self.sess.activity["kind"], "tool")
        self.assertEqual(self.sess.activity["tool"], "Bash")
        self.line("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}])
        self.assertEqual(self.sess.activity["kind"], "model")
        self.line("system", [], subtype="turn_duration")
        self.assertIsNone(self.sess.activity)
        self.assertEqual(self.sess.state, "idle")

    def test_busy_remote_job_counts_as_live(self):
        from claude_sessions import liveness
        self.sess.id = "sid-1"
        self.mon.sessions[str(self.sess.path)] = self.sess
        self.mon.busy.add("sid-1")
        with patch.object(liveness, "read_cli_sessions", return_value={}):
            self.mon._refresh_liveness()
        self.assertTrue(self.sess.cli_live)
        self.assertTrue(self.sess.seen_live)

    def test_live_process_prevents_stale_during_long_tool(self):
        stale_ts = self.now - self.mon.stale_after - 1
        self.line("user", "run the long build", timestamp=self.timestamp(stale_ts))
        self.line("assistant", [{"type": "tool_use", "id": "t1",
                                 "name": "Bash", "input": {}}],
                  timestamp=self.timestamp(stale_ts), stop_reason="tool_use")
        self.sess.seen_live = True
        self.sess.cli_live = True
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "working")
        # 进程消失且超过退出宽限，才按异常中断收尾
        self.sess.cli_live = False
        self.assertEqual(self.sess.summary(self.mon.stale_after)["state"], "stale")

    def test_restore_old_subagent_entries_marked_done(self):
        self.sess.restore_cache({
            "subagents": [{"type": "Explore", "description": "d", "ts": 1},
                          {"type": "claude", "description": "e", "ts": 2,
                           "tid": "t2", "state": "running"}],
        })
        self.assertEqual(self.sess.subagents[0]["state"], "done")
        self.assertEqual(self.sess.subagents[0]["tid"], "")
        # 新格式条目原样保留（运行中的子任务在增量读取中会等来 tool_result）
        self.assertEqual(self.sess.subagents[1]["state"], "running")
        self.assertEqual(self.sess.subagents[1]["tid"], "t2")


if __name__ == "__main__":
    unittest.main()
