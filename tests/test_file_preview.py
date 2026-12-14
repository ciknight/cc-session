"""文件在线预览：分类/解码纯函数与 /file、/view 端点测试。"""
import http.client
import json
import tempfile
import threading
import unittest
import urllib.parse
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import monitor
from claude_sessions import config, fileview
from urllib.error import HTTPError


class FileViewPureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_markdown_text_image_binary(self):
        for name in ("a.md", "b.markdown"):
            (self.tmp / name).write_bytes(b"")
            self.assertEqual(fileview.classify_file(self.tmp / name), "markdown")
        for name in ("b.py", "c.json", "c.svg", "notes.txt", "x.log"):
            (self.tmp / name).write_bytes(b"")
            self.assertEqual(fileview.classify_file(self.tmp / name), "text")
        for name in ("d.png", "e.jpg", "f.jpeg", "g.gif", "h.webp", "i.bmp"):
            (self.tmp / name).write_bytes(b"")
            self.assertEqual(fileview.classify_file(self.tmp / name), "image")
        (self.tmp / "z.zip").write_bytes(b"\x00\x01")
        self.assertEqual(fileview.classify_file(self.tmp / "z.zip"), "binary")

    def test_无扩展名按内容嗅探(self):
        (self.tmp / "noext").write_bytes("纯文本内容".encode("utf-8"))
        self.assertEqual(fileview.classify_file(self.tmp / "noext"), "text")
        (self.tmp / "blob").write_bytes(b"\x00\x01\x02")
        self.assertEqual(fileview.classify_file(self.tmp / "blob"), "binary")
        # 常见无扩展名文件名直接按文本处理
        (self.tmp / "Makefile").write_bytes(b"all:\n")
        self.assertEqual(fileview.classify_file(self.tmp / "Makefile"), "text")
        (self.tmp / "LICENSE").write_bytes(b"MIT\n")
        self.assertEqual(fileview.classify_file(self.tmp / "LICENSE"), "text")

    def test_decode_utf8_gbk_replace(self):
        self.assertEqual(fileview.decode_text("中文".encode("utf-8")), "中文")
        self.assertEqual(fileview.decode_text("中文".encode("gb18030")), "中文")
        # 无法识别的字节不抛异常，替换为 U+FFFD
        self.assertIsInstance(fileview.decode_text(b"\xff\xfe\x00abc"), str)

    def test_渲染模式类型(self):
        self.assertEqual(fileview.render_content_type(Path("a.html")), "text/html; charset=utf-8")
        self.assertEqual(fileview.render_content_type(Path("a.HTM")), "text/html; charset=utf-8")
        self.assertEqual(fileview.render_content_type(Path("a.css")), "text/css; charset=utf-8")
        self.assertEqual(fileview.render_content_type(Path("a.mjs")), "text/javascript; charset=utf-8")
        self.assertEqual(fileview.render_content_type(Path("a.svg")), "image/svg+xml")
        self.assertEqual(fileview.render_content_type(Path("a.png")), "image/png")
        self.assertEqual(fileview.render_content_type(Path("a.wasm")), "application/wasm")
        self.assertEqual(fileview.render_content_type(Path("a.avif")), "image/avif")
        self.assertEqual(fileview.render_content_type(Path("a.mp4")), "video/mp4")
        self.assertIsNone(fileview.render_content_type(Path("a.zip")))

    def test_decode_utf16_bom与无bom启发(self):
        # 带 BOM 的 UTF-16（Windows 记事本常见）
        self.assertEqual(fileview.decode_text("中文doc".encode("utf-16")), "中文doc")
        self.assertEqual(fileview.decode_text(b"\xfe\xff" + "中文doc".encode("utf-16-be")), "中文doc")
        # 无 BOM 的 UTF-16：NUL 字节位置启发 LE/BE（ASCII 为主的文件）
        self.assertEqual(fileview.decode_text("plain text".encode("utf-16-le")), "plain text")
        self.assertEqual(fileview.decode_text("plain text".encode("utf-16-be")), "plain text")

    def test_音视频归为media(self):
        for name in ("a.mp4", "b.webm", "c.mov", "d.mp3", "e.wav", "f.ogg",
                     "g.m4a", "h.flac", "I.MP4"):
            (self.tmp / name).write_bytes(b"")
            self.assertEqual(fileview.classify_file(self.tmp / name), "media")
        # /fs 能按真实类型输出的音视频扩展名，预览页都必须能内联播放（两处不能不同步）
        for ext, ctype in fileview.RENDER_TYPES.items():
            if ctype.startswith(("video/", "audio/")):
                (self.tmp / ("x" + ext)).write_bytes(b"")
                self.assertEqual(fileview.classify_file(self.tmp / ("x" + ext)), "media", ext)

    def test_parse_range_单段各种形式(self):
        parse = fileview.parse_range
        for value in (None, "", "bytes=-", "bytes=0-1,5-9", "items=0-1",
                      "bytes=abc-", "bytes=8-2", "bytes=" + "9" * 19 + "-",
                      "bytes=٠-٥"):      # 非 ASCII 数字不是字节位置
            self.assertIsNone(parse(value, 10))
        self.assertEqual(parse("bytes=0-", 10), (0, 9))
        self.assertEqual(parse("BYTES=0-1", 10), (0, 1))
        self.assertEqual(parse("bytes=2-5", 10), (2, 5))
        self.assertEqual(parse("bytes=4-", 10), (4, 9))
        self.assertEqual(parse("bytes=2-99", 10), (2, 9))     # end 夹到末尾
        self.assertEqual(parse("bytes=-3", 10), (7, 9))
        self.assertEqual(parse("bytes=-99", 10), (0, 9))      # 后缀超过文件：整个文件
        self.assertEqual(parse("bytes=0-1", 1), (0, 0))

    def test_parse_range_越界抛异常(self):
        for value, size in (("bytes=10-", 10), ("bytes=10-15", 10),
                            ("bytes=0-", 0), ("bytes=-1", 0), ("bytes=-0", 10)):
            with self.assertRaises(fileview.RangeNotSatisfiable):
                fileview.parse_range(value, size)


