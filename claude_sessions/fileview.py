"""文件预览的分类、文本解码与 Range 解析纯函数（不触 HTTP、不做路径安全裁决）。"""
import re
from pathlib import Path

# markdown 单独成类：预览页渲染而非纯文本
MD_EXTS = {".md", ".markdown"}
# 图片直显；svg 不在 image——按文本展示源码，避免同源脚本执行
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif", ".ico"}
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
               ".avif": "image/avif", ".ico": "image/x-icon"}
TEXT_EXTS = {
    ".txt", ".log", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".csv", ".tsv", ".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs",
    ".html", ".htm", ".css", ".scss", ".less", ".xml", ".svg", ".sh", ".bash",
    ".zsh", ".ps1", ".bat", ".cmd", ".sql", ".rs", ".go", ".java", ".kt",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".vue",
    ".svelte", ".diff", ".patch", ".env", ".gitignore", ".dockerignore",
    ".editorconfig", ".lock", ".mod", ".sum",
}
# 常见无扩展名文本文件（小写全名比较）
TEXT_NAMES = {"makefile", "dockerfile", "license", "readme", "notice", "changes"}
# /fs 渲染模式：浏览器直接打开原始文件时按真实类型解析（HTML/CSS/JS/字体等），
# 页面里的相对资源也要能按同目录加载；未知类型返回 None 由调用方回落。
RENDER_TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".cjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".wasm": "application/wasm",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".m4a": "audio/mp4", ".flac": "audio/flac",
    ".txt": "text/plain; charset=utf-8", ".xml": "text/xml; charset=utf-8",
}
# 音视频：预览页用 <video>/<audio> 内联播放。与 RENDER_TYPES 同源——
# /fs 能按真实类型输出的音视频扩展名，预览页都要认得
MEDIA_EXTS = frozenset(e for e, t in RENDER_TYPES.items()
                       if t.startswith(("video/", "audio/")))


def render_content_type(path: Path):
    """渲染模式的 Content-Type：图片沿用 IMAGE_TYPES，其余查 RENDER_TYPES。"""
    suffix = path.suffix.lower()
    return IMAGE_TYPES.get(suffix) or RENDER_TYPES.get(suffix)

# 内容模式下最多读取的字节数：utf-8 最坏 4 字节/字符，200 万字符封顶足够
TEXT_HEAD_BYTES = 8_000_100
# 内容嗅探窗口：判断未知扩展名是否文本
SNIFF_BYTES = 8192


def classify_file(path: Path) -> str:
    """按扩展名/文件名/内容嗅探分类：markdown | text | image | media | binary。"""
    name = path.name.lower()
    suffix = path.suffix.lower()
    if suffix in MD_EXTS:
        return "markdown"
    if suffix in IMAGE_EXTS:
        return "image"
    if suffix in MEDIA_EXTS:
        return "media"
    if suffix in TEXT_EXTS or name in TEXT_NAMES:
        return "text"
    # 未知扩展名或无扩展名：前几 KiB 含 NUL 字节视为二进制
    try:
        with open(path, "rb") as f:
            head = f.read(SNIFF_BYTES)
    except OSError:
        return "binary"
    return "binary" if b"\x00" in head else "text"


def decode_text(data: bytes) -> str:
    """BOM/UTF-16 启发 → utf-8 严格 → gb18030 严格 → utf-8 替换。

    中文 Windows 文本常见 GBK 编码；含 NUL 字节的"文本"几乎必是 UTF-16
    （Windows 记事本带 BOM；无 BOM 时按 NUL 出现在奇/偶偏移猜 LE/BE）。"""
    if data[:2] == b"\xff\xfe":
        return data[2:].decode("utf-16-le", errors="replace")
    if data[:2] == b"\xfe\xff":
        return data[2:].decode("utf-16-be", errors="replace")
    if b"\x00" in data:
        zeros = [i % 2 for i, b in enumerate(data) if b == 0]
        enc = "utf-16-le" if sum(zeros) >= len(zeros) - sum(zeros) else "utf-16-be"
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass   # 猜错或并非 UTF-16，回退常规链
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


class RangeNotSatisfiable(ValueError):
    """Range 起点不小于文件长度（应答 416）。"""


# 单段 bytes 区间。位置只认 ASCII 数字（\d 在 Python 里还匹配 Unicode 十进制数字），
# 限 18 位：超长数字不匹配（按没带 Range 处理），也避免 int() 对上千位的数字串抛 ValueError
_RANGE_RE = re.compile(r"\s*bytes\s*=\s*([0-9]{0,18})\s*-\s*([0-9]{0,18})\s*", re.I)


def parse_range(value, size):
    """解析单段 `bytes=` Range 头，返回 (start, end) 闭区间，end 已夹到 size-1。

    缺省、非 bytes 单位、多段、两头都空或 end < start 返回 None——调用方忽略
    Range 给整文件；起点不小于 size（含空文件）与 bytes=-0 抛 RangeNotSatisfiable。
    """
    m = _RANGE_RE.fullmatch(value or "")
    if not m or not (m[1] or m[2]):
        return None
    if not m[1]:                       # bytes=-n：末 n 字节
        n = int(m[2])
        if n == 0 or size == 0:
            raise RangeNotSatisfiable
        return (max(size - n, 0), size - 1)
    start = int(m[1])
    if start >= size:
        raise RangeNotSatisfiable
    end = min(int(m[2]), size - 1) if m[2] else size - 1
    return (start, end) if end >= start else None
