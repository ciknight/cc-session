# 音视频在线预览 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `/view` 打开 mp4 / webm / mov 与 mp3 / wav / m4a / flac / ogg 时在页面内播放（可拖进度条），浏览器解不了码时回退为提示 + 下载。

**Architecture:** `fileview` 新增 `media` 分类与单段 Range 解析纯函数；`/file` 的 meta 对 media 多带 `mime`；`_send_stream`（`/file` 附件与 `/fs` 共用）支持 `Range` 应答 206；预览页对 media 渲染原生 `<video>`/`<audio>`，`src` 指向已有的 `/fs/`。不引入任何依赖。

**Tech Stack:** Python stdlib（http.server）、原生 HTML 媒体元素、已有 unittest / node --test。

**Spec:** `docs/superpowers/specs/2026-12-05-media-preview-design.md`

## Global Constraints

- 代码与注释全部中文；不新增第三方依赖。
- 可调常量放 `config.py` 并以 `config.X` 访问（本计划不新增常量）。
- 测试命令：`PYTHONPATH=. uv run python -m unittest tests.test_file_preview -v`；
  前端 `node --test tests/test_frontend_controls.js`。
- 文件测试一律用 tempfile 临时目录，不碰真实 `~/.claude`。
- **本次不提交**：改动留在工作区，由用户决定何时提交（设计文档同样未提交）。

## Review Focus

1. **moov 在文件尾的 mp4**（ffmpeg 默认输出）→ 打开即出时长、拖动即到位，
   不能等整片下完。测试：Task 3 Step 5（生成时不加 faststart）。
2. **浏览器解不了码**（Safari 开 `.ogg`、Firefox 开 `.mov`）→ 回退成提示 + 下载，
   不能只留黑框。测试：Task 3 Step 1（`error.code` 3/4）。
3. **文件名含空格 / `+` / 中文** → 播放器 `src` 逐段百分号编码，`+` 不被当成空格。
   测试：Task 3 Step 1（`a b+1.mp4`）。
4. **iPhone Safari 的 `Range: bytes=0-1` 探测** → 必须回 206 且 `Content-Range`
   带 `/总长`。测试：Task 2 Step 3（`bytes=0-1`）。
5. **浏览器 seek 时掐掉旧请求** → 服务端静默返回，不向 stderr 打 traceback。
   测试：Task 2 Step 5。
6. **大写扩展名**（`X.MP4`）→ 按小写比较归入 media。测试：Task 1 Step 1。

---

### Task 1: `fileview` 纯函数——media 分类与 Range 解析

**Files:**
- Modify: `claude_sessions/fileview.py:1-67`（模块 docstring、`classify_file`，新增 `MEDIA_EXTS`、`parse_range`、`RangeNotSatisfiable`）
- Test: `tests/test_file_preview.py`（`FileViewPureTests` 追加三个测试）

**Interfaces:**
- Produces:
  - `MEDIA_EXTS: frozenset[str]` — 由 `RENDER_TYPES` 中类型以 `video/`/`audio/` 开头的扩展名派生。
  - `classify_file(path: Path) -> str` — 返回值新增 `"media"`，判定顺序 markdown → image → media → text → 嗅探。
  - `class RangeNotSatisfiable(ValueError)`。
  - `parse_range(value: str | None, size: int) -> tuple[int, int] | None` — 单段 `bytes=` Range 头的闭区间（end 已夹到 `size-1`）；缺省 / 非 bytes 单位 / 多段 / 两头都空 / `end < start` / 数字超过 18 位返回 `None`；起点 `>= size`、空文件、`bytes=-0` 抛 `RangeNotSatisfiable`。

- [x] **Step 1: 写失败测试**（`FileViewPureTests` 追加）

```python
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
                  "bytes=abc-", "bytes=8-2", "bytes=" + "9" * 19 + "-"):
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
```

