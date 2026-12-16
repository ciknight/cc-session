# 密钥检查详情与网页原地替换 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
> 执行方式：4 个并行子代理，文件零重叠；各自只做简单验证，全部完成后再集中测试与修复。

**Goal:** 密钥检查报告展示打码详情，并支持按发现行在限定条件下原地脱敏替换，同时保持自动清理关闭。

**Architecture:** 扩展现有两遍核验的 `secret_report.scan_project` 返回详情、可改写数与版本令牌；`secret_rewrite.rewrite_file` 增加按行号+规则选择模式；`Monitor` 协调活跃写入者检查、文件锁与写入保护，经新 HTTP 接口提供网页替换；前端报告面板展示详情与替换按钮。

**Tech Stack:** Python 3 标准库（`hmac`/`hashlib`/`http.server`）、现有 Windows NTFS 写入保护、原生 JS + `<details>`、`unittest`、`node --test`。

**Spec:** `docs/superpowers/specs/2026-12-16-secret-detail-replace-design.md`

## Global Constraints

- 详情与报告永不返回原值、首尾片段或凭据指纹；片段内所有命中替换为 `<redacted-token>` / `<redacted-private-key>`，并再用 `mask_text` 兜底。
- `SECRET_TRANSCRIPT_WRITES` 保持 `False`（自动清理关闭）；手动替换由新开关控制，不接受环境/命令行/网页覆盖。
- 报告既有预算不变：20 秒、128 MiB、100,000 行、10,000 条目、200 条发现。
- 替换只修改所选 1 基行号中指定规则的命中；整份文件仍须逐行验证 JSON 与暂存文件，其他字节/行保持原样。
- 不提供全量替换、按会话整体替换或命令行入口。
- 代码与注释使用中文；遵循现有锁序与安全日志约定（日志不含原文）。

## Review Focus

- 同一行同一规则含可改写和不可改写命中时，报告计数与替换数分开，替换不报错也不误改签名/受保护字段。
- 片段窗口边界切到另一处命中（或私钥中间）时不能漏出部分原值。
- 替换请求在报告之后文件被追加/截断/换 inode 时必须返回 `stale`，不得改错行。
- 子代理会话替换时同时检查父会话活跃状态与父 SID 的 CLI 登记进程。
- 浏览器收到乱序/过期报告或替换响应，或切换项目后，不能把旧行错误状态/旧结果画到当前面板。

---

### Task 1: 报告详情、可改写数与版本令牌（`secret_report.py`）

**Files:**
- Modify: `claude_sessions/secret_report.py`
- Modify: `tests/test_secret_report.py`

**Interfaces:**
- Produces:
  - `FindingDetail(location: str, length: int, editable: bool, snippet: str)`（dataclass，可被 `asdict` 序列化）
  - `Finding(sid, line, rule, count, editable_count, linkable, version, details)`；`asdict(finding)` 的 JSON 字段为 `sid, line, rule, count, editable_count, linkable, version, details`，`details` 项为 `location, length, editable, snippet`
  - `finding_version(version_key: bytes, sid: str, path: Path, stamp: tuple, line: int, rule: str) -> str`
  - `scan_project(..., version_key: Optional[bytes] = None) -> dict`，返回 `findings` 每项含上述字段
- 常量建议：`_MAX_DETAILS_PER_FINDING = 4`、`_DETAIL_CONTEXT = 80`
- `version` 材料：`json.dumps([sid, str(path.absolute()), list(stamp), line, rule], ensure_ascii=False, separators=(",", ":")).encode("utf-8")`，用 `hmac.new(version_key if version_key is not None else b"", material, hashlib.sha256).hexdigest()`；`stamp` 形如 `(st_dev, st_ino, st_size, st_mtime_ns)`（即 `_stamp(info)`）。
- 详情必须在现有第二遍摘要校验循环中由同一条 `record` 生成，不额外读盘；超过上限的命中只计入 `count`，不生成详情。
- 位置标签只用固定映射（消息正文/思考/工具参数/工具结果/工具输出/错误输出/文件内容/diff 行/系统内容），不输出任意 JSON 键名或工具名。

