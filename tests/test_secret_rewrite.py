"""用合成记录验证改写事务，不依赖真实凭据或平台句柄。"""
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from claude_sessions import secret_rewrite as rewrite


class FauxRules:
    def inspect(self, record):
        if record.get('text') == '示例':
            return (SimpleNamespace(field=('text',), start=0, end=2,
                                    rule='test-token', editable=True),)
        return ()

    def redact(self, record, hits):
        return dict(record, text='<redacted-token>')


class MultiRules:
    """同一字段含两种规则，用于验证按行+规则选择。"""

    def inspect(self, record):
        text = record.get('text')
        if not isinstance(text, str):
            return ()
        hits = []
        for rule, needle in (('token-a', 'TOKEN_A'), ('token-b', 'TOKEN_B')):
            pos = text.find(needle)
            while pos >= 0:
                hits.append(SimpleNamespace(field=('text',), start=pos,
                                            end=pos + len(needle), rule=rule,
                                            editable=record.get('editable', True)))
                pos = text.find(needle, pos + len(needle))
        return tuple(hits)

    def redact(self, record, hits):
        text = record.get('text', '')
        for hit in sorted(hits, key=lambda hit: hit.start, reverse=True):
            text = text[:hit.start] + '<redacted-token>' + text[hit.end:]
        return dict(record, text=text)


class FileGuard:
    """用真文件测试事务，代替不可在其他平台移植的共享限制。"""

    def __init__(self, path):
        self.path = path
        self.stage_path = path.with_suffix('.stage')
        self.stage = None
        self.commit_error = None

    @contextmanager
    def open(self, path):
        assert path == self.path
        with path.open('rb') as self.source:
            try:
                yield self
            finally:
                if self.stage is not None and not self.stage.closed:
                    self.stage.close()
                self.stage_path.unlink(missing_ok=True)

    def open_stage(self):
        self.stage = self.stage_path.open('x+b')
        return self.stage

    def commit(self):
        if self.commit_error:
            raise self.commit_error
        # Windows CRT 文件对象不共享删除；仅替身在实测保护区之外执行。
        self.stage.close()
        self.source.close()
        os.replace(self.stage_path, self.path)


