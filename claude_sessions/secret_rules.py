"""离线检查已解码的转录树；命中只携带位置，不携带凭据。"""
import json
import re
import sqlite3
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class SecretHit:
    # 固定字段用键名；列表及任意工具参数字典用当前记录中的序号，不保存任意键名。
    field: tuple
    start: int
    end: int
    rule: str
    editable: bool


_PRIVATE_KEY = "private-key"
_KEY_MASK = "<redacted-private-key>"
_TOKEN_MASK = "<redacted-token>"
# 展示与离线检查共用格式；展示可以提前隐藏可疑前缀，磁盘改写仍要求完整命中。
_PEM_EDGE = "-----"
_PEM_LABEL = r"[A-Z0-9]+(?: [A-Z0-9]+)*"
_PEM_MARKER = re.compile(rf"{_PEM_EDGE}(BEGIN|END) ({_PEM_LABEL}){_PEM_EDGE}")
_PEM_PAYLOAD = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_PEM_HEADER = re.compile(r"Proc-Type: 4,ENCRYPTED|DEK-Info: [A-Z0-9-]+,[0-9A-Fa-f]+")
_DIFF_PREFIXES = ("+", "-", " ")
_TOKEN_WORD_CHARS = r"A-Za-z0-9_"
_TOKEN_BOUNDARY_CHARS = _TOKEN_WORD_CHARS + "-"
_TOKEN_FORMATS = (
    ("anthropic", ("sk-ant-",), _TOKEN_BOUNDARY_CHARS),
    ("github", (*(f"gh{kind}_" for kind in "pousr"), "github_pat_"), _TOKEN_WORD_CHARS),
    ("gitlab", ("glpat-",), _TOKEN_BOUNDARY_CHARS),
)
_TOKEN_ALTERNATIVES = "|".join(
    rf"(?P<{rule}>(?:{'|'.join(map(re.escape, prefixes))})[{chars}]{{20,}})"
    for rule, prefixes, chars in _TOKEN_FORMATS
)
_TOKEN = re.compile(rf"(?<![{_TOKEN_BOUNDARY_CHARS}])(?:{_TOKEN_ALTERNATIVES})(?![{_TOKEN_BOUNDARY_CHARS}])")
_MASK_TEXT = re.compile(rf"{re.escape(_KEY_MASK)}|{re.escape(_TOKEN_MASK)}")
_OPAQUE_TEXT = re.compile(
    r"data:[^,\s\"'<>]*;base64,[^\s\"'<>`)\]}]+|"
    r"<tool-use-id>[^<]*</tool-use-id>", re.IGNORECASE,
)
_OPAQUE_TYPES = frozenset({
    "audio", "base64", "binary", "blob", "document", "image", "redacted_thinking", "video",
})
# 工具参数可以嵌套任意 JSON；这些键承载协议元数据或不透明数据，不把值当正文。
_NON_TEXT_INPUT_KEYS = frozenset({
    "agentid", "base64", "binary", "bytes", "data", "encoding", "id", "mediatype",
    "messageid", "mimetype", "name", "parentuuid", "sessionid", "signature",
    "signaturedelta", "sourcetooluseid", "taskid", "toolid", "tooluseid", "type", "uuid",
})
_ENV_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_PLACEHOLDER = re.compile(
    r"(?:<[^<>]*>|\$\{[^{}]+\}|\$[A-Za-z_][A-Za-z0-9_]*|%[^%]+%|"
    r"\{\{.*\}\}|\*+|x{3,}|\.\.\.+|none|null|dummy|placeholder|"
    r"change[ _-]?me|replace[ _-]?me|(?:your|example)[ _-].+|anthropic[ _-](?:api[ _-]key|auth[ _-]token))",
    re.IGNORECASE,
)


