import hashlib
import io
import json
import unittest
from unittest.mock import patch

import monitor
from claude_sessions import config
from claude_sessions.transcript import (_parse_message_chunk, _parse_iso, classify_user_line,
                                        read_tool_result)


def line(obj):
    return json.dumps(obj, ensure_ascii=False)


class UserLineClassifyTests(unittest.TestCase):
    def test_injected_markers_are_system(self):
        markers = ("<session-start-hook>hook</session-start-hook>",
                   "<tick>123</tick>",
                   "<goal>keep going</goal>",
                   "<ide_opened_file>/tmp/a.py</ide_opened_file>",
                   "<ide_selection>selected</ide_selection>")
        for text in markers:
            with self.subTest(text=text):
                blocks = [{"type": "text", "text": text}]
                self.assertEqual(
                    classify_user_line({"type": "user",
                                        "message": {"content": blocks}}, blocks),
                    "system")

    def test_normal_user_text_stays_user(self):
        blocks = [{"type": "text", "text": "普通消息"}]
        self.assertEqual(
            classify_user_line({"type": "user", "message": {"content": blocks}}, blocks),
            "user")


class ParseMessageTests(unittest.TestCase):
    def test_visible_history_masks_before_clip_and_never_exports_signatures(self):
        token = "ghp_" + "T" * 36
        private = "-----BEGIN OPENSSH PRIVATE KEY-----\nSYNTHETICPAYLOAD\n-----END OPENSSH PRIVATE KEY-----"
        fixtures = [
            ("user", {}, token + " 后文", "text", "<redacted-token> 后文"),
            ("assistant", {}, [{"type": "thinking", "thinking": private + "\n正常思考",
                               "signature": token}, {"type": "redacted_thinking", "data": token}],
             "thinking", "<redacted-private-key>\n正常思考"),
            ("user", {"isCompactSummary": True}, "摘要 " + token, "compact_summary", "摘要 <redacted-token>"),
            ("user", {"isMeta": True, "sourceToolUseID": token}, "备注 " + token,
             "tool_note", "备注 <redacted-token>"),
            ("user", {}, "<local-command-stdout>输出 " + token + "</local-command-stdout>",
             "command_output", "输出 <redacted-token>"),
        ]
        for role, flags, content, part_type, expected in fixtures:
            with self.subTest(part_type=part_type):
                parsed = monitor.parse_msg_line(line({"type": role, "message": {"content": content}, **flags}))
                part, = parsed["parts"]
                self.assertEqual((part["type"], part["text"]), (part_type, expected))
                self.assertNotIn("signature", part)
                if part_type == "tool_note":
                    self.assertEqual(part["tool_use_id"], token)  # 对账字段不按正文处理
        result = monitor.parse_msg_line(line({"type": "assistant", "message": {"content": token + " 尾"}}),
                                        clip_len=20)
        self.assertEqual(result["parts"][0]["text"], "<redacted-token> 尾")

    def test_tool_input_masks_complete_values_and_suppresses_unsafe_paths(self):
        token = "ghp_" + "T" * 36
        command = "x" * 475 + " " + token + " 完成"
        # 让候选跨过 input_data、旧 input 以及 summary 的首个裁剪边界。
        rec = {"type": "assistant", "message": {"content": [{"type": "tool_use",
               "id": token, "name": "Bash", "input": {"command": command,
               "file_path": "/tmp/" + token + "/a.txt",
               "plan": "o" * 150 + " " + token}}]}}
        part = monitor.parse_msg_line(line(rec))["parts"][0]
        self.assertEqual(part["tool_use_id"], token)
        self.assertEqual(part["input_data"]["command"], "x" * 475 + " <redacted-token> 完成")
        self.assertNotIn("file_path", part["input_data"])
        self.assertNotIn("ghp_", part["input"])
        self.assertIn("<redacted-token>", part["input"])

    def test_tool_result_preview_and_full_reference_use_same_mask(self):
        token = "ghp_" + "T" * 36
        use = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash"}]}}
        ret = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t",
               "content": "fallback"}]}, "toolUseResult": {"stdout": "x" * 19 + " " + token + " 还有后文",
               "filePath": "/tmp/" + token + "/a.txt"}}
        first, second = line(use).encode(), line(ret).encode()
        raw = first + b"\n" + second + b"\n"
        with patch.object(config, "TOOL_RESULT_PREVIEW_CHARS", 30):
            messages, tail = _parse_message_chunk(raw, {})
            part = messages[0]["parts"][0]["result"]
            self.assertEqual(tail, b"")
            self.assertNotIn("file_path", part)
            self.assertNotIn("ghp_", part["text"])
            self.assertTrue(part["truncated"])
            ref = f"{len(first) + 1}-0-{hashlib.sha256(second).hexdigest()}"
            self.assertEqual(part["full_ref"], ref)
            self.assertEqual(read_tool_result(None, ref, source=io.BytesIO(raw)),
                             "x" * 19 + " <redacted-token> 还有后文")
            self.assertIsNone(read_tool_result(None, ref, source=io.BytesIO(raw.replace(b"fallback", b"changed!"))))

    def test_structured_diff_preserves_prefixes_but_hides_uncertain_pem(self):
        token = "ghp_" + "T" * 36
        def result(lines):
            rec = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]},
                   "toolUseResult": {"structuredPatch": [{"oldStart": 4, "newStart": 4, "lines": lines}]}}
            return monitor.parse_msg_line(line(rec))["parts"][0]
        known = result(["-" + token, "+normal", "+-----BEGIN PRIVATE KEY-----",
                        "+SYNTHETICPEMPAYLOAD", "+-----END PRIVATE KEY-----", " context"])
        self.assertIn("-<redacted-token>\n+normal", known["text"])
        self.assertIn("\n+<redacted-private-key>", known["text"])
        self.assertTrue(known["text"].endswith("\n context"))
        self.assertNotIn("SYNTHETICPEMPAYLOAD", known["text"])
        for lines in (["+-----BEGIN PRIVATE KEY-----", "+SYNTHETICPEMPAYLOAD"],
                      ["+SYNTHETICPEMPAYLOAD", "+-----END PRIVATE KEY-----"]):
            uncertain = result(lines)
            self.assertEqual(uncertain["stats"], {"added": 2, "removed": 0})
            self.assertNotIn("SYNTHETICPEMPAYLOAD", uncertain["text"])
            self.assertNotIn("PRIVATE KEY-----", uncertain["text"])

    def test_long_conversation_parts_keep_full_text(self):
        text = "原文🌟" * 10000 + "最后一行"
        for role, block, extra, expected in [
            ("user", text, {}, "text"),
            ("assistant", [{"type": "text", "text": text}], {}, "text"),
            ("assistant", [{"type": "thinking", "thinking": text}], {}, "thinking"),
            ("user", text, {"isCompactSummary": True}, "compact_summary"),
        ]:
            with self.subTest(role=role, part=expected):
                record = line({"type": role, "message": {"content": block}, **extra})
                self.assertEqual(monitor.parse_msg_line(record)["parts"],
                                 [{"type": expected, "text": text}])
        record = line({"type": "assistant", "message": {"content": text}})
        self.assertEqual(monitor.parse_msg_line(record, clip_len=2)["parts"][0]["text"], "原文…")

    def test_bad_records_do_not_block_later_messages_or_tool_merge(self):
        bad = [
            [{"type": "user"}], {"type": "user", "message": 42},
            {"type": "user", "message": {"content": {"text": "wrong"}}},
            {"type": "user", "message": {"content": [{"type": "text", "text": 1}]}},
            {"type": "user", "isMeta": True, "sourceToolUseID": ["bad"], "message": {"content": "n"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ["bad"]}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": {}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]},
             "toolUseResult": {"structuredPatch": [{"lines": 1}]}},
        ]
        for record in bad:
            with self.subTest(record=record):
                self.assertIsNone(monitor.parse_msg_line(line(record)))
        use = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "id": "t"}]}}
        result = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}
        text = {"type": "user", "message": {"content": "next"}}
        raw = "".join(line(obj) + "\n" for obj in [use, *bad, result, text])
        msgs, tail = _parse_message_chunk(raw.encode() + b"partial", {})
        self.assertEqual(tail, b"partial")
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["parts"][0]["result"]["text"], "ok")
        self.assertEqual(msgs[1]["parts"][0]["text"], "next")

    def test_edit_result_uses_structured_patch(self):
        obj = {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                     "content": "File updated"}]},
            "toolUseResult": {"structuredPatch": [
                {"oldStart": 1, "oldLines": 1, "newStart": 1, "newLines": 1,
                 "lines": ["-old", "+new"]}]},
        }
        msg = monitor.parse_msg_line(line(obj))
        part = msg["parts"][0]
        self.assertEqual(part["type"], "tool_result")
        self.assertEqual(part["kind"], "diff")
        self.assertIn("-old", part["text"])
        self.assertIn("+new", part["text"])

    def test_bash_result_extracts_stdout_and_stderr(self):
        obj = {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]},
            "toolUseResult": {"stdout": "hello", "stderr": "warn"},
        }
        part = monitor.parse_msg_line(line(obj))["parts"][0]
        self.assertIn("hello", part["text"])
        self.assertIn("warn", part["text"])

    def test_multiple_tool_results_in_one_line(self):
        obj = {
            "type": "user",
            "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "a"},
                {"type": "tool_result", "tool_use_id": "t2", "content": "b"}]},
        }
        parts = monitor.parse_msg_line(line(obj))["parts"]
        self.assertEqual([p["tool_use_id"] for p in parts], ["t1", "t2"])

    def test_meta_tool_note_is_marked(self):
        obj = {
            "type": "user",
            "isMeta": True,
            "sourceToolUseID": "t1",
            "message": {"content": [{"type": "text", "text": "skill body"}]},
        }
        msg = monitor.parse_msg_line(line(obj))
        self.assertEqual(msg["parts"][0]["type"], "tool_note")
        self.assertEqual(msg["parts"][0]["tool_use_id"], "t1")

    def test_boilerplate_meta_is_dropped(self):
        obj = {"type": "user", "isMeta": True,
               "message": {"content": [{"type": "text", "text": "boilerplate"}]}}
        self.assertIsNone(monitor.parse_msg_line(line(obj)))

    def test_tool_use_part_records_id(self):
        obj = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "a"}}]}}
        part = monitor.parse_msg_line(line(obj))["parts"][0]
        self.assertEqual(part["tool_use_id"], "t1")

    def test_tool_use_part_carries_structured_input_and_summary(self):
        obj = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Edit",
             "input": {"file_path": "a.py", "old_string": "old", "new_string": "new"}},
            {"type": "tool_use", "id": "t2", "name": "Bash",
             "input": {"command": "pytest -q", "description": "run tests"}}]}}
        edit, bash = monitor.parse_msg_line(line(obj))["parts"]
        self.assertEqual(edit["input_data"]["file_path"], "a.py")
        self.assertEqual(edit["summary"], "a.py")
        # 大字段不进入展示 payload
        self.assertNotIn("old_string", edit["input_data"])
        self.assertEqual(bash["input_data"]["command"], "pytest -q")
        self.assertEqual(bash["summary"], "pytest -q")

    def test_diff_result_reports_stats_and_path(self):
        obj = {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                     "content": "File updated"}]},
            "toolUseResult": {"filePath": "src/a.py", "structuredPatch": [
                {"oldStart": 1, "oldLines": 2, "newStart": 1, "newLines": 3,
                 "lines": ["-old", "+new", "+extra"]}]},
        }
        part = monitor.parse_msg_line(line(obj))["parts"][0]
        self.assertEqual(part["stats"], {"added": 2, "removed": 1})
        self.assertEqual(part["file_path"], "src/a.py")

    def test_async_agent_result_reports_agent_id(self):
        obj = {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                     "content": "Async agent launched successfully.\n"
                                                "agentId: a2109fb7412787143"}]},
            "toolUseResult": {"isAsync": True},
        }
        part = monitor.parse_msg_line(line(obj))["parts"][0]
        self.assertEqual(part["agent_id"], "a2109fb7412787143")

    def test_thinking_block_is_preserved(self):
        obj = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "先确认目录结构"},
            {"type": "text", "text": "开始处理"}]}}
        parts = monitor.parse_msg_line(line(obj))["parts"]
        self.assertEqual(parts[0]["type"], "thinking")
        self.assertEqual(parts[0]["text"], "先确认目录结构")
        self.assertEqual(parts[1]["type"], "text")

    def test_compact_boundary_and_summary_are_parsed(self):
        boundary = {
            "type": "system", "subtype": "compact_boundary",
            "timestamp": "2026-01-01T00:00:00Z",
            "content": "Conversation compacted",
            "compactMetadata": {"trigger": "manual", "preTokens": 511375,
                                "durationMs": 158241},
        }
        msg = monitor.parse_msg_line(line(boundary))
        self.assertEqual(msg["role"], "system")
        part = msg["parts"][0]
        self.assertEqual(part["type"], "compact")
        self.assertEqual(part["trigger"], "manual")
        self.assertEqual(part["pre_tokens"], 511375)
        self.assertEqual(part["duration_ms"], 158241)

        summary = monitor.parse_msg_line(line({
            "type": "user", "isCompactSummary": True,
            "message": {"content": [{"type": "text", "text": "压缩后的摘要"}]},
        }))
        self.assertEqual(summary["parts"][0]["type"], "compact_summary")
        self.assertEqual(summary["parts"][0]["text"], "压缩后的摘要")

    def test_command_line_parses_to_command_part(self):
        obj = {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content":
                        "<command-name>/model</command-name>\n"
                        "            <command-message>model</command-message>\n"
                        "            <command-args>deepseek-v4.1-flash</command-args>"},
        }
        msg = monitor.parse_msg_line(line(obj))
        self.assertEqual(msg["role"], "system")
        self.assertEqual(len(msg["parts"]), 1)
        self.assertEqual(msg["parts"][0]["type"], "command")
        self.assertEqual(msg["parts"][0]["command"], "/model")
        self.assertEqual(msg["parts"][0]["args"], "deepseek-v4.1-flash")

    def test_message_absorbed_mid_turn_is_a_user_message(self):
        # 回合执行中追发的消息：CLI 只记一行 queued_command 附件，不写 user 行
        def attachment(prompt, mode="prompt"):
            return line({"type": "attachment", "timestamp": "2026-12-14T14:52:05.935Z",
                         "attachment": {"type": "queued_command", "commandMode": mode,
                                        "prompt": prompt, "origin": {"kind": "human"}}})
        token = "ghp_" + "T" * 36
        for prompt, expected in (("按照推荐来", "按照推荐来"), ("key " + token, "key <redacted-token>")):
            with self.subTest(prompt=expected):
                msg = monitor.parse_msg_line(attachment(prompt))
                self.assertEqual(msg["role"], "user")
                self.assertEqual(msg["ts"], _parse_iso("2026-12-14T14:52:05.935Z"))
                self.assertEqual(msg["parts"], [{"type": "text", "text": expected}])

        # 其余附件、后台任务通知、代理间消息不是用户消息
        for skipped in (attachment("done", mode="task-notification"),
                        attachment("<agent-message from=\"a\">hi</agent-message>"),
                        attachment("<task-notification>\n<task-id>t</task-id></task-notification>"),
                        attachment("   "),
                        # 新版命令行给每条附件记来源：不是真人发来的即使标签不认识也不算
                        line({"type": "attachment", "timestamp": "2026-12-14T14:52:05.935Z",
                              "attachment": {"type": "queued_command", "commandMode": "prompt",
                                             "prompt": "别的会话发来的", "origin": {"kind": "peer"}}}),
                        line({"type": "attachment", "timestamp": "2026-12-14T14:52:05.935Z",
                              "attachment": {"type": "hook_success", "hookName": "x"}}),
                        line({"type": "attachment", "timestamp": "2026-12-14T14:52:05.935Z"})):
            with self.subTest(skipped=skipped):
                self.assertIsNone(monitor.parse_msg_line(skipped))

    def test_absorbed_message_keeps_its_place_in_the_conversation(self):
        # 附件行写在被吸收的位置：排在工具结果之后、模型回应之前
        def user(content):
            return {"type": "user", "timestamp": "2026-12-14T14:52:08.446Z",
                    "message": {"role": "user", "content": content}}
        absorbed = {"type": "attachment", "timestamp": "2026-12-14T14:52:05.935Z",
                    "attachment": {"type": "queued_command", "commandMode": "prompt",
                                   "prompt": "按照推荐来"}}
        tool = {"type": "assistant", "timestamp": "2026-12-14T14:52:00Z",
                "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}}
        chunk = b"\n".join(line(obj).encode() for obj in (
            tool, user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
            absorbed,
            {"type": "assistant", "timestamp": "2026-12-14T14:52:15Z",
             "message": {"content": [{"type": "text", "text": "好"}]}})) + b"\n"
        msgs, _ = _parse_message_chunk(chunk, {})
        self.assertEqual([(m["role"], m["parts"][-1]["type"], m["parts"][-1].get("text", "ok"))
                          for m in msgs], [("assistant", "tool", "ok"), ("user", "text", "按照推荐来"),
                                           ("assistant", "text", "好")])

    def test_command_line_without_args(self):
        obj = {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content":
                        "<command-name>/compact</command-name>\n"
                        "            <command-message>compact</command-message>"},
        }
        part = monitor.parse_msg_line(line(obj))["parts"][0]
        self.assertEqual(part["command"], "/compact")
        self.assertEqual(part["args"], "")

    def test_local_command_stdout_parses_to_output_part(self):
        obj = {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content":
                        "<local-command-stdout>switched to model x</local-command-stdout>"},
        }
        msg = monitor.parse_msg_line(line(obj))
        self.assertEqual(msg["role"], "system")
        self.assertEqual(msg["parts"][0]["type"], "command_output")
        self.assertEqual(msg["parts"][0]["text"], "switched to model x")

    def test_user_and_tool_images_keep_base64_blocks(self):
        source = {"type": "base64", "media_type": "image/png", "data": "aW1hZ2U="}
        user = monitor.parse_msg_line(line({
            "type": "user", "message": {"content": [
                {"type": "text", "text": "看图"}, {"type": "image", "source": source}]}}))
        image = user["parts"][1]
        self.assertEqual({k: image[k] for k in ("type", "media_type", "data")}, {
            "type": "image", "media_type": "image/png", "data": "aW1hZ2U="})
        self.assertEqual(len(image["image_id"]), 64)
        result = monitor.parse_msg_line(line({
            "type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "read-1",
                "content": [{"type": "image", "source": source}]}]},
            "toolUseResult": {"type": "image", "file": {
                "base64": "aW1hZ2U=", "type": "image/png"}}}))["parts"][0]
        self.assertEqual(result["kind"], "image")
        self.assertEqual(result["text"], "图片")
        self.assertEqual(len(result["images"]), 1)
        self.assertEqual(result["images"][0]["data"], "aW1hZ2U=")
        self.assertEqual(result["images"][0]["image_id"], image["image_id"])

    def test_tool_image_content_ignores_non_dict_blocks(self):
        source = {"type": "base64", "media_type": "image/png", "data": "aW1hZ2U="}
        result = monitor.parse_msg_line(line({
            "type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "read-1",
                "content": [None, "ignored", {"type": "image", "source": source}]}]}}))["parts"][0]
        self.assertEqual(result["kind"], "image")
        self.assertEqual(len(result["images"]), 1)

    def test_line_level_image_without_path_keeps_placeholder(self):
        result = monitor.parse_msg_line(line({
            "type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "read-1", "content": ""}]},
            "toolUseResult": {"type": "image"}}))["parts"][0]
        self.assertEqual(result["kind"], "image")
        self.assertEqual(result["text"], "图片")

    def test_external_or_svg_images_are_not_rendered(self):
        for source in ({"type": "url", "url": "https://invalid/x.svg"},
                       {"type": "base64", "media_type": [], "data": "aW1hZ2U="}):
            with self.subTest(source=source):
                msg = monitor.parse_msg_line(line({
                    "type": "user", "message": {"content": [{
                        "type": "image", "source": source}]}}))
                self.assertIsNone(msg)

    def test_other_system_text_unchanged(self):
        obj = {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "user", "content": "[Request interrupted by user]"},
        }
        msg = monitor.parse_msg_line(line(obj))
        self.assertEqual(msg["parts"][0]["type"], "text")


class SubagentDiscoveryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from claude_sessions import config
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch = patch.object(config, "CLAUDE_DIR", self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        proj = self.root / "projects" / "p1"
        sub = proj / "parent-sid" / "subagents"
        sub.mkdir(parents=True)
        (proj / "parent-sid.jsonl").write_text(
            json.dumps({"type": "user", "cwd": str(self.root),
                        "message": {"content": "hello"}}) + "\n", encoding="utf-8")
        (sub / "agent-abc.jsonl").write_text(
            json.dumps({"type": "user", "cwd": str(self.root),
                        "attributionAgent": "Explore",
                        "message": {"content": "sub task"}}) + "\n", encoding="utf-8")
        self.mon = monitor.Monitor(600)
        # 父会话会把 subagents/ 下的转录当子代理用量来源首读：让它同步执行。
        # 否则后台线程可能正读着 agent-abc.jsonl，清理临时目录时在 Windows 上报文件被占用
        self.mon.usage_recount_inline = True

    def test_subagent_is_lazy_loaded_and_hidden_by_default(self):
        self.mon.scan_once()
        main = self.mon.unique_sessions()
        self.assertEqual([s.id for s in main], ["parent-sid"])
        # 默认扫描不会解析子代理，显式 include_subagents 才会加载
        self.assertNotIn("parent-sid::agent-abc",
                         {s.id for s in self.mon.unique_sessions(include_subagents=True)})
        self.assertIn("parent-sid::agent-abc", self.mon.subagent_ids(self.mon.by_sid("parent-sid")))
        self.mon.scan_subagents_once()
        ids = {s.id for s in self.mon.unique_sessions(include_subagents=True)}
        self.assertIn("parent-sid::agent-abc", ids)
        sub = self.mon.by_sid("parent-sid::agent-abc")
        self.assertTrue(sub.is_subagent)
        self.assertEqual(sub.parent_id, "parent-sid")
        self.assertEqual(sub.agent_name, "Explore")

    def test_ensure_subagent_loads_single_file(self):
        self.mon.scan_once()
        self.assertIsNone(self.mon.by_sid("parent-sid::agent-abc"))
        self.assertTrue(self.mon.ensure_subagent("parent-sid::agent-abc"))
        self.assertEqual(self.mon.by_sid("parent-sid::agent-abc").parent_id, "parent-sid")

    def test_send_to_subagent_is_rejected(self):
        self.mon.scan_once()
        code, _ = self.mon.send_message("parent-sid::agent-abc", "hi")
        self.assertEqual(code, 400)

    def test_host_subagent_is_rejected(self):
        self.mon.scan_once()
        code, resp = self.mon.host_session(str(self.root), "parent-sid::agent-abc", "hi")
        self.assertEqual(code, 400)
        self.assertIn("子代理", resp["error"])


if __name__ == "__main__":
    unittest.main()