**Steps:**
- [ ] **Step 1: 写失败测试**：在 `tests/test_secret_report.py` 补用例：文本/思考/工具参数/工具结果/stdout/diff/PEM 详情字段与固定标签；同一行同规则多命中时 `details` 截断但 `count` 完整；`editable_count` 区分受保护思考签名与可改写正文；片段含命中处占位符且不含 `TOKEN` 原值；`version` 在固定 `version_key` 下稳定、改行或改 key 后变化；同时更新旧精确断言（新增字段）。
- [ ] **Step 2: 运行测试确认失败**：`PYTHONPATH=. uv run python -m unittest tests.test_secret_report -v`。
- [ ] **Step 3: 实现**：在 `secret_report.py` 增加 dataclasses/常量/`finding_version`/字段文本解析与片段生成；`_report_file` 接收 `version_key` 并在按规则分组时填 `editable_count`、`details`、`version`；`scan_project` 透传 `version_key`。片段：取目标命中前后 `_DETAIL_CONTEXT` 字符窗口，把同字段所有与窗口相交的命中区间替换为占位符（合并重叠区间），两端按需加 `…`，最后 `mask_text` 兜底。
- [ ] **Step 4: 简单验证**：运行该测试文件通过；检查报告 JSON 字符串不包含 `TOKEN`。

### Task 2: 按行号与规则选择改写（`secret_rewrite.py`）

**Files:**
- Modify: `claude_sessions/secret_rewrite.py`
- Modify: `tests/test_secret_rewrite.py`

**Interfaces:**
- Produces: `rewrite_file(path, rules, *, selection=None, mark_key=None, allow_write, guard_factory=open_rewrite_guard, line_rules=None)`
  - `line_rules: Optional[Mapping[int, Collection[str]]] = None`：1 基行号 -> 允许规则集合。
  - `selection is not None and line_rules is not None` -> `RewriteResult('invalid')`。
  - `line_rules` 非法键/值（非正整数行号、非字符串规则、空规则集）或同时传入 `selection` -> `invalid`。
  - 该模式只对指定行中 `hit.editable` 且规则在集合内的命中调用 `redact`；整份文件仍逐行 `_record` 校验并验证暂存 JSON。
  - 任一指定 `(行号, 规则)` 未匹配到可改写命中（含行号超出）时返回 `RewriteResult('stale')`，不提交；无任何改动时返回 `'unchanged'`。
- 现有 `selection`/`marks` 与 `selection=None` 行为不变。

**Steps:**
- [ ] **Step 1: 写失败测试**：在 `tests/test_secret_rewrite.py` 增加：按行+规则只改目标命中且保留其他行/其他规则与行尾；缺少目标行/规则返回 `stale` 且原文件不变；`selection` 与 `line_rules` 同传返回 `invalid`；非法映射返回 `invalid`；`line_rules={}` 返回 `unchanged`。保持现有测试通过。
- [ ] **Step 2: 运行确认失败**：`PYTHONPATH=. uv run python -m unittest tests.test_secret_rewrite -v`。
- [ ] **Step 3: 实现**：规范化 `line_rules`，循环用 `enumerate(source, 1)` 记录行号；维护剩余目标集合，命中后消去；循环结束仍有剩余返回 `stale`；沿用现有 `stage`/`_InvalidLine`/异常处理与计数。
- [ ] **Step 4: 简单验证**：运行该测试文件通过。

### Task 3: 开关、Monitor 协调与 HTTP 替换接口

**Files:**
- Modify: `claude_sessions/config.py`
- Modify: `claude_sessions/core.py`
- Modify: `claude_sessions/http_api.py`
- Modify: `tests/test_management_api.py`（更新扫描报告精确断言）
- Create: `tests/test_secret_replace.py`

