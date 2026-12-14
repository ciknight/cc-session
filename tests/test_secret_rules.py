"""只用合成文本及临时配置验证会话脱敏。"""
import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from claude_sessions.secret_rules import SecretHit, SecretRules, load_known_values


TOKEN = "ghp_" + "Synth9" * 6
MASK = "<redacted-token>"


class SecretRulesTests(unittest.TestCase):
    def test_textual_copies_are_redacted_without_editing_signed_or_binary_blocks(self):
        image = {"type": "image", "source": {"type": "base64", "data": TOKEN}}
        opaque = {"type": "redacted_thinking", "data": TOKEN, "text": TOKEN}
        signed = {"type": "thinking", "thinking": TOKEN, "signature": TOKEN}
        input_data = {"command": TOKEN, TOKEN: [TOKEN, 3, None], "signature": TOKEN,
                      "toolUseId": TOKEN, "blob": image}
        record = {
            "type": "assistant", "uuid": TOKEN, "sessionId": TOKEN,
            "message": {"id": TOKEN, "content": [
                {"type": "text", "text": f"甲{TOKEN}，乙{TOKEN}。"},
                {"type": "tool_use", "id": TOKEN, "input": input_data},
                {"type": "tool_result", "tool_use_id": TOKEN, "content": [
                    {"type": "text", "text": TOKEN}, image]},
                {"type": "tool_result", "tool_use_id": TOKEN, "content": TOKEN},
                signed, opaque, image,
            ]},
            "toolUseResult": {"stdout": TOKEN, "stderr": TOKEN,
                              "file": {"content": TOKEN, "base64": TOKEN},
                              "structuredPatch": [{"lines": [f"+{TOKEN}", f"-{TOKEN}", f" {TOKEN}"],
                                                   "oldStart": 1, "header": TOKEN}]},
        }
        original = copy.deepcopy(record)
        rules = SecretRules()
        hits = rules.inspect(record)
        self.assertEqual(len(hits), 13)
        self.assertEqual([hit.field for hit in hits if not hit.editable],
                         [("message", "content", 4, "thinking")])
        self.assertNotIn(TOKEN, repr(hits))

        result = rules.redact(record, hits)
        expected = copy.deepcopy(original)
        blocks = expected["message"]["content"]
        blocks[0]["text"] = f"甲{MASK}，乙{MASK}。"
        blocks[1]["input"]["command"] = MASK
        blocks[1]["input"][TOKEN][0] = MASK
        blocks[2]["content"][0]["text"] = MASK
        blocks[3]["content"] = MASK
        expected["toolUseResult"].update(stdout=MASK, stderr=MASK)
        expected["toolUseResult"]["file"]["content"] = MASK
        expected["toolUseResult"]["structuredPatch"][0]["lines"] = [f"+{MASK}", f"-{MASK}", f" {MASK}"]
        self.assertEqual(result, expected)
        self.assertEqual(record, original)
        self.assertEqual(rules.inspect(result), tuple(hit for hit in hits if not hit.editable))

    def test_decoded_pem_and_placeholders_are_idempotent(self):
        openssh = f"-----BEGIN OPENSSH PRIVATE KEY-----\r\n{TOKEN}\r\n-----END OPENSSH PRIVATE KEY-----"
        # 已有占位符不能阻止完整私钥匹配。
        pkcs8 = f"-----BEGIN ENCRYPTED PRIVATE KEY-----\n{MASK}\n-----END ENCRYPTED PRIVATE KEY-----"
        public = "-----BEGIN PUBLIC KEY-----\nSYNTHETIC\n-----END PUBLIC KEY-----"
        unmatched = "-----BEGIN RSA PRIVATE KEY-----\nSYNTHETIC\n-----END EC PRIVATE KEY-----"
        digest = "0123456789abcdef" * 4
        text = "\n".join((openssh, pkcs8, public, unmatched, digest, MASK))
        record = json.loads(json.dumps({"type": "user", "message": {"content": text}}))
        rules = SecretRules(["redacted"])
        hits = rules.inspect(record)
        self.assertEqual([(h.start, h.end) for h in hits], [
            (0, len(openssh)), (len(openssh) + 1, len(openssh) + 1 + len(pkcs8)),
        ])
        result = rules.redact(record, hits)
        self.assertEqual(result["message"]["content"], "\n".join(
            ("<redacted-private-key>", "<redacted-private-key>", public, unmatched, digest, MASK)))
        self.assertEqual(rules.inspect(result), ())

    def test_known_sources_only_read_explicit_fields_and_never_echo_values(self):
        with patch.object(Path, "read_text", side_effect=AssertionError("不应读取 JSON")), \
             patch.object(sqlite3, "connect", side_effect=AssertionError("不应打开 SQLite")):
            self.assertEqual(load_known_values(None, None), ())

        settings_value = "SYNTHETIC.settings+key[1]"
        db_value = "SYNTHETIC.database+token[2]"
        ignored = "SYNTHETIC.ignored+value[3]"
        with tempfile.TemporaryDirectory() as temp:
            settings = Path(temp) / "settings.json"
            db = Path(temp) / "供应商 #1.sqlite"
            settings.write_text(json.dumps({"ANTHROPIC_AUTH_TOKEN": ignored, "env": {
                "ANTHROPIC_API_KEY": settings_value, "ANTHROPIC_AUTH_TOKEN": "${MY_TOKEN}",
                "OTHER_KEY": ignored}}), encoding="utf-8")
            with closing(sqlite3.connect(str(db))) as conn, conn:
                conn.execute("CREATE TABLE providers (app_type TEXT, settings_config TEXT)")
                conn.executemany("INSERT INTO providers VALUES (?, ?)", [
                    ("claude", json.dumps({"extra": ignored, "env": {
                        "ANTHROPIC_API_KEY": " ", "ANTHROPIC_AUTH_TOKEN": db_value,
                        "OTHER_KEY": ignored}})),
                    ("claude", json.dumps({"env": {"ANTHROPIC_API_KEY": settings_value,
                                                   "ANTHROPIC_AUTH_TOKEN": "your-api-key"}})),
                    ("codex", json.dumps({"env": {"ANTHROPIC_API_KEY": ignored}})),
                    ("gemini", "非 Claude 行即使损坏也不解析"),
                ])
            config_bytes, db_bytes = settings.read_bytes(), db.read_bytes()
            self.assertEqual(load_known_values(settings, None), (settings_value,))
            self.assertCountEqual(load_known_values(settings, db), (settings_value, db_value))
            record = {"type": "user", "message": {"content":
                      f"[{settings_value}][{db_value}] {ignored} {settings_value.lower()}"}}
            rules = SecretRules(load_known_values(settings, db))
            self.assertEqual(rules.redact(record, rules.inspect(record))["message"]["content"],
                             f"[{MASK}][{MASK}] {ignored} {settings_value.lower()}")
            self.assertEqual((settings.read_bytes(), db.read_bytes()), (config_bytes, db_bytes))

            settings.write_text(f'{{"env": {{"ANTHROPIC_API_KEY": "{settings_value}', encoding="utf-8")
            with self.assertRaises(ValueError) as error:
                load_known_values(settings, db)
            self.assertNotIn(settings_value, str(error.exception))
            self.assertIsNone(error.exception.__context__)

            with closing(sqlite3.connect(str(db))) as conn, conn:
                conn.execute("UPDATE providers SET settings_config = ? WHERE app_type = 'claude'",
                             (db_value,))
            with self.assertRaises(ValueError) as error:
                load_known_values(None, db)
            self.assertNotIn(db_value, str(error.exception))
            self.assertIsNone(error.exception.__context__)
            missing = Path(temp) / "missing.sqlite"
            with self.assertRaises(ValueError):
                load_known_values(None, missing)
            self.assertFalse(missing.exists())

    def test_prefixed_tokens_require_boundaries(self):
        tokens = ("sk-ant-api03-" + "Syn_A-9" * 6, TOKEN,
                  "github_pat_" + "Syn_A9" * 9, "glpat-" + "Syn-A_9" * 4)
        for token in tokens:
            with self.subTest(prefix=token.split("_", 1)[0].split("-", 1)[0]):
                record = {"type": "user", "message": {"content":
                          f"[{token}] a{token} _{token} -{token} {token}x {token}-尾"}}
                rules = SecretRules()
                hits = rules.inspect(record)
                # 末尾字母（GitHub 之外也包含连字符）属于同一个候选，而非独立命中。
                suffix = f"{token}-尾" if token.startswith(("ghp_", "github_pat_")) else f"{MASK}尾"
                self.assertEqual(rules.redact(record, hits)["message"]["content"],
                                 f"[{MASK}] a{token} _{token} -{token} {MASK} {suffix}")

    def test_longer_overlapping_hit_wins_even_when_it_starts_later(self):
        record = {"type": "user", "message": {"content": "xxshort-SYNTHETIC-tail"}}
        rules = SecretRules(["xxshort", "short-SYNTHETIC", "SYNTHETIC"])
        hits = rules.inspect(record)
        self.assertEqual(len(hits), 1)
        self.assertEqual(rules.redact(record, hits)["message"]["content"], f"xx{MASK}-tail")

    def test_compact_summary_and_command_output_keep_their_wrappers(self):
        for record, field, expected in (
            ({"type": "user", "isCompactSummary": True, "message": {"content": TOKEN}},
             ("message", "content"), MASK),
            ({"type": "user", "message": {"content": f"<local-command-stdout>{TOKEN}</local-command-stdout>"}},
             ("message", "content"), f"<local-command-stdout>{MASK}</local-command-stdout>"),
            ({"type": "system", "subtype": "compact_boundary", "content": TOKEN},
             ("content",), MASK),
        ):
            with self.subTest(record_type=record["type"], field=field):
                rules = SecretRules()
                hits = rules.inspect(record)
                self.assertEqual([hit.field for hit in hits], [field])
                value = rules.redact(record, hits)
                for part in field:
                    value = value[part]
                self.assertEqual(value, expected)

    def test_known_value_cannot_replace_diff_marker_or_embedded_tool_id(self):
        signed_id = f"<tool-use-id>{TOKEN}</tool-use-id>"
        record = {"type": "user", "message": {"content": signed_id}, "toolUseResult": {
            "structuredPatch": [{"lines": ["+SYNTHETIC.literal", "-SYNTHETIC.literal"]}],
        }}
        rules = SecretRules(["+SYNTHETIC.literal", "SYNTHETIC.literal"])
        hits = rules.inspect(record)
        self.assertEqual([(hit.start, hit.end) for hit in hits], [(1, 18), (1, 18)])
        result = rules.redact(record, hits)
        self.assertEqual(result["message"]["content"], signed_id)
        self.assertEqual(result["toolUseResult"]["structuredPatch"][0]["lines"], [f"+{MASK}", f"-{MASK}"])

    def test_split_pem_redacts_compatible_hunk_lines_without_changing_diff_structure(self):
        mask = "<redacted-private-key>"
        for side in ("+", "-", " "):
            with self.subTest(side=side):
                hunk = {"oldStart": 3, "newStart": 6, "lines": [
                    f"{side}QUJD 前一行", f"{side}-----BEGIN OPENSSH PRIVATE KEY-----",
                    " \tQUJDREVGRw==\r", f"{side}-----END OPENSSH PRIVATE KEY-----",
                    f"{side}下一行 QUJD",
                ]}
                record = {"type": "user", "toolUseResult": {"structuredPatch": [hunk]}}
                rules = SecretRules()
                hits = rules.inspect(record)
                self.assertEqual([(hit.field[-1], hit.rule, hit.editable) for hit in hits],
                                 [(i, "private-key", True) for i in (1, 2, 3)])
                self.assertEqual(rules.redact(record, hits[:-1]), record)
                redacted = rules.redact(record, hits)
                self.assertEqual(redacted["toolUseResult"]["structuredPatch"], [{
                    "oldStart": 3, "newStart": 6, "lines": [
                        f"{side}QUJD 前一行", f"{side}{mask}", f" \t{mask}\r",
                        f"{side}{mask}", f"{side}下一行 QUJD",
                    ],
                }])
                self.assertEqual(rules.inspect(redacted), ())

    def test_split_pem_does_not_cross_hunk_or_ambiguous_lines(self):
        start = "+-----BEGIN PRIVATE KEY-----"
        end = "+-----END PRIVATE KEY-----"
        payload = "+QUJDREVGRw=="
        candidates = [
            {"lines": [start, payload]}, {"lines": [end]},
            {"lines": [start, payload, "-QUJDREVGRw==", end]},
            {"lines": [start, payload, "+不相关的文本", end]},
            {"lines": [start, "+\rQUJDREVGRw==", end]},
            {"lines": [start, payload, {"type": "base64", "data": "QUJDREVGRw=="}, end]},
            {"lines": [start, payload, "+-----BEGIN PUBLIC KEY-----", payload,
                       "+-----END PUBLIC KEY-----", end]},
        ]
        record = {"type": "user", "toolUseResult": {"structuredPatch": candidates}}
        rules = SecretRules()
        self.assertEqual(rules.inspect(record), ())
        # 整个结果标记为不透明时，即使包含完整字符串数组也不进入规则。
        record["toolUseResult"] = {"type": "image", "structuredPatch": [{"lines": [start, payload, end]}]}
        self.assertEqual(rules.inspect(record), ())

    def test_unsigned_thinking_is_editable_but_redact_rechecks_current_fields(self):
        record = {"type": "assistant", "message": {"id": TOKEN, "content": [
            {"type": "thinking", "text": TOKEN}, {"type": "text", "text": TOKEN},
        ]}}
        rules = SecretRules()
        hits = rules.inspect(record)
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(hit.editable for hit in hits))
        result = rules.redact(record, hits[:1])
        self.assertEqual(result["message"]["content"][0]["text"], MASK)
        self.assertEqual(result["message"]["content"][1]["text"], TOKEN)
        record["message"]["content"][0]["signature"] = ""
        record["message"]["content"][1]["text"] = "普通文字" * len(TOKEN)
        forged = SecretHit(("message", "id"), 0, len(TOKEN), hits[0].rule, True)
        self.assertEqual(rules.redact(record, (*hits, forged)), record)

    def test_opaque_tool_input_and_result_fields_are_not_traversed(self):
        record = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "input": {
                "payload": {"type": "base64", "text": TOKEN, "data": TOKEN},
                "data": TOKEN, "binary": [TOKEN], "base64": TOKEN,
                "nested": {"session_id": TOKEN, "name": TOKEN, "signature": [TOKEN]},
                "signed": {"type": "thinking", "thinking": TOKEN, "signature": TOKEN},
                "note": f"data:application/octet-stream;base64,{TOKEN} {TOKEN}",
            }},
        ]}, "toolUseResult": {"file": {"type": "image", "content": TOKEN, "base64": TOKEN}}}
        rules = SecretRules()
        hits = rules.inspect(record)
        self.assertEqual([hit.field for hit in hits], [("message", "content", 0, "input", 6)])
        self.assertEqual(rules.redact(record, hits)["message"]["content"][0]["input"]["note"],
                         f"data:application/octet-stream;base64,{TOKEN} {MASK}")


if __name__ == "__main__":
    unittest.main()
