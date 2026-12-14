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

    def run_rewrite(self, selection=None, allow_write=lambda source: True, rules=None):
        return rewrite.rewrite_file(self.path, rules or FauxRules(), selection=selection,
                                    mark_key=self.key, allow_write=allow_write,
                                    guard_factory=self.guard.open)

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