- [x] **Step 2: 跑测试确认失败** — `PYTHONPATH=. uv run python -m unittest tests.test_file_preview.FileViewPureTests -v`，期望 3 个新测试失败（`AssertionError: 'media' != 'binary'` / `AttributeError: module 'claude_sessions.fileview' has no attribute 'parse_range'`）。
- [x] **Step 3: 实现**（`claude_sessions/fileview.py`）
  - 模块 docstring 补上「Range 解析」。
  - `MEDIA_EXTS` 放在 `RENDER_TYPES` 定义之后；`classify_file` 在 image 判定之后加一行 media 判定。
  - `parse_range` 用一个 `re.fullmatch` 正则（数字限 `\d{0,18}`，避免超长数字触发 `int()` 的长度限制异常），算法：

```python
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
```

- [x] **Step 4: 跑测试确认通过** — 同 Step 2 命令，期望 `FileViewPureTests` 全绿；再跑全量 `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'` 确认无回归。

---

### Task 2: HTTP——meta 带 `mime`，流式应答支持 Range

**Files:**
- Modify: `claude_sessions/http_api.py:108-110`（`_json` 透传 `headers`）、`:725-727`（meta 响应）、`:747-763`（`_send_stream`）
- Test: `tests/test_file_preview.py`（`FileEndpointTests` 追加四个测试与 `ranged` 辅助）

**Interfaces:**
- Consumes: Task 1 的 `fileview.parse_range` / `fileview.RangeNotSatisfiable` / `fileview.render_content_type`。
- Produces:
  - `GET /file?path=…&meta=1` → `{ok, path, name, size, kind, mime?}`：仅 `kind == "media"` 时带 `mime`（值取 `fileview.render_content_type(fp)`）。
  - `_json(self, obj, code=200, headers=())` — 新增可选关键字参数，原样交给 `_raw`。
  - `_send_stream` 应答：`Range` 满足 → `206` + `Content-Range: bytes start-end/size`、正文为该切片；`Range` 缺省或不支持 → `200` 整文件；越界 → `416` + `Content-Range: bytes */size` + JSON 错误体。所有情况带 `Accept-Ranges: bytes`。

- [x] **Step 1: 写失败测试**（`FileEndpointTests` 追加辅助与测试）

```python
def ranged(self, path, value):
    return urlopen(Request(self.base + path, headers={"Range": value}))
```

```python
def test_meta_音视频带mime_内容仍是附件下载(self):
    clip = self.root / "clip.mp4"
    clip.write_bytes(b"\x00" * 1024)
    (self.root / "tone.mp3").write_bytes(b"\xff\xfb\x90\x64")
    (self.root / "doc.md").write_bytes(b"# t")

    def q(p):
        return urllib.parse.quote(str(p))
    meta = json.load(self.get("/file?path=" + q(clip) + "&meta=1"))
    self.assertEqual((meta["kind"], meta["mime"]), ("media", "video/mp4"))
    meta = json.load(self.get("/file?path=" + q(self.root / "tone.mp3") + "&meta=1"))
    self.assertEqual((meta["kind"], meta["mime"]), ("media", "audio/mpeg"))
    # 其它类型不带 mime：响应形状不变
    meta = json.load(self.get("/file?path=" + q(self.root / "doc.md") + "&meta=1"))
    self.assertEqual(set(meta), {"ok", "path", "name", "size", "kind"})
    # 「下载」入口语义不变：内容模式仍是附件
    r = self.get("/file?path=" + q(clip))
    self.assertIn("attachment", r.headers["Content-Disposition"])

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
    self.assertEqual((ctx.exception.code, ctx.exception.headers["Content-Range"]),
                     (416, f"bytes */{n}"))

def test_file_附件下载同样支持Range(self):
    blob = self.root / "blob.bin"
    blob.write_bytes(b"\x00\xff" * 8)
    r = self.ranged("/file?path=" + urllib.parse.quote(str(blob)), "bytes=2-3")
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
    h.wfile, h.headers = Closed(), {"Range": "bytes=0-"}
    big = self.root / "big.mp4"
    big.write_bytes(b"\x00" * (3 << 20))
    h._send_stream(big, "video/mp4", big.stat().st_size)      # 不抛异常
    self.assertEqual(codes, [206])
```

