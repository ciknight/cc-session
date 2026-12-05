# 音视频在线预览 — 设计

日期：2026-12-05
状态：已实施（见 docs/superpowers/plans/2026-12-05-media-preview.md；执行与审查后的调整记录在该计划的「实施说明」里）

## 意图

`/view` 打开 mp4 时显示「该文件类型暂不支持在线预览」，唯一出口是下载。
希望点开链接就能在浏览器里播放，不用先下载再找播放器；mp3 同理。

**现状**：`classify_file` 只认 markdown / 文本 / 图片，音视频落进 `binary`；
`/file` 对二进制一律 `Content-Disposition: attachment`。而 `/fs/<路径>` 早已把
`.mp4` 等按真实 MIME（`video/mp4` 等）流式输出——只是预览页从没用它做过播放器，
且 `_send_stream` 不支持 `Range`。

## 目标 / 非目标

- 目标：`/view` 打开 mp4 / webm / mov 与 mp3 / wav / m4a / flac / ogg 时显示
  内联播放器，可拖进度条；头部保留「下载」入口。
- 非目标：对话消息里内嵌播放器（仍是链接 → `/view` 新标签）；字幕、倍速、
  循环等增强；转码、缩略图、播放列表；新增音视频扩展名。
- 反目标：把整个文件读进内存（服务端或浏览器 fetch 成 Blob）；为播放引入
  前端库或任何新依赖。

## 约束

- 无新依赖：标准库 + 原生 `<video>` / `<audio>`。
- 服务无鉴权、仅可信环境，沿用现有前提；音视频响应不执行脚本，
  不需要额外沙箱。
- **能否解码由浏览器与编解码器决定**，服务端不转码：Safari 不解 Ogg，
  Firefox 不解 QuickTime，开源构建的 Chromium 不含 H.264/AAC。
  解不了码时必须回退成提示 + 下载，不能只留一个黑框。
- 会话里 AI 写出的 mp4/mp3 链接已被 `rewriteConvLinks` 改写到 `/view`，
  无需改动主 SPA。

## 方案对比

- **A（选定）：预览页渲染 `<video>`/`<audio>` + 后端补 Range** —
  `src` 指向已有的 `/fs/`（真实 MIME、流式、无 attachment），
  `_send_stream` 支持单段 `Range` 应答 206。
- B：只改预览页，不动后端 — 最省事，浏览器确实能起播；但没有 206 就不能
  seek，元数据（moov）在文件尾的 mp4 要整片下完才起播，iPhone Safari
  依赖 `bytes=0-1` 探测，拿不到 206 常常直接不播。
- C：`/file` 对音视频改成内联应答，预览页直接跳转、交给浏览器原生播放器 —
  代码最少，但丢掉预览页的路径/大小/下载入口，也改变了「`/file` 的二进制
  即下载」这一既有语义（该端点与会话链接共用）。

## 设计

### fileview.py

- `MEDIA_EXTS`：由 `RENDER_TYPES` 里类型以 `video/` / `audio/` 开头的扩展名
  派生（单一事实来源，以后往 `RENDER_TYPES` 加音视频类型自动纳入）。
- `classify_file` 新增返回值 `media`，判定顺序
  markdown → image → **media** → text → 嗅探。
- MIME 不新增函数：meta 里直接用已有的 `render_content_type(fp)`。
- `parse_range(value, size)`：纯函数，解析单段 `bytes=` Range 头，返回
  `(start, end)` 闭区间。
  - 缺省、单位不是 bytes、多段（含逗号）、两头都空、`end < start`、
    非 ASCII 数字 → 返回 `None`（调用方忽略 Range，给整文件 200）。
  - `bytes=a-b` / `bytes=a-` / `bytes=-n`（末 n 字节）；`end` 夹到 `size-1`；
    后缀长度超过文件时给整个文件。
  - `Content-Range` 的起止必须与请求一致，只在请求的结束位置越界时截短——
    Safari 的请求总带结束位置，对不上就拒绝播放。
  - `a >= size`、空文件上的任意 Range、`bytes=-0` → 抛 `RangeNotSatisfiable`。

