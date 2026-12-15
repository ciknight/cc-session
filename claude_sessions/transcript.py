"""转录行解析：把 jsonl 行提取为前端展示用的对话消息。

与 core.handle_line 的累计状态解析不同，这里只负责 /sessions/<id>/messages
的按需提取：不维护会话状态，输出 {role, ts, parts} 结构。
"""
import hashlib
import json
import math
import re
from contextlib import nullcontext

from . import config
from .secret_display import HIDDEN_TEXT, mask_clip, mask_text
from .secret_rules import _DIFF_PREFIXES, _PEM_MARKER, _is_private_label
from .util import clip, _parse_iso, strip_ansi

# 转录里 type=user 的行不一定是真人输入：工具结果回传、isMeta 注入、
# 命令/任务通知等系统文本也以 user 角色写入，展示时需区分开
SYSTEM_MARKERS = ("<task-notification>", "<command-name>", "<command-message>",
                  "<local-command-stdout>", "Caveat:", "[Request interrupted",
                  "<session-start-hook>", "<tick>", "<goal>",
                  "<ide_opened_file>", "<ide_selection>")

# 网页发送的斜杠命令在转录里是 <command-name>/<command-args> 的 user 行，
# 本地命令输出则是 <local-command-stdout> 行，解析成独立 part 供前端渲染命令气泡
COMMAND_NAME_RE = re.compile(r"<command-name>\s*([^<]+?)\s*</command-name>")
# 后台异步 Agent 完成时注入的 task-notification，按 tool-use-id 与发起调用配对
TASK_TOOL_USE_ID_RE = re.compile(r"<tool-use-id>\s*([^<]+?)\s*</tool-use-id>")
COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
# 回合执行中追发的消息、后台任务通知与代理间消息都记成 queued_command 附件，只有前者是用户消息
AGENT_NOTE_MARKERS = ("<agent-message", "<cross-session-message")
LOCAL_STDOUT_RE = re.compile(r"^<local-command-stdout>\s*(.*?)\s*</local-command-stdout>$", re.S)
# 异步 Agent 的启动回执里带 agentId，用于把工具卡片链到子代理转录
AGENT_ID_RE = re.compile(r"\bagentId\s*[:=]\s*([A-Za-z0-9_-]+)")

# 工具输入只挑展示需要的字段，避免把大段 prompt / 文件内容塞进消息 payload
TOOL_INPUT_FIELDS = (
    ("command", 500), ("description", 300), ("file_path", 400), ("path", 400),
    ("pattern", 300), ("glob", 300), ("query", 300), ("url", 500),
    ("prompt", 2000), ("plan", 2000), ("subagent_type", 80), ("model", 120),
    ("skill", 120), ("subject", 200), ("taskId", 80), ("status", 40),
)


_ROUTE_INPUT_FIELDS = frozenset({"file_path", "path", "url"})
_OPAQUE_INPUT_KEYS = frozenset({"signature", "signaturedelta", "redactedthinking"})


def _tool_input_preview(inp, limit):
    """先罩解码后的值再序列化；不能把 JSON 转义或首次裁剪当作文本边界。"""
    if isinstance(inp, str):
        return mask_clip(inp, limit)

    def project(value):
        if isinstance(value, str):
            return mask_text(value)
        if isinstance(value, dict):
            return {mask_text(k): project(v) for k, v in value.items()
                    if k.lower().replace("_", "") not in _OPAQUE_INPUT_KEYS}
        if isinstance(value, list):
            return [project(v) for v in value]
        return value

    try:
        # 打码后再按展示上限裁剪：占位符整个保留，不切成半截
        return mask_clip(json.dumps(project(inp), ensure_ascii=False), limit)
    except (ValueError, TypeError, RecursionError, OverflowError):
        return HIDDEN_TEXT


def _tool_input_data(inp):
    """提取工具输入的结构化展示字段；未知工具也能给出可读摘要。"""
    if not isinstance(inp, dict):
        return {}
    data = {}
    for key, limit in TOOL_INPUT_FIELDS:
        value = inp.get(key)
        if isinstance(value, str):
            if value:
                if key in _ROUTE_INPUT_FIELDS and mask_text(value) != value:
                    continue  # 占位不是文件路径或 URL，不能作为跳转目标。
                data[key] = value if key == "taskId" else mask_clip(value, limit)
        elif isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
            data[key] = value
    return data