- [x] **Step 2: 跑测试确认失败** — `PYTHONPATH=. uv run python -m unittest tests.test_file_preview.FileEndpointTests -v`，期望 4 个新测试失败（`KeyError: 'mime'` / `AssertionError: 200 != 206` / `AssertionError: 200 != 206` / `ConnectionAbortedError`）。
- [x] **Step 3: 实现**（`http_api.py`）
  - `_json(self, obj, code=200, headers=())` → `self._raw(body, code, headers=headers)`。
  - `_file_endpoint` 的 meta 分支：`kind == "media"` 时字典多带 `"mime": fileview.render_content_type(fp)`。
  - `_send_stream`：
    - 用 `fileview.parse_range(self.headers.get("Range"), size)` 求 `start, end`；捕获 `RangeNotSatisfiable` → `self._json({"ok": False, "error": "Range 超出文件长度"}, 416, headers=[("Content-Range", f"bytes */{size}")])` 后 return。
    - 命中 Range（`parse_range` 返回非 `None`，含 `bytes=0-`）→ 状态码 `206` 并发 `Content-Range: bytes start-end/size`；未命中 → `200` 整文件；一律发 `Accept-Ranges: bytes`；`Content-Length` 为 `end - start + 1`。
    - `f.seek(start)` 后按 `min(1 MiB, 剩余)` 循环读写，整个写入包在 `try/except OSError: pass` 里（与 `_sse` 的断开处理一致）。
- [x] **Step 4: 跑测试确认通过** — Step 2 的命令，期望 `FileEndpointTests` 全绿；再跑全量 unittest。

---

### Task 3: 预览页播放器、文档同步与真实浏览器验证

**Files:**
- Modify: `templates/preview.html:26`（样式）、`:59`（`KIND_ZH`）、`:186-209`（`renderHead`）、`:211-236`（`render`）
- Modify: `CLAUDE.md:81-95`（HTTP 层段落）
- Test: `tests/test_frontend_controls.js`（文件末尾追加预览页 boot 与两个测试）

**Interfaces:**
- Consumes: Task 2 的 meta 字段 `kind: "media"` + `mime`。
- Produces: `/view` 页面对 media 渲染 `<video controls preload="metadata" playsinline>` 或 `<audio controls preload="metadata">`，`src` 为已有的 `fsUrl(meta.path)`。

- [x] **Step 1: 写失败测试**（`test_frontend_controls.js` 末尾追加；预览页脚本是自执行 IIFE，只注入它用到的最小 DOM）

```js
const previewHtml = fs.readFileSync(path.join(__dirname, '../templates/preview.html'), 'utf8');
const settle = async () => { for(let i=0;i<30;i++) await Promise.resolve(); };
function bootPreview(meta){
  const source = previewHtml.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\r\n/g, '\n');
  const nodes = new Map(), created = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:'', hidden:true, href:'#', title:'',
      addEventListener(){}, appendChild(child){this.child = child;}});
    const el = nodes.get(id);
    if (!el.trackHTML) { let markup = ''; Object.defineProperty(el, 'innerHTML',
      {get: () => markup, set: value => {markup = value;}}); el.trackHTML = true; }
    return el;
  };
  const context = vm.createContext({document:{
      getElementById:node, title:'',
      createElement:tag=>{const el = {tagName:tag.toUpperCase(), attrs:{}, listeners:{},
        setAttribute(n, v){this.attrs[n] = v;},
        addEventListener(type, listener){(this.listeners[type] ||= []).push(listener);}};
        created.push(el); return el;},
    }, window:{confirm:()=>true}, location:{search:'?path=' + encodeURIComponent(meta.path)},
    URLSearchParams, fetch:async () => ({ok:true, status:200, json:async () => meta}), console});
  vm.runInContext(source, context);
  return {node, created};
}

test('预览页：音视频用 video/audio 内联播放，src 走 /fs 并保留真实文件名', async () => {
  const b = bootPreview({ok:true, kind:'media', mime:'video/mp4', name:'a b+1.mp4',
    size:5000000, path:'F:\\v\\a b+1.mp4'});
  await settle();
  const [video] = b.created;
  assert.equal(video.tagName, 'VIDEO');
  assert.equal(video.src, '/fs/F%3A/v/a%20b%2B1.mp4');
  assert.equal(video.controls, true);
  assert.equal(video.preload, 'metadata');
  assert.ok('playsinline' in video.attrs);
  assert.equal(b.node('pv-main').child, video);
  assert.equal(b.node('pv-raw').textContent, '下载');
  assert.match(b.node('pv-chip').textContent, /^视频 · /);

  const a = bootPreview({ok:true, kind:'media', mime:'audio/mpeg', name:'t.mp3',
    size:1, path:'F:\\v\\t.mp3'});
  await settle();
  const [audio] = a.created;
  assert.equal(audio.tagName, 'AUDIO');
  assert.equal(audio.src, '/fs/F%3A/v/t.mp3');
  assert.equal('playsinline' in audio.attrs, false);
  assert.match(a.node('pv-chip').textContent, /^音频 · /);
});

test('预览页：浏览器解不了码或读取失败时回退为提示与下载链接', async () => {
  for (const [code, text] of [[4, '无法播放'], [3, '无法播放'], [2, '读取文件失败']]) {
    const b = bootPreview({ok:true, kind:'media', mime:'video/quicktime', name:'c.mov',
      size:1, path:'F:\\v\\c.mov'});
    await settle();
    const [video] = b.created;
    video.error = {code};
    for (const listener of video.listeners.error) listener();
    assert.match(b.node('pv-main').innerHTML, new RegExp(text));
    assert.match(b.node('pv-main').innerHTML, /href="\/file\?path=F%3A%5Cv%5Cc\.mov"/);
    assert.equal(b.node('pv-raw').textContent, '下载');
  }
});
```