def _usable_value(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not _PLACEHOLDER.fullmatch(value.strip())


def _opaque(value: dict) -> bool:
    for key in ("type", "encoding", "media_type", "mediaType", "mime_type", "mimeType", "mime"):
        label = value.get(key)
        if isinstance(label, str):
            label = label.lower()
            if label in _OPAQUE_TYPES or label.startswith(("image/", "audio/", "video/")) \
                    or label in ("application/octet-stream", "application/pdf"):
                return True
    return False


def _tool_strings(value, path: tuple) -> Iterator[tuple]:
    if isinstance(value, str):
        yield path, value, True, 0
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _tool_strings(item, (*path, i))
    elif isinstance(value, dict) and not _opaque(value) and value.get("type") != "thinking":
        for i, (key, item) in enumerate(value.items()):
            if key.lower().replace("_", "").replace("-", "") not in _NON_TEXT_INPUT_KEYS:
                yield from _tool_strings(item, (*path, i))


def _replace_text(record: dict, path: tuple, text: str) -> None:
    target = record
    for index, part in enumerate(path):
        if isinstance(target, dict) and isinstance(part, int):
            # 任意工具参数键只在写入副本时解析，绝不进入 SecretHit。
            part = next(key for i, key in enumerate(target) if i == part)
        if index == len(path) - 1:
            target[part] = text
        else:
            target = target[part]


def _message_strings(content, path: tuple, *, tool_result: bool = False) -> Iterator[tuple]:
    if isinstance(content, str):
        yield path, content, True, 0
    elif isinstance(content, list):
        for i, block in enumerate(content):
            if not isinstance(block, dict) or _opaque(block):
                continue
            block_path = (*path, i)
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                yield (*block_path, "text"), block["text"], True, 0
            elif tool_result:
                continue  # 工具结果的列表只允许 text，不继续进入未知块。
            elif kind == "thinking":
                for key in ("thinking", "text"):
                    if isinstance(block.get(key), str):
                        yield (*block_path, key), block[key], "signature" not in block, 0
            elif kind == "tool_use":
                yield from _tool_strings(block.get("input"), (*block_path, "input"))
            elif kind == "tool_result":
                yield from _message_strings(block.get("content"), (*block_path, "content"), tool_result=True)


def _text_fields(record: dict) -> Iterator[tuple]:
    """列出 (路径, 文本, 可改写, 受保护的开头长度)，不遍历任意转录字段。"""
    kind = record.get("type")
    if kind == "system" and record.get("subtype") in ("compact_boundary", "local_command"):
        if isinstance(record.get("content"), str):
            yield ("content",), record["content"], True, 0
    if kind not in ("user", "assistant"):
        return
    message = record.get("message")
    if isinstance(message, dict):
        yield from _message_strings(message.get("content"), ("message", "content"))

    result = record.get("toolUseResult")
    if not isinstance(result, dict) or _opaque(result):
        return
    for key in ("stdout", "stderr"):
        if isinstance(result.get(key), str):
            yield ("toolUseResult", key), result[key], True, 0
    file = result.get("file")
    if isinstance(file, dict) and not _opaque(file) and isinstance(file.get("content"), str):
        yield ("toolUseResult", "file", "content"), file["content"], True, 0


def _patch_hunks(record: dict) -> Iterator[tuple]:
    if record.get("type") not in ("user", "assistant"):
        return
    result = record.get("toolUseResult")
    if not isinstance(result, dict) or _opaque(result):
        return
    patch = result.get("structuredPatch")
    if isinstance(patch, list):
        for i, hunk in enumerate(patch):
            lines = hunk.get("lines") if isinstance(hunk, dict) and not _opaque(hunk) else None
            if isinstance(lines, list):
                yield ("toolUseResult", "structuredPatch", i, "lines"), lines


def _is_private_label(label: str) -> bool:
    return label == "PRIVATE KEY" or label.endswith(" PRIVATE KEY")


def _patch_private_keys(path: tuple, lines: list) -> Iterator[tuple[SecretHit, ...]]:
    """同一个 hunk 内，只配对连续且属于同一侧（可含上下文）的 PEM 行。"""
    label = side = None
    payload = False
    parts = []
    for i, line in enumerate(lines):
        prefix = line[:1] if isinstance(line, str) else ""
        if prefix not in _DIFF_PREFIXES:
            label = None
            continue
        body = line[1:].rstrip("\r\n")
        if "\r" in body or "\n" in body:
            label = None
            continue
        content = body.strip(" \t")
        if label is None and not content.startswith("-----BEGIN "):
            continue
        marker = _PEM_MARKER.fullmatch(content)
        start = 1 + len(body) - len(body.lstrip(" \t"))
        hit = SecretHit((*path, i), start, start + len(content), _PRIVATE_KEY, True)
        if marker and marker[1] == "BEGIN" and _is_private_label(marker[2]):
            label, side, payload, parts = marker[2], prefix, False, [hit]
        elif label is not None:
            if side != " " and prefix != " " and prefix != side:
                label = None
                continue
            if side == " ":
                side = prefix
            if marker:
                if marker[1] == "END" and marker[2] == label and payload:
                    yield (*parts, hit)
                label = None
            elif _PEM_PAYLOAD.fullmatch(content):
                payload = True
                parts.append(hit)
            elif not payload and _PEM_HEADER.fullmatch(content):
                parts.append(hit)
            elif content or payload:
                label = None


def _private_key_spans(text: str) -> Iterator[tuple]:
    # 顺序配对，遇到另一个 PEM 标记就不能跨过去吞掉无关正文或公钥。
    opening = None
    for marker in _PEM_MARKER.finditer(text):
        kind, label = marker.groups()
        if kind == "END" and opening is not None and label == opening[1]:
            yield opening[0], marker.end(), _PRIVATE_KEY
        opening = (marker.start(), label) if kind == "BEGIN" and _is_private_label(label) else None


def _overlaps(spans: list, index: int, start: int, end: int) -> bool:
    return ((index > 0 and spans[index - 1][1] > start) or
            (index < len(spans) and spans[index][0] < end))


class SecretRules:
    def __init__(self, known_values: Iterable[str] = ()):
        self._known_values = tuple(dict.fromkeys(value for value in known_values if _usable_value(value)))

    def _matches(self, text: str, start: int) -> Iterator[tuple]:
        # 正则的后顾也不能看到 diff 列前缀，否则 '-' 会让删除行的行首 token 无法匹配。
        text = text[start:] if start else text
        candidates = list(_private_key_spans(text))
        candidates.extend((m.start(), m.end(), m.lastgroup + "-token") for m in _TOKEN.finditer(text))
        for value in self._known_values:
            pos = text.find(value)
            while pos != -1:
                candidates.append((pos, pos + len(value), "known-value"))
                pos = text.find(value, pos + 1)
        if not candidates:
            return

        opaque = [m.span() for m in _OPAQUE_TEXT.finditer(text)]
        masks = [m.span() for m in _MASK_TEXT.finditer(text)]
        accepted = []
        # 优先完整私钥，再按长度；占位符本身不命中，但不能阻止整块私钥匹配。
        for span in sorted(candidates, key=lambda s: (s[2] != _PRIVATE_KEY, s[0] - s[1], s[0])):
            left, right, rule = span
            if _overlaps(opaque, bisect_left(opaque, (left,)), left, right):
                continue
            if rule != _PRIVATE_KEY and _overlaps(masks, bisect_left(masks, (left,)), left, right):
                continue
            i = bisect_left(accepted, (left,))
            if not _overlaps(accepted, i, left, right):
                accepted.insert(i, span)
        for left, right, rule in accepted:
            yield left + start, right + start, rule

    def _field_hits(self, path: tuple, text: str, editable: bool, prefix: int) -> tuple[SecretHit, ...]:
        return tuple(SecretHit(path, start, end, rule, editable)
                     for start, end, rule in self._matches(text, prefix))

    def _hit_groups(self, record: dict, paths=None) -> Iterator[tuple]:
        selected_hunks = {path[:-1] for path in paths} if paths is not None else None
        for path, text, editable, prefix in _text_fields(record):
            if paths is None or (editable and path in paths):
                hits = self._field_hits(path, text, editable, prefix)
                if hits:
                    yield ((text, hits),)
        for path, lines in _patch_hunks(record):
            if selected_hunks is not None and path not in selected_hunks:
                continue
            blocks = {block[0].field[-1]: block for block in _patch_private_keys(path, lines)}
            i = 0
            while i < len(lines):
                block = blocks.get(i)
                if block:
                    # 跨行私钥优先于各行 token；整块作为一组重新验证、同时替换。
                    yield tuple((lines[hit.field[-1]], (hit,)) for hit in block)
                    i = block[-1].field[-1] + 1
                    continue
                line = lines[i]
                field = (*path, i)
                if isinstance(line, str) and (paths is None or field in paths):
                    hits = self._field_hits(field, line, True, int(line[:1] in _DIFF_PREFIXES))
                    if hits:
                        yield ((line, hits),)
                i += 1

    def inspect(self, record: dict) -> tuple[SecretHit, ...]:
        return tuple(hit for group in self._hit_groups(record) for _, hits in group for hit in hits)

    def redact(self, record: dict, hits: Sequence[SecretHit]) -> dict:
        requested = {hit for hit in hits if hit.editable}
        paths = {hit.field for hit in requested}
        result = deepcopy(record)
        if not paths:
            return result
        # 重新核对当前文本和白名单，旧位置或人为构造的命中不能改写受保护字段。
        for group in self._hit_groups(record, paths):
            if len(group) > 1 and not all(hit in requested for _, hits in group for hit in hits):
                continue  # 只提交部分跨行命中时，不破坏完整 PEM 的可检测性。
            for text, hits in group:
                pieces = []
                cursor = 0
                for hit in hits:
                    if hit in requested:
                        pieces.extend((text[cursor:hit.start], _KEY_MASK if hit.rule == _PRIVATE_KEY else _TOKEN_MASK))
                        cursor = hit.end
                if pieces:
                    pieces.append(text[cursor:])
                    _replace_text(result, hits[0].field, "".join(pieces))
        return result


def _config_values(settings) -> tuple[str, ...]:
    if not isinstance(settings, dict) or not isinstance(settings.get("env", {}), dict):
        raise ValueError("凭据配置结构无效")
    env = settings.get("env", {})
    return tuple(env[key] for key in _ENV_KEYS if _usable_value(env.get(key)))


def _settings_values(path: Path) -> tuple[str, ...]:
    try:
        return _config_values(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, RecursionError):
        pass
    # 在 except 外抛出：异常链也不持有可能含完整凭据的 JSONDecodeError.doc。
    raise ValueError("无法读取指定的 settings.json 凭据源")


def _db_values(path: Path) -> tuple[str, ...]:
    try:
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            return tuple(value for (config,) in conn.execute(
                "SELECT settings_config FROM providers WHERE app_type = 'claude'"
            ) for value in _config_values(json.loads(config)))
    except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error):
        pass
    raise ValueError("无法读取指定的 cc-switch SQLite 凭据源")


def load_known_values(settings_path: Optional[Path], cc_switch_db: Optional[Path]) -> tuple[str, ...]:
    """仅打开显式指定的源；任一源不可读即抛固定 ValueError，不返回部分结果。"""
    values = _settings_values(settings_path) if settings_path is not None else ()
    if cc_switch_db is not None:
        values += _db_values(cc_switch_db)
    return tuple(dict.fromkeys(values))