def _tool_summary(inp):
    """一行工具摘要：Bash 取命令、Edit/Read 取路径、Grep 取 pattern 等。"""
    if not isinstance(inp, dict):
        return ""
    # Agent 的 prompt 很长，优先用 description；其余工具取最具体的字段
    keys = ("command", "file_path", "path", "pattern", "glob", "query", "url",
            "description", "subject", "skill", "plan", "prompt")
    for key in keys:
        value = inp.get(key)
        if isinstance(value, str) and value.strip():
            return clip(" ".join(mask_text(value).split()), 160)
    return ""


def _diff_stats(patch):
    """统计 structuredPatch 的增删行数，供前端显示 +X -Y。"""
    added = removed = 0
    for hunk in patch or []:
        if not isinstance(hunk, dict):
            continue
        for line in hunk.get("lines") or []:
            text = str(line)
            if text.startswith("+") and not text.startswith("+++"):
                added += 1
            elif text.startswith("-") and not text.startswith("---"):
                removed += 1
    return {"added": added, "removed": removed}


def classify_user_line(o, blocks):
    """把 type=user 的行分类。

    user      真人输入
    tool      工具结果回传
    meta      纯 boilerplate，展示和计数都应丢弃
    meta_tool isMeta + sourceToolUseID，内容属于对应工具卡片
    injected  origin/promptSource 注入的输入，不是真人输入
    system    命令输出、任务通知、中断标记等系统文本
    """
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        return "tool"
    if o.get("isCompactSummary"):
        return "system"
    if o.get("isMeta"):
        return "meta_tool" if o.get("sourceToolUseID") else "meta"
    origin = o.get("origin")
    if isinstance(origin, dict):
        kind = origin.get("kind")
        # human 是真人输入；peer/coordinator/task-notification 等是注入内容
        if kind and kind != "human":
            return "injected"
    # promptSource=typed/sdk/queued 都是真人输入，只有 system 是系统注入
    if o.get("promptSource") == "system":
        return "injected"
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            text = b.get("text")
            if isinstance(text, str) and text.lstrip().startswith(SYSTEM_MARKERS):
                return "system"
    return "user"


def _result_text(b):
    """提取 tool_result 的文本内容；content 可能是字符串或 text block 列表。"""
    c = b.get("content", "")
    if isinstance(c, list):
        c = " ".join(x["text"] for x in c if isinstance(x, dict) and x.get("type") == "text"
                     and isinstance(x.get("text"), str))
    return c if isinstance(c, str) else str(c)


def _patch_text(patch):
    """按旧/新两侧配对同一 hunk 内的 PEM 标记，保留 diff 行前缀与行数。"""
    out = []
    for hunk in patch:
        if not isinstance(hunk, dict):
            continue
        # 非数字 hunk 位置不是可验证的上下文，也不作为原文回传。
        nums = [hunk.get(k, 0) for k in ("oldStart", "oldLines", "newStart", "newLines")]
        if any(type(n) is not int for n in nums):
            return HIDDEN_TEXT
        lines = [(str(x) if not isinstance(x, str) else x).rstrip("\r\n")
                 for x in (hunk.get("lines") or [])]
        if any(not (x[:1] in _DIFF_PREFIXES or x == r"\ No newline at end of file")
               or "\n" in x or "\r" in x for x in lines):
            return HIDDEN_TEXT
        private = {}
        markers = {}
        for i, text in enumerate(lines):
            marks = [m.groups() for m in _PEM_MARKER.finditer(text[1:]) if _is_private_label(m[2])]
            # 行内同时出现 BEGIN/END 的完整块可直接按一般文本打码。
            if len(marks) == 2 and marks[0][0] == "BEGIN" and marks[1] == ("END", marks[0][1]):
                continue
            if len(marks) > 1:
                return HIDDEN_TEXT
            if marks:
                markers[i] = marks[0]
        for side in ("-", "+"):
            label = None
            for i, text in enumerate(lines):
                if text[0] not in (side, " "):
                    continue
                marker = markers.get(i)
                if marker and marker[0] == "BEGIN" and label is None:
                    label = marker[1]
                    private[i] = "<redacted-private-key>"
                elif marker and marker == ("END", label):
                    private.setdefault(i, "")
                    label = None
                elif marker:
                    return HIDDEN_TEXT  # hunk 边界外或不成对的 PEM 不能回显。
                elif label is not None:
                    private.setdefault(i, "")
            if label is not None:
                return HIDDEN_TEXT
        old_start, old_lines, new_start, new_lines = nums
        out.append(f"@@ -{old_start},{old_lines} +{new_start},{new_lines} @@")
        out.extend(x[0] + (private[i] if i in private else mask_text(x[1:]))
                   for i, x in enumerate(lines))
    return "\n".join(out)