### http_api.py

- `GET /file?path=…&meta=1`：`kind == "media"` 时额外带 `mime`；
  其余类型响应不变。
- `GET /file`（内容模式）：media 仍走二进制附件下载——「下载」入口保持原语义。
- `_send_stream`（`/file` 附件与 `/fs` 流式应答共用）：
  - 解析请求的 `Range`；满足 → `206 Partial Content` +
    `Content-Range: bytes start-end/size`，`seek(start)` 后只写 `end-start+1` 字节；
    `Range` 缺省/不支持 → `200` 整文件。
  - 重复的 `Range` 头行按 RFC 9110 等价于逗号列表（多段），同样忽略。
  - 所有流式应答带 `Accept-Ranges: bytes`。
  - 越界 → `416` + `Content-Range: bytes */size` + JSON 错误体
    （`_json` 增加可选 `headers` 透传）。
  - 取舍：附件下载同样处理 Range（下载工具的断点续传因此受益，浏览器普通
    点「下载」不带 Range、行为不变）。
  - 写入途中客户端断开（`OSError`：Windows 为 `ConnectionAbortedError`，
    其余平台 `BrokenPipeError`/`ConnectionResetError`）静默返回：浏览器 seek 时
    会主动掐掉旧请求，否则每次拖动都向 stderr 打印 traceback。写法与 `_sse`
    现有处理一致。响应头与正文的写入都在同一个 `try` 里；它也包住了打开与读取——
    `stat` 之后文件被删除或截断时同样静默（响应头已发出，连接随长度不符中断）。

### preview.html

- `render`：`kind === "media"` → `renderMedia`：
  - `mime` 以 `audio/` 开头用 `<audio>`，否则 `<video>`；`controls`、
    `preload="metadata"`（打开页面不立刻整片下载），视频加 `playsinline`
    （iPhone 上点播放不强制全屏）。
  - `meta.size === 0`（文件尚未写入完成，如 AI 正在生成）时不建播放器，
    直接显示「文件为空（可能尚未写入完成）」+ 下载链接。
  - `src` 用 `fsUrl(meta.path)`（与 HTML「渲染预览」同一 URL 构造）。
  - 监听元素 `error`（不冒泡）：`MediaError.code == 2`（网络）显示「读取文件失败」，
    其余（解码/不支持）显示「当前浏览器无法播放该格式」+ MIME；两种都给
    「下载原始文件」链接（指向 `/file` 附件）。
- `renderHead`：media 的头部链接文案为「下载」（同 binary）。
- 类型 chip：按 mime 显示「视频」/「音频」，没有 `mime` 时回落 `KIND_ZH` 的「音视频」。
- 样式：`video` 限宽 `max-width:100%`、限高 `max-height:calc(100vh - 120px)`
  （竖屏录像的原生控件留在首屏内），居中黑底；`audio` 宽度 100% 上限 640px。

### 测试

- unittest（`tests/test_file_preview.py`）：
  - 纯函数：media 分类（大小写扩展名）、`parse_range` 各种形式与 416 条件。
  - HTTP：`/file` meta 的 `kind`/`mime`；`/fs/<mp4>` 的 206/200/416、
    `Content-Range`、`Accept-Ranges`、正文切片正确；多段/非法 Range 给 200；
    `/file` 内容模式仍是附件；客户端断开不抛异常。
- 前端：预览页 JS 依赖 DOM，现有 node 测试不覆盖 `preview.html`；播放器
  分支用真实浏览器实测（见计划）。
- 真实浏览器（一次性验证，不进测试套件）：ffmpeg 生成 H.264 mp4 / mp3，
  用系统安装的 Chrome（开源构建的 Chromium 不含 H.264/AAC）打开 `/view`，
  确认 `<video>`/`<audio>` 出现、`duration` 正常、seek 生效、服务端收到带
  `Range` 的请求并回 206；WebKit 观察请求形态。

### 文档

- `CLAUDE.md`：HTTP 层段落同步五类分类、media 内联播放与 `/fs` 的 Range 支持。
