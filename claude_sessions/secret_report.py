"""对看板已选项目的转录做限额只读检查；不读取任何凭据配置。"""
import hashlib
import json
import os
import re
import stat
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath
from typing import Collection, Iterable, Mapping, Optional

from .secret_rules import SecretRules


_SID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_AGENT = re.compile(r'agent-[0-9a-fA-F]{1,64}')
_WIN_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')
_RULE_NAMES = {'anthropic-token', 'github-token', 'gitlab-token', 'private-key'}
_DIGEST_SIZE = hashlib.sha256().digest_size
_READ_CHUNK = 64 * 1024
# 内置规则可能按候选排序并插入列表。按解码后字符串中的候选前缀保守限额，
# 包括用于配对 PEM 或排除不透明内容的标记；不是第二套匹配规则。
_RULE_MARKER = re.compile(r'sk-ant-|gh[pousr]_|github_pat_|glpat-|-----BEGIN |-----END |'
                          r'<redacted-|<tool-use-id>|(?i:data:)')
_MAX_MARKERS = 4096
_MAX_RECORD_NODES = 65_536
_MAX_DATA_SEARCH = 32 * 1024 * 1024
# 独立的网页只读会话入口须先完整核验实际返回的内容，再交给消息解析。
SCOPED_TRANSCRIPT_MAX_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class Finding:
    sid: str
    line: int
    rule: str
    count: int
    linkable: bool


@dataclass(frozen=True)
class ScanBudget:
    seconds: float = 20
    max_bytes: int = 128 * 1024 * 1024
    max_lines: int = 100_000
    max_line_bytes: int = 16 * 1024 * 1024
    max_entries: int = 10_000
    max_findings: int = 200


class _Uncertain(ValueError):
    """归属、转录结构或身份无法复核；不携带输入内容。"""


class _Exhausted(Exception):
    """已达到项目级预算。"""


_READ_ERRORS = (OSError, ValueError, RecursionError)


class _Usage:
    def __init__(self, limits):
        self.limits = limits
        self.deadline = time.monotonic() + limits.seconds
        self.bytes = self.lines = self.entries = 0

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise _Exhausted

    def take_entry(self):
        self.check_time()
        if self.entries >= self.limits.max_entries:
            raise _Exhausted
        self.entries += 1


def valid_sid(sid: str) -> bool:
    """仅允许 UUID 或 UUID::agent-<hex> 出现在报告及其导航中。"""
    if not isinstance(sid, str):
        return False
    parent, separator, agent = sid.partition('::')
    return bool(_SID.fullmatch(parent) and (not separator or _AGENT.fullmatch(agent)))


def _safe_component(part):
    if part in ('.', '..') or '\0' in part:
        return False
    if os.name != 'nt':
        return True
    is_reserved = getattr(os.path, 'isreserved', None)
    return not (_WIN_INVALID.search(part) or part.endswith((' ', '.')) or
                (is_reserved(part) if is_reserved else PureWindowsPath(part).is_reserved()))


def _absolute_parts(path):
    if not path.is_absolute() or not all(map(_safe_component, path.parts[1:])):
        raise _Uncertain
    if os.name == 'nt' and path.drive.startswith('\\\\'):
        # 普通 UNC 可以使用；设备路径、重定向命名空间和非法 UNC 组件不行。
        if not all(map(_safe_component, path.drive[2:].split('\\'))):
            raise _Uncertain
    return path.parts


def _cwd_root(cwd):
    if not isinstance(cwd, str) or '\0' in cwd:
        raise _Uncertain
    parts = _absolute_parts(Path(cwd))
    normalized = tuple(os.path.normcase(part) for part in parts)
    # 在真实平台的组件上剥工作树，以免在 POSIX 把文件名里的反斜杠当成分隔符。
    for marker in (('.claude', 'worktrees'), ('.worktrees',)):
        for start in range(1, len(parts) - len(marker)):
            if normalized[start:start + len(marker)] == marker:
                return normalized[:start]
    return normalized


def _contains(project_parts, cwd):
    return _cwd_root(cwd)[:len(project_parts)] == project_parts


def project_contains(project: str, cwd: str) -> bool:
    """在本平台上核对项目/工作目录的组件归属，不访问磁盘。"""
    try:
        return _contains(_cwd_root(project), cwd)
    except ValueError:
        return False


def _safe_stat(path, *, directory=False):
    """从根逐级拒绝链接/重解析点，文件必须为单链接的普通文件。"""
    parts = _absolute_parts(path)
    current = Path(parts[0])
    for index, part in enumerate(parts):
        if index:
            current /= part
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise _Uncertain
        if directory or index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise _Uncertain
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
            raise _Uncertain
    return info


def _transcript_stat(root, path, *, main_only=False):
    _absolute_parts(path)
    parts = path.relative_to(root).parts
    if path.suffix != '.jsonl':
        raise _Uncertain
    if len(parts) == 2 and _SID.fullmatch(path.stem):
        return _safe_stat(path)
    if (not main_only and len(parts) == 4 and parts[2] == 'subagents'
            and _SID.fullmatch(parts[1]) and _AGENT.fullmatch(path.stem)):
        return _safe_stat(path)
    raise _Uncertain