- [x] **Step 2: 跑测试确认失败** — `node --test tests/test_frontend_controls.js`，期望 2 个新测试失败（`created` 为空 / chip 文案为 `media`），其余不变。
- [x] **Step 3: 实现**（`preview.html`）
  - 样式：`video{display:block;max-width:100%;margin:0 auto;border-radius:8px;background:#000}`、`audio{display:block;width:100%;max-width:640px;margin:60px auto 0}`。
  - `KIND_ZH` 加 `media: "音视频"`（兜底文案）；类型 chip 对 media 改按 `mime` 是否以 `audio/` 开头显示「音频」/「视频」，其余类型仍查 `KIND_ZH`。
  - `renderHead`：`binary` 与 `media` 的头部链接文案都是「下载」（`href` 仍是 `fileUrl`）。
  - `render`：`kind === "media"` 时调用新增的 `renderMedia(meta)` 后 return。`renderMedia`：`document.createElement(tag)`（`mime` 以 `audio/` 开头为 `audio`，否则 `video`），设 `controls = true`、`preload = "metadata"`，视频 `setAttribute("playsinline", "")`；`addEventListener("error", …)`：`el.error.code === 2` 显示「读取文件失败」，其余显示「当前浏览器无法播放该格式」，两者都附 `mime` 与指向 `fileUrl` 的「下载原始文件」链接（写在 `main.innerHTML`，外层 `pv-bin`，同 binary 分支）；监听注册后再赋 `src = fsUrl(meta.path)`，`main.innerHTML = ""` 后 `appendChild(el)`。
- [x] **Step 4: 跑测试确认通过** — Step 2 的命令，期望全绿。
- [x] **Step 5: 真实浏览器验证**（一次性，脚本与媒体放临时目录，不入库）
  1. ffmpeg 生成测试媒体（mp4 **不加 faststart**，让 moov 留在文件尾）：
     `ffmpeg -y -f lavfi -i testsrc2=size=1280x720:rate=30 -f lavfi -i sine=frequency=440:sample_rate=48000 -t 20 -c:v libx264 -preset veryfast -b:v 6M -c:a aac -b:a 128k clip.mp4`
     `ffmpeg -y -f lavfi -i sine=frequency=440:sample_rate=48000 -t 20 -c:a libmp3lame -b:a 128k tone.mp3`
  2. 临时 `serve.py`：`monitor.Monitor(600)` + `ThreadingHTTPServer(("127.0.0.1", 8799), monitor.make_handler(mon, 3))`，`uv run python serve.py` 后台运行（与单元测试同搭法，不触碰真实 `~/.claude` 状态）。
  3. Playwright（npx 缓存里的 playwright，`PW_PATH` 指向包目录）驱动**系统 Chrome**（`chromium.launch({channel: 'chrome'})`，开源构建的 Chromium 不含 H.264/AAC）打开 `/view?path=<clip.mp4>`，期望：存在 `video[src^="/fs/"]`；15 秒内 `readyState >= 1` 且 `duration ≈ 20`；请求记录里有带 `range` 头的 `/fs/` 请求且应答 206；`currentTime = 15` 后 `seeked` 且 `currentTime ≈ 15`、`videoWidth === 1280`；`play()` 2 秒后 `currentTime > 15.5`。`tone.mp3` 同法（`audio`、seek 到 10）。
  4. WebKit（`npm i playwright@1.49.1` 到临时目录以配 `webkit-2104`；装不上则跳过并如实说明）：打开同一页面，记录 `/fs/` 请求的 `range` 头与应答码。通过条件：请求带 `range` 且应答 206（能播则 `duration ≈ 20`），或解码器不支持时元素触发 `error` 且页面显示回退提示与下载链接。