**Interfaces:**
- `config.py`：新增 `SECRET_WEB_REPLACE = True`（网页手动替换开关）；保留 `SECRET_TRANSCRIPT_WRITES = False`。
- `core.py`：新增
  ```python
  def replace_secret_finding(self, sess, project: str, line: int, rule: str,
                             version: str) -> tuple[int, dict]:
  ```
  返回 `(http_status, payload)`；使用 `secret_report.finding_version(self.secret_pending.mark_key, ...)` 核对当前 `os.lstat` 的 `(st_dev, st_ino, st_size, st_mtime_ns)`，持有每文件 `scan_locks` 锁与 `secret_rewriting` 预约；检查活跃写入者（`busy`/`starting_sids`/`remote_queues`/`hosted_by_sid` 存活、会话或父会话有效 `working` 状态、`backfilling`/`remote_pending`/`buf`、子代理用父 SID 探测 `probe_registered_writers` 且不可靠/存活都拒绝）；调用 `rewrite_file(..., selection=None, mark_key=None, line_rules={line: {rule}}, allow_write=still_safe)`；`changed` 后在锁内调用 `_scan_path_locked` 强制重扫（必要时清消息缓存），返回 `(200, {"status":"changed","counts":{...}})`；状态映射：`stale`/`invalid` -> `(409, {"status": ...})`，`busy` -> `(423, {"status":"busy"})`，`unsupported` -> `(501, {"status":"unsupported"})`，`failed` -> `(500, {"status":"failed"})`，`unchanged` -> `(200, {"status":"unchanged"})`。
- `http_api.py`：
  - `_project_secret_scan` 调 `scan_project(..., version_key=mon.secret_pending.mark_key)`。
  - 新增 `POST /projects/secret-replace`：同源 + `Content-Type: application/json` + 无 query + 独立请求体读取（沿用扫描接口的 16 KiB/超时/重复键校验）；严格 JSON 键集合 `{"project","sid","line","rule","version"}`，校验项目键、`valid_sid`、`line` 为正整数（拒绝 bool）、`rule` 在 `_RULE_NAMES`、`version` 为 64 位小写十六进制；全局 `secret_replace_slot` 非阻塞（占用返回 429 `{"error":"已有密钥替换在运行，请稍后重试"}`）。
  - 项目不在看板 -> 404 `{"error":"该项目未登记在看板中"}`；用 `_project_secret_scope` 确认 `sid in linkable`（否则 409 `{"status":"stale"}`），再用 `_scoped_session(mon, sid, project, keep_content=False)`（失败返回既有错误/映射 stale）；成功调用 `mon.replace_secret_finding(sess, project, line, rule, version)`；所有响应带 `Cache-Control: no-store`。
- 前端契约依赖 Task 1/2 所列字段与签名；本任务不修改模板/前端测试。

**Steps:**
- [ ] **Step 1: 写失败测试**：更新 `test_management_api.py` 报告精确断言为新字段；新建 `tests/test_secret_replace.py` 覆盖：扫描返回详情/令牌；成功替换只改目标行规则、其他命中保留、响应 changed 且后续扫描命中减少；版本令牌过期/文件追加返回 409 stale 且文件不变；活跃状态（working/hosted/busy/父会话活跃）、存活登记进程、探测不可靠返回 423 busy；`SECRET_WEB_REPLACE=False` 返回 501；平台不支持（patch guard_factory 或平台）返回 501；非法 body/键/类型 400，错误 Content-Type 415，跨站 Origin 403，并发替换 429；子代理替换检查父 SID 写入者；替换后 `_scan_path_locked` 已更新会话状态。测试可 patch `claude_sessions.secret_rewrite.rewrite_file` 或 `open_rewrite_guard` 以跨平台/避免真写；Windows 下补一条真实守卫成功用例（失败则跳过）。
- [ ] **Step 2: 运行确认失败**：`PYTHONPATH=. uv run python -m unittest tests.test_secret_replace tests.test_management_api -v`。
- [ ] **Step 3: 实现** `config.py`、`core.py`、`http_api.py`；注意子代理父会话对象/父状态解析与 `cli_live` 不单独依赖缓存；`allow_write` 再核对 fstat 与活跃条件；安全日志不含原文/路径敏感内容。
- [ ] **Step 4: 简单验证**：运行上述两个测试文件通过；确认 `tests/test_secret_monitor.py` 中自动清理关闭用例仍通过。

### Task 4: 前端报告详情与替换按钮（`templates/index.html`）

**Files:**
- Modify: `templates/index.html`
- Modify: `tests/test_frontend_controls.js`

**Interfaces:**
- 报告发现行字段：`sid, line, rule, count, editable_count, linkable, version, details:[{location, length, editable, snippet}]`。
- 前端只接受 `sid/line/count/editable_count/version` 与 `details` 结构合法的响应；规则名仍用 `SECRET_RULE_NAMES` 白名单映射，未知规则文案不注入。
- 替换请求：`POST /projects/secret-replace`，`Content-Type: application/json`，body `{project, sid, line, rule, version}`；根据响应 `status` 映射中文提示（changed/unchanged/stale/busy/unsupported/invalid/failed），成功/unchanged 后自动触发 `scan()` 重新检查。