def _image_part(block):
    """保留转录里的 base64 图片；不接收 SVG 或外部 URL，前端只生成受控 data URL。"""
    source = block.get("source")
    if not isinstance(source, dict) or source.get("type") != "base64":
        return None
    media_type, data = source.get("media_type"), source.get("data")
    if not isinstance(media_type, str) or media_type not in config.IMAGE_MEDIA_TYPES \
            or not isinstance(data, str) or not data:
        return None
    return {"type": "image", "media_type": media_type, "data": data,
            "image_id": hashlib.sha256(data.encode("utf-8")).hexdigest()}


def parse_tool_result(o, block, *, full=False):
    """把 tool_result 与行级 toolUseResult 合并成可展示结果。"""
    tur = o.get("toolUseResult")
    text = _result_text(block)
    kind = "error" if block.get("is_error") else "text"
    content = block.get("content")
    images = ([p for p in (_image_part(x) for x in content if isinstance(x, dict)) if p]
              if isinstance(content, list) else [])
    if images:
        kind = "image"
        if not text:
            text = "图片"
    stats = None
    file_path = None
    if isinstance(tur, dict):
        f = tur.get("file") if isinstance(tur.get("file"), dict) else {}
        candidate = tur.get("path") or tur.get("filePath") or f.get("filePath")
        if isinstance(candidate, str) and candidate:
            file_path = candidate
        patch = tur.get("structuredPatch")
        if isinstance(patch, list) and patch:
            kind, text = "diff", _patch_text(patch)
            stats = _diff_stats(patch)
        elif "stdout" in tur or "stderr" in tur:
            chunks = []
            if tur.get("stdout"):
                chunks.append(strip_ansi(str(tur["stdout"])))
            if tur.get("stderr"):
                chunks.append("[stderr]\n" + strip_ansi(str(tur["stderr"])))
            if chunks:
                text = "\n".join(chunks)
        elif tur.get("type") == "image":
            kind = "image"
            f = tur.get("file") if isinstance(tur.get("file"), dict) else {}
            path = tur.get("path") or tur.get("filePath") or f.get("filePath")
            if path:
                text = str(path)
                file_path = str(path)
            elif not text:
                text = "图片"
        elif isinstance(tur.get("file"), dict):
            f = tur["file"]
            text = f"{f.get('filePath', '')} ({f.get('numLines', '?')} 行)"
            if isinstance(f.get("filePath"), str) and f["filePath"]:
                file_path = f["filePath"]
    # 在罩后的文本上裁剪；引用仍由调用方按原始字节内容和 part 位置生成。
    agent_match = AGENT_ID_RE.search(_result_text(block))
    shown = mask_text(strip_ansi(text)) if kind != "diff" else text
    result = {"type": "tool_result", "tool_use_id": block.get("tool_use_id"),
              "is_error": bool(block.get("is_error")), "kind": kind,
              "text": shown}
    if not full and len(shown) > config.TOOL_RESULT_PREVIEW_CHARS:
        result["text"] = clip(shown, config.TOOL_RESULT_PREVIEW_CHARS)
        result["truncated"] = True
    if stats is not None:
        result["stats"] = stats
    if isinstance(file_path, str) and file_path and mask_text(file_path) == file_path:
        result["file_path"] = clip(file_path, 400)
    if agent_match:
        result["agent_id"] = agent_match.group(1)
    if images:
        result["images"] = images
    return result


def _align_line_start(f, offset, size):
    """把字节偏移向前对齐到行首，避免从半行开始解析。"""
    if offset <= 0:
        return 0
    pos = min(offset, size)
    while pos > 0:
        start = max(0, pos - 4096)
        f.seek(start)
        data = f.read(pos - start)
        idx = data.rfind(b"\n")
        if idx >= 0:
            return start + idx + 1
        pos = start
    return 0