class SecretRewriteTests(unittest.TestCase):
    hit = '{ "text" : "示例", "keep": "你好" }\r\n'.encode()
    untouched = b'  {"keep": "\\u4f60"}\n'
    key = b'isolated fixture key'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'sample.jsonl'
        self.guard = FileGuard(self.path)

    def run_rewrite(self, selection=None, allow_write=lambda source: True, rules=None,
                    line_rules=None):
        return rewrite.rewrite_file(self.path, rules or FauxRules(), selection=selection,
                                    mark_key=self.key, allow_write=allow_write,
                                    guard_factory=self.guard.open, line_rules=line_rules)

    def assert_original(self, original):
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_selected_offsets_only_and_preserves_unmodified_bytes(self):
        prefix = self.hit + self.untouched
        self.path.write_bytes(prefix + self.hit + self.untouched)
        mark = rewrite.mark_line(len(prefix), self.hit, self.key)
        result = self.run_rewrite({mark.offset: mark})
        self.assertEqual(result.status, 'changed')
        self.assertEqual(result.counts, {'test-token': 1})
        data = self.path.read_bytes()
        self.assertTrue(data.startswith(prefix))
        self.assertTrue(data.endswith(b'\r\n' + self.untouched))
        self.assertEqual(json.loads(data[len(prefix):-len(self.untouched)]),
                         {'text': '<redacted-token>', 'keep': '你好'})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_empty_selection_does_not_rewrite_old_hits(self):
        self.path.write_bytes(self.hit)
        self.assertEqual(self.run_rewrite({}).status, 'unchanged')
        self.assert_original(self.hit)

    def test_changed_source_never_commits(self):
        original = self.hit + self.untouched
        self.path.write_bytes(original)
        good = rewrite.mark_line(0, self.hit, self.key)
        for wrong in (rewrite.mark_line(len(self.hit), self.hit, self.key),
                      rewrite.mark_line(len(original), self.hit, self.key),
                      rewrite.mark_line(1, self.hit, self.key)):
            with self.subTest(offset=wrong.offset):
                self.assertEqual(self.run_rewrite({0: good, wrong.offset: wrong}).status, 'stale')
                self.assert_original(original)

    def test_source_size_change_after_stage_never_commits(self):
        original = self.hit + self.untouched
        self.path.write_bytes(original)
        calls = 0

        def allow(source):
            nonlocal calls
            calls += 1
            if calls == 2:
                # 仅替身允许外部写入，验证提交前的最终快照比较。
                with self.path.open('ab') as stream:
                    stream.write(self.untouched)
            return True

        self.assertEqual(self.run_rewrite(allow_write=allow).status, 'stale')
        self.assertEqual(calls, 2)
        self.assert_original(original + self.untouched)

    def test_final_allow_write_cannot_commit_after_writer_becomes_busy(self):
        self.path.write_bytes(self.hit)
        calls = []

        def allow(source):
            self.assertIs(source, self.guard.source)
            self.assertEqual(source.tell(), 0)
            source.read(5)
            calls.append(source)
            return len(calls) == 1

        self.assertEqual(self.run_rewrite(allow_write=allow).status, 'busy')
        self.assertEqual(len(calls), 2)
        self.assert_original(self.hit)

    def test_invalid_json_encoding_or_unterminated_tail_aborts_whole_file(self):
        for tail in (b'{bad}\n', b'{"x":"\xff"}\n', b'{"x":NaN}\n', b'{"x":1,"x":2}\n',
                     b'42\n', b'{"x":1}', b'\n'):
            with self.subTest(tail=tail):
                original = self.hit + tail
                self.path.write_bytes(original)
                for selection in (None, {0: rewrite.mark_line(0, self.hit, self.key)}, {}):
                    self.assertEqual(self.run_rewrite(selection).status, 'invalid')
                    self.assert_original(original)

    def test_invalid_staged_json_is_never_committed(self):
        self.path.write_bytes(self.hit)

        class BadRules(FauxRules):
            def redact(self, record, hits):
                return {'text': float('nan')}

        self.assertEqual(self.run_rewrite(rules=BadRules()).status, 'invalid')
        self.assert_original(self.hit)

    def test_commit_failure_removes_stage_and_does_not_return_exception_text(self):
        self.path.write_bytes(self.hit)
        self.guard.commit_error = OSError('fixture detail not for reporting')
        result = self.run_rewrite()
        self.assertEqual(result.status, 'failed')
        self.assertNotIn('fixture detail', repr(result))
        self.assert_original(self.hit)

    def test_default_guard_is_fail_closed_on_unsupported_platform(self):
        self.path.write_bytes(self.hit)
        with patch('claude_sessions.secret_write_guard.sys.platform', 'linux'):
            result = rewrite.rewrite_file(self.path, FauxRules(), selection=None,
                                          mark_key=None, allow_write=lambda _: True)
        self.assertEqual(result.status, 'unsupported')
        self.assert_original(self.hit)

    def test_line_rules_only_redacts_target_line_and_rule_and_preserves_bytes(self):
        first = b'{"text":"TOKEN_A TOKEN_B"}\n'
        second = b'{"text":"TOKEN_A TOKEN_B"}\n'
        third = b'{"text":"TOKEN_A"}\r\n'
        self.path.write_bytes(first + second + third)
        result = self.run_rewrite(rules=MultiRules(), line_rules={2: {'token-a'}})
        self.assertEqual(result.status, 'changed')
        self.assertEqual(result.counts, {'token-a': 1})
        expected_second = b'{"text":"<redacted-token> TOKEN_B"}\n'
        self.assertEqual(self.path.read_bytes(), first + expected_second + third)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_line_rules_requires_every_target_rule_and_never_partially_commits(self):
        original = b'{"text":"TOKEN_A"}\n' + b'{"text":"TOKEN_B"}\n'
        for targets in ({1: {'token-b'}}, {3: {'token-a'}},
                        {1: {'token-a'}, 2: {'token-a'}},
                        {1: {'token-a', 'token-b'}}):
            with self.subTest(targets=targets):
                self.path.write_bytes(original)
                self.assertEqual(self.run_rewrite(rules=MultiRules(), line_rules=targets).status,
                                 'stale')
                self.assert_original(original)
        protected = b'{"text":"TOKEN_A","editable":false}\n'
        self.path.write_bytes(protected)
        self.assertEqual(self.run_rewrite(rules=MultiRules(), line_rules={1: {'token-a'}}).status,
                         'stale')
        self.assert_original(protected)

    def test_line_rules_and_selection_are_mutually_exclusive(self):
        self.path.write_bytes(self.hit)
        mark = rewrite.mark_line(0, self.hit, self.key)
        result = self.run_rewrite(selection={0: mark}, line_rules={1: {'test-token'}})
        self.assertEqual(result.status, 'invalid')
        self.assert_original(self.hit)

    def test_invalid_line_rules_rejected_without_writing(self):
        self.path.write_bytes(self.hit)
        for targets in (
                [1], {0: {'test-token'}}, {-1: {'test-token'}}, {True: {'test-token'}},
                {1.0: {'test-token'}}, {1: 'test-token'}, {1: set()}, {1: {''}},
                {1: {123}}, {1: {'ok', ''}}):
            with self.subTest(targets=targets):
                self.assertEqual(self.run_rewrite(line_rules=targets).status, 'invalid')
                self.assert_original(self.hit)

    def test_empty_line_rules_is_unchanged(self):
        self.path.write_bytes(self.hit)
        self.assertEqual(self.run_rewrite(line_rules={}).status, 'unchanged')
        self.assert_original(self.hit)
