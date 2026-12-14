"""会话展示打码：完整的按字段扫描 + 流式安全前缀，一旦不确定就隐藏。

与离线检查共用 secret_rules 里的格式常量；这里只产出展示值，不读写转录。
原则：已知前缀一旦出现就宁可多遮（连候选主体一起吞掉），未闭合的私钥一直
遮到结束；扫描失败或超出上限时整个值换成固定提示，绝不退回原文。
"""
import re

from .secret_rules import _KEY_MASK, _TOKEN_MASK, _is_private_label

HIDDEN_TEXT = "预览暂不可安全显示"
TOKEN_MASK = _TOKEN_MASK
KEY_MASK = _KEY_MASK

# 单字段扫描上限：超过就整体隐藏（覆盖流式重扫的最坏情况，避免卡住请求线程）
_MAX_SCAN = 4 * 1024 * 1024
# BEGIN 后的标签长度上限：明显不是 PEM 的畸形标记直接失败关闭
_MAX_LABEL = 256

_BODY = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_LABEL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ")
# 只在调用时访问模块属性：测试用它模拟内部失败（置 None 必须失败关闭）
_PEM_BEGIN = re.compile(r"-----BEGIN ")
_PEM_START = "-----BEGIN "
_TOKEN_PREFIXES = ("sk-ant-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_",
                   "github_pat_", "github_pat", "glpat-")
# 已知前缀（含不带下划线的 github_pat）出现在词首就开始遮；主体随后吞掉。
_TOKEN_START = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk-ant-|gh[pousr]_|github_pat_|github_pat(?![A-Za-z0-9])"
    r"|glpat-)")
_MARKERS = (TOKEN_MASK, KEY_MASK)