- [x] **Step 6: 同步 `CLAUDE.md`**（HTTP 层段落）：`classify_file` 五类（音视频为 `media`）、`/file` meta 对 media 带 `mime`、预览页用 `<video>`/`<audio>` 内联播放（`src` 走 `/fs`、解不了码回退下载）、流式应答支持单段 `Range`（206 / 416，`Accept-Ranges: bytes`）。
- [x] **Step 7: 全量验证** — `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'` 与 `node --test tests/test_frontend_controls.js` 均全绿；`git status` 确认只动了计划内的文件。

---

## 实施说明（执行与审查后补记）

执行方式为 Native（本会话逐任务实现、TDD）。上面的测试代码块是初版，**最终测试以
`tests/test_file_preview.py`、`tests/test_frontend_controls.js` 为准**，与初版的差异如下。

**执行中按测试质量规则调整的**

- Task 1：`MEDIA_EXTS` 与派生集合相等的断言是镜像断言（期望值由被测代码推导），
  已改为行为断言。
- Task 2：去掉「非 media 的 meta 不带 `mime`」的响应形状断言（多出字段不破坏任何
  消费者，只有故意改动才会失败）；「音视频内容仍是附件下载」的回归断言并入
  `test_file_附件下载保留且支持Range`。
- Task 3：初版期望值有两处笔误，上面已就地改正——播放器 `src` 里盘符冒号按既有
  `fsUrl` 编码为 `%3A`；`error.code === 2` 的文案是「读取文件失败」。

**最终审查后修复的**

- 416 应答补上 `Accept-Ranges: bytes`（Task 2 的 Interface 要求所有情况都带，实现漏了）。
- `_send_stream`：响应头的写入也纳入断开保护；注释写明同一个 `try` 也包住打开与读取。
  新增 `test_响应头写入途中客户端断开不抛异常`。
- `parse_range` 只认 ASCII 数字（`\d` 在 Python 里还匹配 Unicode 十进制数字）；重复的
  `Range` 头行按 RFC 9110 等价于多段，忽略后给整文件。
  新增 `test_重复的Range头行按多段忽略给整文件`。
- 预览页：`meta.size === 0` 时不建播放器，直接提示「文件为空（可能尚未写入完成）」；
  `kindLabel` 在没有 `mime` 时回落到 `KIND_ZH.media`（原先那个键读不到）；`<video>`
  限高 `calc(100vh - 120px)`，竖屏录像的控件留在首屏内。前两项各补一条 node 测试，
  限高靠真实浏览器验证。

**验证记录**

- 全量：unittest 364 个、`node --test` 179 个，全部通过。
- 系统 Chrome：mp4（moov 在文件尾）与 mp3 可播可拖；竖屏视频 382.5×680（视口高
  800）、横屏 828×465.75，纵横比都不变；空文件不建播放器、提示正确。
- Playwright WebKit 18.2：可播可拖。
- Safari 式请求重放（`bytes=0-1` 探测、带结束位置的整段请求、每 4 MiB 断开、seek
  中断）：48 项断言全过，`Content-Range` 起止与请求逐一一致。
- 未做：真机 iPhone Safari 抽测（本机没有真机）。

**约束变更**：初版约定「本次不提交」；审查后用户要求修复 issue、合并到 main 并 push。