def _parse_message_chunk(data, tools, include_sidechain=False, *, base=0):
    """解析从文件字节位置 base 开始的数据，返回 (messages, 末尾半行)。"""
    *lines, tail = data.split(b"\n")
    msgs = []
    for ln in lines:
        offset = base
        base += len(ln) + 1
        m = parse_msg_line(ln, include_sidechain=include_sidechain)
        if not m:
            continue
        keep = []
        digest = None
        for index, part in enumerate(m["parts"]):
            if part.get("type") == "tool":
                if part.get("tool_use_id"):
                    tools[part["tool_use_id"]] = part
                keep.append(part)
            elif part.get("type") == "tool_result":
                # 按合并前的行内位置定位，前插旧页、吸收独立结果或缓存淘汰都不影响链接。
                if part.get("truncated"):
                    digest = digest or hashlib.sha256(ln).hexdigest()
                    part["full_ref"] = f"{offset}-{index}-{digest}"
                target = tools.get(part.get("tool_use_id"))
                if target is not None:
                    target["result"] = part
                else:
                    keep.append(part)
            elif part.get("type") == "tool_note":
                target = tools.get(part.get("tool_use_id"))
                if target is not None:
                    target.setdefault("notes", []).append(part["text"])
                else:
                    # 旧块中的 tool_use 还没加载，保留 ID 供向前翻页时吸收。
                    keep.append(part)
            else:
                keep.append(part)
        if keep:
            m["parts"] = keep
            msgs.append(m)
    return msgs, tail


def _absorb_orphan_tool_parts(msgs, tools):
    """把消息里未匹配 tool_use 的独立 tool_result / tool_note 并入工具条目。

    向前分页加载旧块后，原先因 tool_use 落在窗口外而独立展示的结果
    可以归位到对应工具卡片；被吸收后变空的消息整体移除。
    返回 (过滤后的消息列表, 吸收的 part 数)。
    """
    absorbed = 0
    for msg in msgs:
        keep = []
        for part in msg.get("parts", []):
            target = tools.get(part.get("tool_use_id")) if isinstance(part, dict) else None
            if part.get("type") == "tool_result" and target is not None:
                if target.get("result") is None:
                    target["result"] = part
                absorbed += 1
            elif part.get("type") == "tool_note" and target is not None:
                note = part.get("text", "")
                notes = target.setdefault("notes", [])
                if note not in notes:
                    notes.append(note)
                absorbed += 1
            else:
                keep.append(part)
        msg["parts"] = keep
    return [msg for msg in msgs if msg["parts"]], absorbed


def read_tool_result(path, ref, include_sidechain=False, *, source=None):
    """只读引用指向的完整转录行。文件被替换或改写时返回 None，不展示别的结果。"""
    match = re.fullmatch(r"([0-9]{1,19})-([0-9]{1,10})-([0-9a-f]{64})", ref)
    if not match:
        raise ValueError("无效的工具结果引用")
    offset, index = int(match[1]), int(match[2])
    with (open(path, "rb") if source is None else nullcontext(source)) as f:
        f.seek(0)
        if offset:
            if offset >= f.seek(0, 2):
                return None
            f.seek(offset - 1)
            if f.read(1) != b"\n":
                return None
        line = f.readline()
    if not line.endswith(b"\n") or hashlib.sha256(line[:-1]).hexdigest() != match[3]:
        return None
    msg = parse_msg_line(line, include_sidechain=include_sidechain, full_tool_results=True)
    if not msg or index >= len(msg["parts"]):
        return None
    part = msg["parts"][index]
    return part["text"] if part["type"] == "tool_result" else None


def parse_msg_line(ln, clip_len=None, include_sidechain=False, *, full_tool_results=False):
    """把一行转录解析为一条消息；无内容返回 None。

    返回 {role: user/assistant/tool/system, ts, parts: [...]}。
    parts 类型：text / thinking / tool / tool_result / tool_note / command /
    command_output / compact / compact_summary。

    回合执行中追发的消息没有 user 行，只记成 ``queued_command`` 附件；按它被
    模型接收的位置解析成用户消息，对话里才看得到这条消息。

    主转录里 ``isSidechain`` 行属于子代理对话，跳过；但子代理自己的转录
    整份都是 sidechain，查看子代理时分必须传入 ``include_sidechain=True``，
    否则会解析出空对话。
    """
    if isinstance(ln, bytes):
        ln = ln.decode("utf-8", "replace")
    if not isinstance(ln, str) or '"type"' not in ln:
        return None
    try:
        o = json.loads(ln)
        if not isinstance(o, dict):
            return None
        return _message_from_record(o, clip_len, include_sidechain, full_tool_results)
    except (ValueError, TypeError, RecursionError, OverflowError):
        # 非法 JSON、嵌套过深、工具结果的畸形字段等只影响当前行。
        return None


def _absorbed_prompt(o):
    """回合执行中追发的消息：命令行只写一行 queued_command 附件，没有 user 行。"""
    att = o.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command" \
            or att.get("commandMode") != "prompt":
        return None
    prompt = att.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() \
            or prompt.lstrip().startswith(SYSTEM_MARKERS + AGENT_NOTE_MARKERS):
        return None
    # 新版命令行给附件记来源：不是真人发来的，标签再不认识也不算用户消息
    origin = att.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind is not None and kind != "human":
        return None
    return {"role": "user", "ts": _parse_iso(o.get("timestamp")),
            "parts": [{"type": "text", "text": mask_text(prompt)}]}