def mask_text(text):
    """展示文本打码：完整字段扫描。非字符串原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    if len(text) > _MAX_SCAN:
        return HIDDEN_TEXT
    masker = StreamMask()
    try:
        return masker.feed(text) + masker.finish()
    except Exception:
        return HIDDEN_TEXT


def mask_clip(text, limit):
    """先打码再按展示上限裁剪；裁剪点落在占位符里时把它整个保留。"""
    if not isinstance(text, str):
        return text
    if len(text) > _MAX_SCAN:
        return HIDDEN_TEXT
    masked = mask_text(text)
    if masked == HIDDEN_TEXT:
        return HIDDEN_TEXT
    limit = max(0, int(limit))
    if len(masked) <= limit:
        return masked
    end = limit
    for marker in _MARKERS:
        start = 0
        while True:
            i = masked.find(marker, start)
            if i < 0:
                break
            if i < end < i + len(marker):
                end = i + len(marker)
            start = i + 1
    if end >= len(masked):
        return masked
    return masked[:end] + "…"


def _tail_prefix_len(text, marker):
    """text 末尾最长的、恰好是 marker 前缀的片段长度（不会等于 marker 全长）。"""
    n = min(len(text), len(marker) - 1)
    for k in range(n, 0, -1):
        if text[-k:] == marker[:k]:
            return k
    return 0


def _token_tail_prefix_len(text):
    n = min(len(text), max(len(p) for p in _TOKEN_PREFIXES) - 1)
    for k in range(n, 0, -1):
        suffix = text[-k:]
        if any(p.startswith(suffix) and p != suffix for p in _TOKEN_PREFIXES):
            return k
    return 0


def _token_prefix_mask(text):
    """流结束时尾部候选前缀是否已经足够可疑；None 表示按普通文本放出。"""
    for prefix in _TOKEN_PREFIXES:
        if not prefix.startswith(text):
            continue
        if prefix.startswith("sk-ant-"):
            return TOKEN_MASK if len(text) >= 5 else None
        if prefix == "github_pat":
            return TOKEN_MASK if len(text) >= 10 else None
        if prefix == "glpat-":
            return TOKEN_MASK if len(text) >= 6 else None
        return TOKEN_MASK if len(text) >= 4 else None      # ghp_ / github_pat_
    return None


def _pem_prefix_mask(text):
    if text in ("", "-----"):
        # 单独的横线是常见 Markdown 分隔线，不按私钥处理
        return None
    return KEY_MASK if len(text) >= 6 and _PEM_START.startswith(text) else None


def _probe_begin(buf, pos):
    """检查 buf[pos:] 处的 ``-----BEGIN `` 标记。

    返回 (kind, end, label)：kind 为 private / public / partial / long。
    public 表示标签已经终止但不是私钥标签，只释放到标签末尾（后面的横线
    还要重新扫描，避免吞掉紧邻的真实 BEGIN）；partial 从 pos 起暂不放出。
    """
    m = _PEM_BEGIN.match(buf, pos)      # 被 patch 成 None 时这里失败关闭
    label_start = m.end()
    i = label_start
    n = len(buf)
    while i < n and buf[i] in _LABEL_CHARS:
        i += 1
        if i - label_start > _MAX_LABEL:
            return "long", i, None
    if i == n:
        return "partial", pos, None
    label = buf[label_start:i]
    if buf[i] != "-":
        return "public", i, label
    j = i
    while j < n and buf[j] == "-" and j - i < 5:
        j += 1
    if j - i < 5:
        return ("partial", pos, None) if j == n else ("public", i, label)
    if _is_private_label(label):
        return "private", j, label
    return "public", i, label


class StreamMask:
    """把连续片段变成可安全公开的累计文本。

    feed 只返回新产生的安全文本；finish 不把未判定的尾巴原样放出。
    状态：普通文本 / 候选前缀尾巴 / 已知前缀后的主体吞没（quarantine）/
    私钥内部（pem_label 非空）/ 已失败。
    """

    def __init__(self):
        self.buf = ""
        self.quarantine = False
        self.pem_label = None
        self.failed = False
        self.finished = False

    def feed(self, chunk):
        if self.failed or self.finished or not isinstance(chunk, str) or not chunk:
            return ""
        try:
            self.buf += chunk
            return self._drain(final=False)
        except Exception:
            self.buf = ""
            self.quarantine = False
            self.pem_label = None
            self.failed = True
            return HIDDEN_TEXT

    def finish(self):
        if self.finished:
            return ""
        if self.failed:
            self.finished = True
            return ""
        try:
            out = self._drain(final=True)
        except Exception:
            out = HIDDEN_TEXT
        self.finished = True
        self.buf = ""
        return out

    # ---------- 内部 ----------

    def _drain(self, final):
        out = []
        while True:
            if self.pem_label is not None:
                marker = "-----END " + self.pem_label + "-----"
                idx = self.buf.find(marker)
                if idx >= 0:
                    self.buf = self.buf[idx + len(marker):]
                    self.pem_label = None
                    continue
                keep = min(len(self.buf), len(marker) - 1)
                self.buf = self.buf[len(self.buf) - keep:] if keep else ""
                return "".join(out)
            if self.quarantine:
                b = self.buf
                m = _PEM_BEGIN.search(b)
                marker_at = m.start() if m else len(b)
                first = 0
                while first < marker_at and b[first] in _BODY:
                    first += 1
                if first < marker_at:
                    # 普通分隔符结束已知令牌的主体吞没
                    self.buf = b[first:]
                    self.quarantine = False
                    continue
                if m:
                    # 主体里冒出私钥开头：从标记处按私钥处理
                    self.buf = b[marker_at:]
                    self.quarantine = False
                    continue
                keep = _tail_prefix_len(b, _PEM_START)
                self.buf = b[len(b) - keep:] if keep else ""
                return "".join(out)
            if not self.buf:
                return "".join(out)

            b = self.buf
            begin_at = _PEM_BEGIN.search(b)
            begin_at = begin_at.start() if begin_at else -1
            token = _TOKEN_START.search(b)
            token_at = token.start() if token else -1

            if begin_at >= 0 and (token_at < 0 or begin_at <= token_at):
                kind, end, label = _probe_begin(b, begin_at)
                if kind == "long":
                    self.buf = ""
                    self.quarantine = False
                    self.pem_label = None
                    self.failed = True
                    out.append(HIDDEN_TEXT)
                    return "".join(out)
                if kind == "partial":
                    out.append(b[:begin_at])
                    self.buf = b[begin_at:]
                    break
                if kind == "private":
                    out.append(b[:begin_at])
                    out.append(KEY_MASK)
                    self.buf = b[end:]
                    self.pem_label = label
                    continue
                # public / 非私钥标签：只释放到标签末尾，横线留给下一轮重新识别
                out.append(b[:end])
                self.buf = b[end:]
                continue

            if token_at >= 0:
                out.append(b[:token_at])
                out.append(TOKEN_MASK)
                self.buf = b[token_at + len(token.group(0)):]
                self.quarantine = True
                continue

            keep = max(_tail_prefix_len(b, _PEM_START), _token_tail_prefix_len(b))
            if keep:
                out.append(b[:len(b) - keep])
                self.buf = b[len(b) - keep:]
            else:
                out.append(b)
                self.buf = ""
            break

        if not final:
            return "".join(out)
        # 流结束：未判定的尾巴不能原样放出
        if self.pem_label is not None or self.quarantine:
            self.buf = ""
            return "".join(out)
        b = self.buf
        self.buf = ""
        if not b:
            return "".join(out)
        if _PEM_BEGIN.search(b) is not None:
            out.append(KEY_MASK)
            return "".join(out)
        out.append(_pem_prefix_mask(b) or _token_prefix_mask(b) or b)
        return "".join(out)