class FileEndpointTests(unittest.TestCase):
    """GET /file：meta 与内容两种模式（复用管理 API 测试的服务器搭法）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_patch = patch.object(config, "CLAUDE_DIR", self.root / ".claude")
        self.config_patch.start()
        self.mon = monitor.Monitor(600)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), monitor.make_handler(self.mon, 3))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.config_patch.stop()
        self.temp.cleanup()

    def get(self, path):
        return urlopen(self.base + path)

    def test_internal_transcript_has_no_raw_preview_download_or_render_route(self):
        path = config.CLAUDE_DIR / 'projects' / 'synthetic' / 'session.jsonl'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'{"text":"synthetic"}\n')
        raw = urllib.parse.quote(path.as_posix(), safe='/:')
        for url in ('/view?path=' + raw, '/file?path=' + raw,
                    '/file?path=' + raw + '&meta=1', '/file?path=' + raw + '&download=1',
                    '/fs/' + raw + '?trusted=1'):
            with self.subTest(url=url), self.assertRaises(HTTPError) as raised:
                self.get(url)
            self.assertEqual(raised.exception.code, 403)
        self.assertEqual(path.read_bytes(), b'{"text":"synthetic"}\n')

    def test_meta_与各类型内容(self):
        (self.root / "doc.md").write_bytes("# 标题\n\n正文".encode("utf-8"))
        (self.root / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.root / "run.ps1").write_bytes(b"echo hi")
        meta = json.load(self.get("/file?path=" + urllib.parse.quote(str(self.root / "doc.md"))
                                  + "&meta=1"))
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["kind"], "markdown")
        self.assertEqual(meta["name"], "doc.md")
        self.assertEqual(meta["size"], len("# 标题\n\n正文".encode("utf-8")))
        r = self.get("/file?path=" + urllib.parse.quote(str(self.root / "doc.md")))
        self.assertEqual(r.headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertEqual(r.read().decode("utf-8"), "# 标题\n\n正文")
        r = self.get("/file?path=" + urllib.parse.quote(str(self.root / "pic.png")))
        self.assertEqual(r.headers["Content-Type"], "image/png")
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertEqual(r.read(), b"\x89PNG\r\n\x1a\n")
        r = self.get("/file?path=" + urllib.parse.quote(str(self.root / "run.ps1")))
        self.assertEqual(r.read().decode("utf-8"), "echo hi")

    def test_加号与中文路径(self):
        target = self.root / "a+b 中文.md"
        target.write_bytes("内容".encode("utf-8"))
        # path 中编码后的 + 不能被 parse_qs 当成空格
        q = urllib.parse.quote(str(target))
        r = self.get("/file?path=" + q)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.read().decode("utf-8"), "内容")

    def test_超大文本截断(self):
        (self.root / "big.log").write_bytes(b"x" * 3_000_000)
        r = self.get("/file?path=" + urllib.parse.quote(str(self.root / "big.log")))
        body = r.read().decode("utf-8")
        self.assertLess(len(body), 3_000_000)
        self.assertIn("[已截断", body)

    def test_下载原始字节不转码不截断并支持断点续传(self):
        raw = ("原始字节" * 100).encode("utf-16")
        with patch.object(config, "PREVIEW_TEXT_CHARS", 10), patch.object(config, "PREVIEW_IMAGE_LIMIT", 10):
            for name in ("中文+文件.md", "doc.txt", "pic.png"):
                path = self.root / name
                path.write_bytes(raw)
                url = "/file?path=" + urllib.parse.quote(str(path)) + "&download=1"
                r = self.get(url)
                self.assertEqual(r.headers.get_content_type(), "application/octet-stream")
                self.assertEqual(r.headers["Content-Disposition"],
                                 "attachment; filename*=UTF-8''" + urllib.parse.quote(name))
                self.assertEqual(r.headers["Cache-Control"], "no-store")
                self.assertEqual(r.read(), raw)
                r = urlopen(Request(self.base + url, headers={"Range": "bytes=3-17"}))
                self.assertEqual(r.status, 206)
                self.assertEqual(r.read(), raw[3:18])

    def test_错误路径(self):
        # 相对路径与目录 → 400，不存在 → 404
        for path, code in [("relative/x.md", 400), (str(self.root / "nope.md"), 404),
                           (str(self.root), 400)]:
            with self.assertRaises(HTTPError) as ctx:
                self.get("/file?path=" + urllib.parse.quote(path))
            self.assertEqual(ctx.exception.code, code)
        # meta 模式同样校验
        with self.assertRaises(HTTPError) as ctx:
            self.get("/file?path=" + urllib.parse.quote("relative/x.md") + "&meta=1")
        self.assertEqual(ctx.exception.code, 400)
        self.assertFalse(json.load(ctx.exception)["ok"])

    def fs_url(self, path):
        # 与前端 preview.html 的 fsUrl 一致：保留 / 分隔、逐段百分号编码
        return "/fs/" + urllib.parse.quote(str(path).replace("\\", "/"), safe="/")

    def test_fs_按真实类型渲染且相对资源可解析(self):
        page = self.root / "page.html"
        page.write_bytes('<link rel="stylesheet" href="style.css"><h1>标题</h1>'.encode("utf-8"))
        (self.root / "style.css").write_bytes(b"h1{color:red}")
        (self.root / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        base = self.fs_url(page)
        r = self.get(base)
        self.assertEqual(r.headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("sandbox", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertIn("<h1>标题</h1>", r.read().decode("utf-8"))
        # 浏览器按文档 URL 解析相对资源；服务端从 /fs/ 路径还原同目录文件
        css_url = urllib.parse.urljoin(base, "style.css")
        r = self.get(css_url)
        self.assertEqual(r.headers["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(r.read(), b"h1{color:red}")
        r = self.get(urllib.parse.urljoin(base, "pic.png"))
        self.assertEqual(r.headers["Content-Type"], "image/png")
        self.assertEqual(r.read(), b"\x89PNG\r\n\x1a\n")
        # svg 作为资源给正确类型，但直接打开时不执行脚本
        (self.root / "icon.svg").write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"/>')
        r = self.get(self.fs_url(self.root / "icon.svg"))
        self.assertEqual(r.headers["Content-Type"], "image/svg+xml")
        self.assertEqual(r.headers["Content-Security-Policy"], "sandbox")

    def test_fs_字体与二进制原样下发(self):
        # 字体是二进制资源：不能走 decode_text 转码，否则字节被改写、字体加载失败
        font = self.root / "font.woff2"
        font_bytes = b"\x00\x01\x02\xffwoff2data"
        font.write_bytes(font_bytes)
        r = self.get(self.fs_url(font))
        self.assertEqual(r.headers["Content-Type"], "font/woff2")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r.read(), font_bytes)
        blob = self.root / "blob.bin"
        blob.write_bytes(b"\x00\xff\x00\x01")
        r = self.get(self.fs_url(blob))
        self.assertEqual(r.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(r.read(), b"\x00\xff\x00\x01")

    def test_fs_trusted_去掉沙箱(self):
        page = self.root / "trusted.html"
        page.write_bytes(b"<p>trusted</p>")
        url = self.fs_url(page)
        r = self.get(url)
        self.assertIn("sandbox", r.headers["Content-Security-Policy"])
        r = self.get(url + "?trusted=1")
        self.assertNotIn("Content-Security-Policy", r.headers)
        self.assertEqual(r.read(), b"<p>trusted</p>")
        # 非 HTML 资源不受 trusted 影响
        (self.root / "plain.css").write_bytes(b"a{}")
        r = self.get(self.fs_url(self.root / "plain.css") + "?trusted=1")
        self.assertEqual(r.headers["Content-Type"], "text/css; charset=utf-8")

    def test_fs_超过渲染上限返回413(self):
        css = self.root / "big.css"
        css.write_bytes(b"x" * 20)
        with patch.object(fileview, "TEXT_HEAD_BYTES", 10):
            with self.assertRaises(HTTPError) as ctx:
                self.get(self.fs_url(css))
            self.assertEqual(ctx.exception.code, 413)
        # /file 的源码预览仍是截断而不是报错
        r = self.get("/file?path=" + urllib.parse.quote(str(css)))
        self.assertEqual(r.status, 200)

    def test_fs_转码与错误路径(self):
        gbk = self.root / "gbk page.html"
        gbk.write_bytes('<p>中文页面</p>'.encode("gb18030"))
        r = self.get(self.fs_url(gbk))
        self.assertEqual(r.read().decode("utf-8"), '<p>中文页面</p>')
        for path, code in [("relative/x.html", 400), (str(self.root / "nope.html"), 404),
                           (str(self.root), 400)]:
            with self.assertRaises(HTTPError) as ctx:
                self.get(self.fs_url(path))
            self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(HTTPError) as ctx:
            self.get("/fs/")
        self.assertEqual(ctx.exception.code, 400)

    def test_view_预览壳(self):
        for q in ("", "?path=" + urllib.parse.quote(str(self.root / "doc.md"))):
            r = self.get("/view" + q)
            self.assertEqual(r.status, 200)
            self.assertTrue(r.headers["Content-Type"].startswith("text/html"))
            body = r.read().decode("utf-8")
            self.assertIn("pv-shell", body)
            self.assertIn("marked.min.js", body)
            self.assertIn("purify.min.js", body)

    def ranged(self, path, value):
        return urlopen(Request(self.base + path, headers={"Range": value}))

    def test_meta_音视频带mime(self):
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"\x00" * 1024)
        (self.root / "tone.mp3").write_bytes(b"\xff\xfb\x90\x64")

        def q(p):
            return urllib.parse.quote(str(p))
        meta = json.load(self.get("/file?path=" + q(clip) + "&meta=1"))
        self.assertEqual((meta["kind"], meta["mime"]), ("media", "video/mp4"))
        meta = json.load(self.get("/file?path=" + q(self.root / "tone.mp3") + "&meta=1"))
        self.assertEqual((meta["kind"], meta["mime"]), ("media", "audio/mpeg"))

    def test_fs_流式应答支持Range(self):
        clip = self.root / "clip.mp4"
        data = bytes(range(256)) * 40
        clip.write_bytes(data)
        url, n = self.fs_url(clip), 40 * 256
        r = self.get(url)
        self.assertEqual((r.status, r.headers["Accept-Ranges"], r.read()), (200, "bytes", data))
        self.assertNotIn("Content-Range", r.headers)
        for value, chunk, crange in [
            ("bytes=0-", data, f"bytes 0-{n-1}/{n}"),            # Chrome 起播
            ("bytes=0-1", data[:2], f"bytes 0-1/{n}"),           # Safari 探测
            ("bytes=2-5", data[2:6], f"bytes 2-5/{n}"),
            ("bytes=4096-", data[4096:], f"bytes 4096-{n-1}/{n}"),
            ("bytes=-4", data[-4:], f"bytes {n-4}-{n-1}/{n}"),
            ("bytes=8-999999", data[8:], f"bytes 8-{n-1}/{n}"),
        ]:
            r = self.ranged(url, value)
            self.assertEqual(r.status, 206)
            self.assertEqual((r.headers["Content-Range"], r.headers["Content-Length"],
                              r.headers["Accept-Ranges"], r.headers["Content-Type"]),
                             (crange, str(len(chunk)), "bytes", "video/mp4"))
            self.assertEqual(r.read(), chunk)
        # 多段 / 非法 / 非 bytes 单位：忽略 Range，给整文件
        for value in ("bytes=0-1,5-9", "bytes=8-2", "items=0-1", "bytes=-"):
            r = self.ranged(url, value)
            self.assertEqual((r.status, r.read()), (200, data))
        # 越界：416 + Content-Range: bytes */size
        with self.assertRaises(HTTPError) as ctx:
            self.ranged(url, "bytes=999999-")
        self.assertEqual((ctx.exception.code, ctx.exception.headers["Content-Range"],
                          ctx.exception.headers["Accept-Ranges"]), (416, f"bytes */{n}", "bytes"))

    def test_file_附件下载保留且支持Range(self):
        # 「下载」入口走 /file 内容模式：音视频不因为能内联播放就改成内联应答；
        # 附件的断点续传同样走 Range
        blob = self.root / "blob.bin"
        blob.write_bytes(b"\x00\xff" * 8)
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"\x00" * 1024)

        def q(p):
            return urllib.parse.quote(str(p))
        r = self.get("/file?path=" + q(clip))
        self.assertEqual((r.status, r.headers["Content-Type"], r.read()),
                         (200, "application/octet-stream", b"\x00" * 1024))
        self.assertIn("attachment", r.headers["Content-Disposition"])
        r = self.ranged("/file?path=" + q(blob), "bytes=2-3")
        self.assertEqual(r.status, 206)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertEqual(r.read(), b"\x00\xff")

    def test_流式写入途中客户端断开不抛异常(self):
        # 浏览器 seek 会掐掉旧请求：写入失败必须静默返回，而不是向 stderr 打 traceback
        Handler = monitor.make_handler(self.mon, 3)
        h = Handler.__new__(Handler)
        codes = []
        h.send_response = codes.append
        h.send_header = h.end_headers = lambda *a: None

        class Closed:
            def write(self, chunk):
                raise ConnectionAbortedError(10053, "客户端已断开")
        headers = Message()          # 真实的请求头容器：实现靠 get_all 识别重复的 Range 头行
        headers["Range"] = "bytes=0-"
        h.wfile, h.headers = Closed(), headers
        big = self.root / "big.mp4"
        big.write_bytes(b"\x00" * (3 << 20))
        h._send_stream(big, "video/mp4", big.stat().st_size)      # 不抛异常
        self.assertEqual(codes, [206])

    def test_响应头写入途中客户端断开不抛异常(self):
        # 断开发生在发响应头时（而不只是写正文时）同样必须静默返回
        Handler = monitor.make_handler(self.mon, 3)
        h = Handler.__new__(Handler)
        h.send_response = lambda code: None
        h.send_header = lambda *a: None

        def gone(*a):
            raise ConnectionAbortedError(10053, "客户端已断开")
        h.end_headers = gone
        h.headers = Message()
        h.headers["Range"] = "bytes=0-"
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"\x00" * 16)
        h._send_stream(clip, "video/mp4", clip.stat().st_size)       # 不抛异常

    def test_重复的Range头行按多段忽略给整文件(self):
        # RFC 9110：重复的头行等价于逗号列表，也就是多段
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"\x00\x01\x02\x03\x04")
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        conn.putrequest("GET", self.fs_url(clip))
        conn.putheader("Range", "bytes=0-1")
        conn.putheader("Range", "bytes=3-4")
        conn.endheaders()
        r = conn.getresponse()
        self.assertEqual((r.status, r.read()), (200, b"\x00\x01\x02\x03\x04"))
        conn.close()


if __name__ == "__main__":
    unittest.main()
