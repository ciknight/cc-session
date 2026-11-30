"""文件在线预览：分类/解码纯函数与 /file、/view 端点测试。"""
import json
import tempfile
import threading
import unittest
import urllib.parse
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


if __name__ == "__main__":
    unittest.main()