def _message_from_record(o, clip_len, include_sidechain, full_tool_results):
    if o.get("isSidechain") and not include_sidechain:
        return None
    typ = o.get("type")
    if typ == "attachment":
        return _absorbed_prompt(o)
    if typ == "system":
        # 压缩边界是上下文重置的唯一持久化标记；保留给对话视图，
        # 让长会话在什么时候压缩、压缩前多大一目了然。
        if o.get("subtype") != "compact_boundary":
            return None
        meta = o.get("compactMetadata")
        meta = meta if isinstance(meta, dict) else {}
        ts = _parse_iso(o.get("timestamp"))
        pre_tokens = meta.get("preTokens")
        duration_ms = meta.get("durationMs")
        return {"role": "system", "ts": ts, "parts": [{
            "type": "compact",
            "trigger": mask_text(meta["trigger"]) if isinstance(meta.get("trigger"), str) else "",
            "pre_tokens": pre_tokens if isinstance(pre_tokens, int) and not isinstance(pre_tokens, bool) else 0,
            "duration_ms": duration_ms if isinstance(duration_ms, int) and not isinstance(duration_ms, bool) else 0,
            "text": mask_clip(o["content"] if isinstance(o.get("content"), str) and o["content"]
                              else "Conversation compacted", 200),
            "ts": ts,
        }]}
    if typ not in ("user", "assistant"):
        return None
    message = o.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, (str, list)):
        return None
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    kind = classify_user_line(o, blocks) if typ == "user" else "assistant"
    if kind == "meta" or (kind == "meta_tool" and not isinstance(o["sourceToolUseID"], str)):
        return None
    role = {"user": "user", "injected": "system", "meta_tool": "system",
            "system": "system", "tool": "tool"}.get(kind, "assistant")
    parts = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text" and isinstance(b.get("text"), str) and b["text"].strip():
            text = b["text"]
            stripped = text.lstrip()
            # 压缩摘要单独成卡，前端折叠展示，避免把整段摘要塞进普通系统消息
            if kind == "system" and o.get("isCompactSummary"):
                parts.append({"type": "compact_summary", "text": mask_text(text)})
                continue
            if kind == "system" and stripped.startswith("<command-name>"):
                m = COMMAND_NAME_RE.search(text)
                if m:
                    am = COMMAND_ARGS_RE.search(text)
                    parts.append({"type": "command",
                                  "command": mask_clip(m.group(1), 120),
                                  "args": mask_clip(am.group(1).strip(), 200) if am else ""})
                    continue
            if kind == "system":
                lm = LOCAL_STDOUT_RE.match(stripped)
                if lm:
                    parts.append({"type": "command_output",
                                  "text": mask_clip(strip_ansi(lm.group(1)), 2000)})
                    continue
            if kind == "meta_tool":
                parts.append({"type": "tool_note",
                              "tool_use_id": o.get("sourceToolUseID"),
                              "text": mask_clip(text, 3000)})
            else:
                # 正文默认保留全文；系统注入仍只展示摘要，兼容调用者显式指定的正文上限。
                limit = 500 if role == "system" else clip_len
                parts.append({"type": "text", "text": mask_text(text) if limit is None else mask_clip(text, limit)})
        elif bt == "image":
            image = _image_part(b)
            if image:
                parts.append(image)
        elif bt == "thinking":
            thought = b.get("thinking") or b.get("text") or ""
            if isinstance(thought, str) and thought.strip():
                parts.append({"type": "thinking", "text": mask_text(thought)})
        elif bt == "tool_use":
            if not isinstance(b.get("id", ""), str) or not isinstance(b.get("name", ""), str):
                continue
            inp = b.get("input") or {}
            part = {"type": "tool", "tool_use_id": b.get("id"),
                    "name": mask_text(b["name"]) if "name" in b else None,
                    "input": _tool_input_preview(inp, 500)}
            if isinstance(inp, dict):
                part["input_data"] = _tool_input_data(inp)
                summary = _tool_summary(inp)
                if summary:
                    part["summary"] = summary
            parts.append(part)
        elif bt == "tool_result" and isinstance(b.get("tool_use_id", ""), str):
            parts.append(parse_tool_result(o, b, full=full_tool_results))
    if parts:
        return {"role": role, "ts": _parse_iso(o.get("timestamp")), "parts": parts}
    return None
