"""在同一写入保护区内校验、流式脱敏并原子换代 JSONL。"""
from __future__ import annotations

import hmac
import json
import os
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Callable, Mapping, Optional

from .secret_write_guard import RewriteGuardError, open_rewrite_guard

if TYPE_CHECKING:
    from .secret_rules import SecretRules


@dataclass(frozen=True)
class LineMark:
    offset: int
    tag: bytes = field(repr=False)


def mark_line(offset: int, raw: bytes, key: bytes) -> LineMark:
    return LineMark(offset, hmac.digest(key, raw, 'sha256'))


@dataclass(frozen=True)
class RewriteResult:
    status: str
    counts: Mapping[str, int] = field(default_factory=dict)


class _InvalidLine(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise _InvalidLine
        result[name] = value
    return result


def _reject_constant(_value):
    raise _InvalidLine


def _record(raw):
    if not raw.endswith(b'\n'):
        raise _InvalidLine
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                           parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise _InvalidLine from None
    if not isinstance(value, dict):
        raise _InvalidLine
    return value


def _snapshot(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_nlink


def _allowed(source, allow_write):
    source.seek(0)
    try:
        return allow_write(source)
    finally:
        source.seek(0)


def _copy_prefix(source, stage, offset, resume_at):
    source.seek(0)
    left = offset
    while left:
        block = source.read(min(left, 1024 * 1024))
        if not block:
            raise RewriteGuardError('stale')
        stage.write(block)
        left -= len(block)
    source.seek(resume_at)


def _normalize_line_rules(line_rules):
    """校验 1 基行号 -> 允许规则集合；非法时返回 None。"""
    try:
        items = line_rules.items()
    except AttributeError:
        return None
    result = {}
    for line_no, allowed in items:
        if type(line_no) is not int or line_no <= 0:
            return None
        if (not isinstance(allowed, Collection) or isinstance(allowed, (str, bytes))
                or not allowed):
            return None
        values = set()
        for rule in allowed:
            if not isinstance(rule, str) or not rule:
                return None
            values.add(rule)
        result[line_no] = values
    return result


def rewrite_file(path: Path, rules: SecretRules, *, selection: Optional[Mapping[int, LineMark]],
                 mark_key: Optional[bytes], allow_write: Callable[[BinaryIO], bool],
                 guard_factory: Callable = open_rewrite_guard,
                 line_rules: Optional[Mapping[int, Collection[str]]] = None) -> RewriteResult:
    """只提交完整且通过两次复核的输出；结果不携带行内容或异常原文。"""
    if selection is not None and line_rules is not None:
        return RewriteResult('invalid')
    marks = None if selection is None else dict(selection)
    if marks and mark_key is None:
        return RewriteResult('invalid')
    remaining = None if line_rules is None else _normalize_line_rules(line_rules)
    if line_rules is not None and remaining is None:
        return RewriteResult('invalid')
    try:
        with guard_factory(path) as guard:
            source = guard.source
            before = _snapshot(os.fstat(source.fileno()))
            if before != _snapshot(os.lstat(path)):
                return RewriteResult('stale')
            if not _allowed(source, allow_write):
                return RewriteResult('busy')
            counts = {}
            stage = None
            offset = 0
            for line_no, raw in enumerate(source, 1):
                end = offset + len(raw)
                record = _record(raw)
                output = raw
                mark = marks.pop(offset, None) if marks is not None else None
                if mark is not None and (mark.offset != offset or not hmac.compare_digest(
                        mark.tag, mark_line(offset, raw, mark_key).tag)):
                    return RewriteResult('stale')
                hits = ()
                if remaining is not None:
                    allowed = remaining.get(line_no)
                    if allowed:
                        hits = tuple(hit for hit in rules.inspect(record)
                                     if hit.editable and hit.rule in allowed)
                        for hit in hits:
                            allowed.discard(hit.rule)
                elif marks is None or mark is not None:
                    hits = tuple(hit for hit in rules.inspect(record) if hit.editable)
                if hits:
                    redacted = rules.redact(record, hits)
                    if redacted != record:
                        try:
                            output = json.dumps(redacted, ensure_ascii=False, allow_nan=False,
                                                separators=(',', ':')).encode('utf-8')
                        except (ValueError, RecursionError, TypeError):
                            raise _InvalidLine from None
                        output += b'\r\n' if raw.endswith(b'\r\n') else b'\n'
                        if stage is None:
                            stage = guard.open_stage()
                            _copy_prefix(source, stage, offset, end)
                        for hit in hits:
                            counts[hit.rule] = counts.get(hit.rule, 0) + 1
                if stage is not None:
                    stage.write(output)
                offset = end
            if marks:
                return RewriteResult('stale')
            if remaining is not None and any(remaining.values()):
                return RewriteResult('stale')
            if stage is None:
                return RewriteResult('unchanged')
            stage.flush()
            os.fsync(stage.fileno())
            stage.seek(0)
            for raw in stage:
                _record(raw)
            if not _allowed(source, allow_write):
                return RewriteResult('busy')
            if before != _snapshot(os.fstat(source.fileno())) or before != _snapshot(os.lstat(path)):
                return RewriteResult('stale')
            guard.commit()
            return RewriteResult('changed', counts)
    except RewriteGuardError as exc:
        return RewriteResult(exc.status)
    except _InvalidLine:
        return RewriteResult('invalid')
    except FileNotFoundError:
        return RewriteResult('stale')
    except Exception:
        # 规则/项目复核回调的异常也可能含原文，不向报告传播。
        return RewriteResult('failed')
