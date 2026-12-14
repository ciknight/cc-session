"""新增命中的内存队列；不保留正文，文件换代不沿用旧偏移。"""
import logging
import secrets
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from .secret_rewrite import LineMark, mark_line

_LOG = logging.getLogger(__name__)
_MANUAL = {
    "stale": "转录文件已变化",
    "invalid": "转录内容无法安全验证",
    "unsupported": "没有可用的写入保护",
    "failed": "转录改写未完成",
}


@dataclass(frozen=True, eq=False)
class _Line:
    mark: LineMark
    counts: Mapping[str, int]


@dataclass(frozen=True)
class PendingFile:
    path: Path
    identity: tuple
    writer_sid: str
    marks: Mapping[int, LineMark] = field(repr=False)
    counts: Mapping[str, int]
    _claimed: Mapping[int, _Line] = field(repr=False, compare=False)


class PendingSecrets:
    def __init__(self, limit_files: int = 128, limit_lines: int = 4096):
        self.mark_key = secrets.token_bytes(32)
        self._limit_files = limit_files
        self._limit_lines = limit_lines
        self._lines = 0
        self._overflow_warned = False
        self._files = {}          # path -> (identity, writer_sid, {offset: _Line})
        self._lock = threading.Lock()

    def mark_line(self, offset: int, raw: bytes) -> LineMark:
        return mark_line(offset, raw, self.mark_key)

    def remember(self, path: Path, identity: tuple, writer_sid: str, mark: LineMark,
                 counts: Mapping[str, int]) -> bool:
        """只在新登记时返回 True。新文件的偏移绝不与老文件合并。"""
        path = Path(path)
        warning = None
        added = False
        with self._lock:
            file = self._files.get(path)
            if file is not None and file[:2] != (identity, writer_sid):
                self._lines -= len(file[2])
                del self._files[path]
                file = None
                warning = _MANUAL["stale"]
            if file is not None and mark.offset in file[2]:
                return False
            if (file is None and len(self._files) >= self._limit_files
                    or self._lines >= self._limit_lines):
                if not self._overflow_warned:
                    self._overflow_warned = True
                    warning = "脱敏待处理队列已满，部分命中未登记"
            else:
                if file is None:
                    file = self._files[path] = (identity, writer_sid, {})
                file[2][mark.offset] = _Line(mark, MappingProxyType(dict(counts)))
                self._lines += 1
                added = True
        if warning:
            _LOG.warning("%s；请按项目手动检查。", warning)
        return added

    def snapshot(self) -> tuple[PendingFile, ...]:
        with self._lock:
            snapshot = [(path, identity, sid, lines.copy())
                        for path, (identity, sid, lines) in self._files.items()]
        entries = []
        for path, identity, sid, lines in snapshot:
            counts = Counter()
            for line in lines.values():
                counts.update(line.counts)
            entries.append(PendingFile(path, identity, sid,
                                       MappingProxyType({k: v.mark for k, v in lines.items()}),
                                       MappingProxyType(dict(counts)), MappingProxyType(lines)))
        return tuple(entries)

    def finish(self, entry: PendingFile, status: str) -> None:
        """忙时保留；其余终态只消费这份快照里的行版本。"""
        if status not in ("changed", "unchanged", *_MANUAL):
            return
        removed = 0
        with self._lock:
            file = self._files.get(entry.path)
            if file is None or file[:2] != (entry.identity, entry.writer_sid):
                return
            lines = file[2]
            for offset, claimed in entry._claimed.items():
                if lines.get(offset) is claimed:
                    del lines[offset]
                    removed += 1
            self._lines -= removed
            if not lines:
                del self._files[entry.path]
        if removed and status in _MANUAL:
            _LOG.warning("%s；请按项目手动检查。", _MANUAL[status])