**Steps:**
- [ ] **Step 1: 写失败测试**：更新 `tests/test_frontend_controls.js` 的 `secretItem`/`secretReport` 夹具为新形状与旧说明文案断言；新增用例：详情位置/长度/不可改写/片段经转义渲染、“另有 N 处”、无 `linkable` 或无 `editable_count` 时不显示可用替换按钮；点击替换 `window.confirm` 被调用（取消不发请求）、请求 body/headers 正确、`changed` 后自动重扫、`stale/busy/unsupported` 行内提示且不重扫、进行中防重入、切项目/旧面板响应不污染当前报告、失败后保留原列表。
- [ ] **Step 2: 运行确认失败**：`node --test tests/test_frontend_controls.js`。
- [ ] **Step 3: 实现**：在 `bindSecretReport` 的 `paint` 中渲染可折叠详情（`<details>`，片段用 `esc` 放入可换行 `<pre>`/`<code>`）与替换按钮（`data-secret-replace-index`）；更新 `scan` 校验；新增替换请求状态（按项目保存、请求实例守卫、行内错误、进行中禁用、确认文案含 sid/行/规则/可改写数与不可撤回/凭据轮换提醒）；更新报告说明文字与必要 CSS（`#secretfindings` 区域，片段自动换行）。
- [ ] **Step 4: 简单验证**：运行前端测试通过；确认模板内联脚本无连续两个左花括号（Jinja 冲突）。

### Task 5: 文档同步与集中验证（主代理收尾）

**Files:**
- Modify: `CLAUDE.md`
- Modify: `docs/superpowers/specs/2026-12-14-session-secret-redaction-design.md`（状态/写入说明）
- Modify: 本计划文件（记录偏差与最终验证结果）

**Steps:**
- [ ] 汇总并行实现结果，运行集中测试：
  `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`
  `node --test tests/test_frontend_controls.js`
- [ ] 修复失败并重跑；检查真实模板渲染一次（Jinja 无冲突）与合成转录冒烟（详情可见、替换只改目标、报告不含原值）。
- [ ] 更新 `CLAUDE.md` 密钥检查段落：手动替换入口/限制/自动清理仍关闭；把实施偏差回写到本计划文件。
## 实施偏差与最终验证结果

### 实施偏差

- 子代理会话替换：`_project_secret_scope` 的 `linkable` 集合只含主会话 SID，替换接口因此改查父 SID 是否在 `linkable` 中，并在 `_scoped_session` 通过后额外核对 `registered_agents` 中该子代理登记路径唯一且等于实际路径。
- 子代理会话的 `cwd` 可能为空，核心层项目归属校验改用父会话的 `cwd`；活跃写入者探测使用父 SID。
- 活跃探测在一次替换中会执行多次（初次检查 + `allow_write` 两次复核），测试按此断言。
- 新增 `config.SECRET_WEB_REPLACE = True` 与自动清理开关分离，`SECRET_TRANSCRIPT_WRITES` 保持 `False`。

### 集中验证

- `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`：**807 tests OK**（Windows 本机）。
- `node --test tests/test_frontend_controls.js`：**274 pass / 0 fail**。
- `tests.test_secret_replace` 含 Windows 真实 NTFS 写入保护成功用例，9 项全部通过。
- 模板真实 Jinja 渲染成功（296830 字节），包含新报告文案与 `secret-replace` 逻辑，无连续双左花括号冲突。
- `tests.test_secret_monitor` 中自动清理关闭用例通过，确认 `SECRET_TRANSCRIPT_WRITES = False` 下不调用改写。
- 未执行 git commit（等待用户确认）。

### 审查问题修复

- 前端：替换进行中禁用「重新检查」并在 `scan()` 增加 `state.replacing` 守卫，避免并发重扫的旧结果覆盖替换后的报告；新增对应断言。
- 替换接口：会话不存在时返回 `404 {"status":"not_found"}`（对齐设计文档的 404 语义），前端行内提示“会话或项目已不存在，请重新检查。”；相关后端与前端测试已更新。