def checked_transcript_identity(claude_dir: Path, path: Path) -> tuple[int, int]:
    """核验约定位置与实际文件；不打开转录，失败抛 OSError 或 ValueError。"""
    info = _transcript_stat(claude_dir.absolute() / 'projects', path.absolute())
    return info.st_dev, info.st_ino


def _stamp(info):
    # Windows 的 lstat 与 fstat 对 st_ctime 的语义可能不同，不能跨接口比较它。
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class _Transcript:
    path: Path
    sid: str
    stamp: tuple
    parent: '_Transcript' = None

    def check(self, source=None):
        if _stamp(_safe_stat(self.path)) != self.stamp:
            raise _Uncertain
        if source is not None:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _stamp(info) != self.stamp:
                raise _Uncertain
        if self.parent is not None:
            self.parent.check()


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _Uncertain
        result[key] = value
    return result


def _reject_constant(_value):
    raise _Uncertain


def _record(raw):
    record = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys,
                        parse_constant=_reject_constant)
    if not isinstance(record, dict):
        raise _Uncertain
    return record


def _lines(source, size, usage):
    """只读已核验长度，不读半行或超长行；预检与检测逐次计费。"""
    source.seek(0)
    pending = bytearray()
    while size:
        usage.check_time()
        remaining = usage.limits.max_bytes - usage.bytes
        if remaining <= 0:
            raise _Exhausted
        chunk = source.read(min(size, remaining, _READ_CHUNK))
        if not chunk:
            raise _Uncertain
        size -= len(chunk)
        usage.bytes += len(chunk)
        start = 0
        while start < len(chunk):
            usage.check_time()
            if usage.lines >= usage.limits.max_lines:
                raise _Exhausted
            newline = chunk.find(b'\n', start)
            end = len(chunk) if newline < 0 else newline + 1
            if len(pending) + end - start > usage.limits.max_line_bytes:
                raise _Uncertain
            pending.extend(chunk[start:end])
            start = end
            if newline >= 0:
                usage.lines += 1
                yield pending
                pending = bytearray()
    if pending:
        raise _Uncertain


def read_scoped_snapshot(claude_dir, path, project, identity, *, keep_content=True):
    """只交出已逐行确认归属的一份不可变字节快照；不解析或修改会话状态。"""
    root = claude_dir.absolute() / 'projects'
    path = path.absolute()
    sides = len(path.relative_to(root).parts) == 4
    sid = path.stem if not sides else path.parent.parent.name + '::' + path.stem
    info = _transcript_stat(root, path)
    if (info.st_dev, info.st_ino) != identity or info.st_size > SCOPED_TRANSCRIPT_MAX_BYTES:
        raise _Uncertain
    item = _Transcript(path, sid, _stamp(info))
    usage = _Usage(ScanBudget(seconds=5, max_bytes=SCOPED_TRANSCRIPT_MAX_BYTES))
    content = bytearray() if keep_content else None
    digest = hashlib.sha256()
    has_cwd = False
    project_parts = _cwd_root(project)
    try:
        with path.open('rb', buffering=0) as source:
            item.check(source)
            for raw in _lines(source, item.stamp[2], usage):
                record = _record(raw)
                if 'cwd' in record:
                    if not _contains(project_parts, record['cwd']):
                        raise _Uncertain
                    has_cwd = True
                digest.update(raw)
                if content is not None:
                    content.extend(raw)
            item.check(source)
        usage.check_time()
    except _Exhausted:
        raise _Uncertain from None
    if not sides and not has_cwd:
        raise _Uncertain
    return (bytes(content) if content is not None else b''), digest.hexdigest()


def _check_rule_work(record, usage):
    """在调用规则前限制候选、结构与 data: 搜索的最坏工作量。"""
    markers = nodes = data_search = 0
    stack = [iter((record,))]
    while stack:
        try:
            value = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        nodes += 1
        if nodes > _MAX_RECORD_NODES:
            raise _Uncertain
        if nodes % 256 == 0:
            usage.check_time()
        if isinstance(value, str):
            for marker in _RULE_MARKER.finditer(value):
                markers += 1
                if markers > _MAX_MARKERS:
                    raise _Uncertain
                # 无逗号的长头部也会被规则尝试匹配；按剩余长度保守估算。
                if marker[0][-1] == ':':
                    data_search += len(value) - marker.start()
                    if data_search > _MAX_DATA_SEARCH:
                        raise _Uncertain
        elif isinstance(value, list):
            stack.append(iter(value))
        elif isinstance(value, dict):
            stack.append(iter(value.values()))


def _report_file(item, project, rules, usage, slots, linkable):
    item.check()
    if 2 * item.stamp[2] > usage.limits.max_bytes - usage.bytes:
        # 本文件没法完成两遍，不为它消耗预算；较小的文件仍有机会完成。
        raise _Uncertain
    digests = bytearray()
    findings = []
    overflow = has_cwd = False
    with item.path.open('rb', buffering=0) as source:
        item.check(source)
        for raw in _lines(source, item.stamp[2], usage):
            record = _record(raw)
            if 'cwd' in record:
                if not _contains(project, record['cwd']):
                    raise _Uncertain
                has_cwd = True
            digests.extend(hashlib.sha256(raw).digest())
        if not has_cwd and item.parent is None:
            raise _Uncertain
        item.check(source)
        # 同一身份、大小与 mtime 也可能已被就地改写；每一行在交给规则前比摘要。
        offset = 0
        for line, raw in enumerate(_lines(source, item.stamp[2], usage), 1):
            if hashlib.sha256(raw).digest() != digests[offset:offset + _DIGEST_SIZE]:
                raise _Uncertain
            offset += _DIGEST_SIZE
            if overflow:
                continue  # 报告已满，但仍要完成稳定性复核才发布本文件的结果。
            record = _record(raw)
            _check_rule_work(record, usage)
            counts = Counter(hit.rule for hit in rules.inspect(record) if hit.rule in _RULE_NAMES)
            for rule, count in counts.items():
                if len(findings) >= slots:
                    overflow = True
                    break
                findings.append(Finding(item.sid, line, rule, count, linkable))
        if offset != len(digests):
            raise _Uncertain
        item.check(source)
        usage.check_time()
    return findings, overflow


def _agent_paths(parent, usage):
    """只列出已核验的确切父文件旁的子代理；预算包括目录内非转录项。"""
    directory = parent.path.with_suffix('') / 'subagents'
    parent.check()
    paths = []
    aliases = Counter()
    try:
        before = _stamp(_safe_stat(directory, directory=True))
    except FileNotFoundError:
        # 起初就没有子代理目录是正常情况，核验后消失则算不稳定。
        parent.check()
        return []
    with os.scandir(directory) as entries:
        for entry in entries:
            usage.take_entry()
            name = entry.name
            key = os.path.normcase(name)
            if key.startswith('agent-') and key.endswith('.jsonl'):
                aliases[key] += 1
                paths.append(Path(entry.path))
    if _stamp(_safe_stat(directory, directory=True)) != before:
        raise _Uncertain
    parent.check()
    return [(path, aliases[os.path.normcase(path.name)] == 1) for path in sorted(paths, key=lambda p: p.name)]


def scan_project(claude_dir: Path, project: str, main_paths: Iterable[Path],
                 linkable_sids: Collection[str], *, incomplete: bool = False,
                 budget=None, registered_agents: Optional[Mapping[str, Collection[Path]]] = None) -> dict:
    """只查快照指定的主转录与其子代理；全局子代理登记仅用于排除导航歧义。"""
    limits = budget if budget is not None else ScanBudget()
    usage = _Usage(limits)
    findings = []
    scanned = skipped = 0
    root = claude_dir.absolute() / 'projects'
    rules = SecretRules()
    seen = set()

    def scan_file(item, linkable):
        nonlocal scanned
        rows, overflow = _report_file(item, project_parts, rules, usage,
                                      limits.max_findings - len(findings), linkable)
        scanned += 1
        findings.extend(asdict(row) for row in rows)
        return overflow

    try:
        project_parts = _cwd_root(project)
    except ValueError:
        return {'findings': [], 'scanned': 0, 'skipped': 0, 'incomplete': True}
    try:
        for path in main_paths:
            usage.take_entry()
            path = path.absolute()
            if str(path) in seen:
                continue
            seen.add(str(path))
            if len(findings) >= limits.max_findings:
                raise _Exhausted
            try:
                info = _transcript_stat(root, path, main_only=True)
                parent = _Transcript(path, path.stem, _stamp(info))
                linkable = parent.sid in linkable_sids
                overflow = scan_file(parent, linkable)
            except _READ_ERRORS:
                skipped += 1
                continue
            except _Exhausted:
                skipped += 1
                raise
            if overflow:
                raise _Exhausted
            try:
                paths = _agent_paths(parent, usage)
            except _READ_ERRORS:
                skipped += 1
                continue
            for path, unambiguous in paths:
                if len(findings) >= limits.max_findings:
                    raise _Exhausted
                try:
                    info = _transcript_stat(root, path)
                    item = _Transcript(path, f'{parent.sid}::{path.stem}', _stamp(info), parent)
                    registered = registered_agents.get(item.sid, ()) if registered_agents is not None else ()
                    # 不打开登记路径；多条登记或唯一登记指向其它文件，都不提供链接。
                    matches = not registered or (len(registered) == 1 and
                                                  str(next(iter(registered)).absolute()) == str(path))
                    overflow = scan_file(item, linkable and unambiguous and matches)
                except _READ_ERRORS:
                    skipped += 1
                    continue
                except _Exhausted:
                    skipped += 1
                    raise
                if overflow:
                    raise _Exhausted
        usage.check_time()
    except _Exhausted:
        incomplete = True
    return {'findings': findings, 'scanned': scanned, 'skipped': skipped,
            'incomplete': incomplete or bool(skipped)}
