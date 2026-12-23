# cc-switch 完整并入 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 cc-switch 的 profile/凭据/初始化/同步/global/local/env 全部并入看板，用 Python 实现并在网页管理；会话列表页设项目默认 profile+模型、会话页逐会话覆盖，启动 claude 时用临时 `--settings` 注入，不写项目 local。

**Architecture:** `cc_switch.py` 重写为与 cc-switch 数据格式兼容的 Python 实现（`~/.cc-switch` 目录不变），新增 `claude_sessions/cc_launch.py` 负责 profile patch 与临时 settings 文件；`session_preferences.py` 新增会话 profile 与项目默认存储；`core.py`/`hosted.py` 在一次性、新会话、托管、续跑启动点解析 profile/model/effort；`http_api.py` 加管理接口与投影；`templates/index.html` 加 `/profiles` 管理页、列表页项目默认面板与 composer 配置下拉。

**Tech Stack:** Python 标准库（unittest、subprocess、tempfile、hashlib、json）、Jinja 单文件 SPA（原生 JS）、Node `node:test`。

**Spec:** `docs/superpowers/specs/2026-12-21-cc-switch-merge-design.md`

## Global Constraints

- 代码、注释、文档都用中文；技术标识符保持原样。
- 不引入新依赖；不调用外部 `cc-switch`/Node/PowerShell 进程。
- `~/.cc-switch` 目录与文件格式（base/private/profiles/state/manifest/backups/`.write-lock`）保持与 cc-switch 兼容；现有 profile 无需迁移。
- 凭据（token、base URL 原值等）永不返回浏览器、不写日志、不进 job/错误信息/异常文本；网页编辑用占位符保留原值。
- 没有生效 profile 时，所有现有启动/模型/提示词行为保持原样。
- `templates/index.html` 内联脚本不得出现连续两个左花括号（Jinja）。
- 临时 settings 文件目录权限 0700、文件 0600，一次性进程结束/异常必删，托管退出/关闭清理。
- 测试命令：`PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v`；前端 `node --test tests/test_frontend_controls.js`；只跑点名测试时用 `-p 'test_xxx.py'`。

## 并行实施切分（按文件零重叠）

- **P1（cc-switch 核心）**：Task 1 → 2 → 3。文件：`session_preferences.py`、`cc_switch.py`、`cc_switch_templates/`、`tests/test_cc_switch.py`、`tests/test_session_preferences.py`。
- **P2（启动/运行时）**：Task 4 → 5 → 6。文件：`claude_sessions/cc_launch.py`、`claude_sessions/core.py`、`claude_sessions/hosted.py`、`tests/test_cc_launch.py`、`tests/test_model_execution.py`、`tests/fake_claude.py`。按 Task 4 的接口约定可先写代码，等 P1 落地后跑测试。
- **P3（HTTP）**：Task 7。文件：`claude_sessions/http_api.py`、`claude_sessions/config.py`、`tests/test_management_api.py`、`tests/test_api_projection.py`。
- **P4（前端）**：Task 8。文件：`templates/index.html`、`tests/test_frontend_controls.js`。与 P3 并行，按 Task 7 的接口契约写。
- 主控：Task 9（文档、计划回写）+ 全量集中测试与修复。子代理逐任务用路径限定提交：`git add -- <路径>` 后 `git commit -m ... -- <路径>`。

## Review Focus

- profile/内容里的 Unicode、Windows 保留名、符号链接与非普通文件：名称/路径必须拒绝，不通过链接读写（Task 1、Task 3 测试）。
- 临时 settings 文件在一次性超时、托管启动失败、进程退出、服务关闭时都要删除，不残留凭据（Task 4、Task 5、Task 6 测试）。
- `--claude-args` 自带 `--settings`（内联 JSON 或文件）与 profile patch、AskUserQuestion hook 合并：profile 凭据不丢、用户显式键覆盖 profile、只剩一个 `--settings` 参数（Task 4、Task 6 测试）。
- 项目默认切换时忙碌的托管进程返回 409 且不保存；空闲受影响托管标 `needs_rehost`；编辑/删除 profile、改凭据/base、sync、global 应用要让对应托管失效（Task 6、Task 7 测试）。
- 选定 profile 被删除后启动/发送给出固定错误、不静默回退；详情投影 `effective_profile_missing`、项目/会话偏好不被悄悄改写（Task 5、Task 6、Task 7 测试）。

---

### Task 1: profile 名称校验与两个偏好存储

**Files:**
- Modify: `session_preferences.py`
- Test: `tests/test_session_preferences.py`

**Interfaces:**
- Consumes: 现有 `_MapPreferences`、`validate_model`、`validate_project_path`、`_atomic_json_dump`、`UNSET`。
- Produces:
  - `validate_profile_name(name) -> str`：移植 cc-switch `validateProfileName`（1–120 个 Unicode 字母/数字/下划线起始，后接字母/数字/下划线/点/连字符；不能以 `.` 结尾；拒绝 Windows 保留名 `con/prn/aux/nul/com1-9/lpt1-9`（不区分大小写，保留名后可为 `.` 或字符串结束）；非字符串抛 `ValueError`）。非法时中文错误。
  - `ProfilePreferences(_MapPreferences)`：`field="profiles"`，文件 `claude-sessions/profile-preferences.json`，值 `validate_profile_name` 或 `None`；`get(sid)` / `set(sid, value)` / `bind(sid, value)` 语义同 `ModelPreferences`。
  - `default_project_key(cwd) -> str`：校验 `validate_project_path` 后返回 `os.path.normcase(os.path.normpath(str(Path(cwd).expanduser().resolve())))`。
  - `CCSwitchProjectPreferences(path)`：属性 `error`；方法 `get(cwd) -> dict | None`（`{"profile": str|None, "model": str|None}`），`set(cwd, profile=UNSET, model=UNSET) -> dict`（`UNSET` 表示保持原值；profile 为 `None` 或合法名称，model 为 `None` 或 `validate_model`；两项都 None 时删除记录；值与现状相同不写文件；原子写 `{"version":1,"projects":{key:{...}}}`；加载损坏置 `error` 并拒绝写入，错误文案「cc-switch 项目配置文件无法读取或格式损坏，请先修复或移走该文件」/「cc-switch 项目配置保存失败，请检查目录权限或磁盘空间」）。

- [ ] **Step 1: 写失败测试**

在 `tests/test_session_preferences.py` 新增（类内或新 TestCase）：
- `test_validate_profile_name_follows_cc_switch_rules`：接受 `glm`、`my_prof.v2`、`中文配置`、`_a`；拒绝 `""`、`../x`、`a/b`、`.x`、`a.`、`con`、`COM1.json`、长度 121、非字符串。
- `test_profile_preferences_roundtrip_and_corruption`：set/bind/None 删除、损坏 JSON 后 `set` 抛 `ValueError` 且不覆盖文件、非法名称被拒。
- `test_project_cc_preferences_partial_update_and_key_normalization`：同一路径不同写法（大小写/斜杠）落到同一 key；只改 model 保留 profile；profile 变化不自动清 model（清空由调用方传 `model=None`）；两项 None 删除；损坏文件拒绝写入。

- [ ] **Step 2: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_preferences -v`
Expected: FAIL（`validate_profile_name` / `ProfilePreferences` / `CCSwitchProjectPreferences` 不存在）。

- [ ] **Step 3: 实现 `session_preferences.py` 的新增部分**

`validate_profile_name` 用 `re.fullmatch` + 保留名正则；`ProfilePreferences` 继承 `_MapPreferences`（`load_error="profile 偏好文件无法读取或格式损坏，请先修复或移走该文件"`，`save_error="profile 偏好保存失败，请检查目录权限或磁盘空间"`，`record_error="会话 profile 记录无效"`，`_validate` 接受 `None`）。`CCSwitchProjectPreferences` 仿 `ProjectStars` 的校验/锁/原子写；`set` 返回新快照。

- [ ] **Step 4: 跑测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_session_preferences -v`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add -- session_preferences.py tests/test_session_preferences.py
git commit -m "feat: 会话 profile 与项目默认偏好存储" -- session_preferences.py tests/test_session_preferences.py
```

---

### Task 2: cc-switch 合并/校验/摘要/脱敏（纯逻辑）+ 内置模板

**Files:**
- Create: `cc_switch_templates/base.json`（内容 `{"env": {}}`）
- Create: `cc_switch_templates/profiles/glm.json`、`gpt.json`、`kimi.json`（从已安装 cc-switch 包复制内容：当前 `glm.json`=glm-5.4[1m]/glm-5.3/glm-5.3-flash + effortLevel high；`gpt.json`、`kimi.json` 照抄 `F:\nodejs\node_modules\cc-switch\profiles\`）
- Modify: `cc_switch.py`（重写上半部分；保留 `SwitchError`，删除 CLI/PowerShell/cmd 逻辑，暂时保留旧 `status/apply` 直到 Task 3 替换）
- Test: `tests/test_cc_switch.py`（重写）

**Interfaces:**
- Consumes: Task 1 的 `validate_profile_name`、`validate_model`。
- Produces（模块级函数，`cc_switch.py`）：
  - `UNSAFE_KEYS = frozenset({"__proto__", "prototype", "constructor"})`
  - `MANAGED_KEYS = frozenset({"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "API_TIMEOUT_MS", "CLAUDE_CODE_EFFORT_LEVEL"})`
  - `managed_key(key) -> bool`：`key in MANAGED_KEYS` 或 `re.fullmatch(r"ANTHROPIC_DEFAULT_[A-Z0-9_]+_MODEL(?:_NAME|_DESCRIPTION|_SUPPORTED_CAPABILITIES)?", key)`。
  - `endpoint(value) -> str`：校验 http(s) URL（无 userinfo/fragment/空白/NUL），返回去掉尾部 `/` 的值；非法抛 `ValueError`。
  - `validate_private(data) -> dict`：对象且 `ANTHROPIC_AUTH_TOKEN` 非空串无 `\r\n\0`，`ANTHROPIC_BASE_URL` 用 `endpoint` 校验；返回数据。
  - `validate_settings(data, source="") -> dict`：对象；`model` 若存在为非空字符串；`env` 若存在为对象且键非空无 `=`/NUL、值为不含 NUL 的字符串；错误信息不含配置内容。
  - `normalize_settings_env(data) -> dict`（读文件时用）：对 `env` 中非凭据/非 `UNSAFE_KEYS` 的 bool/有限数字值转字符串。
  - `deep_merge(base, override) -> dict`：仅对象递归，其他覆盖；遇 `UNSAFE_KEYS` 抛 `ValueError`。
  - `build_settings(base, profile, priv) -> dict`：按设计 4.1 实现（auth 默认取 priv，处理 base→profile 的 URL/TOKEN 同层规则与校验，`env` 以 auth 覆盖）。
  - `model_settings(merged, profile) -> dict`：按设计 4.1 生成 env 启动 patch。
  - `load_profile_bundle(profile_dir, name) -> tuple[dict, dict]`：`(merged, patch)`；校验 base.json/private.json/profile 文件存在且非符号链接/普通文件；JSON 解析错误抛 `SwitchError(500, "cc-switch 配置无法解析")` 类固定文案，不泄露内容。
  - `list_profiles(profile_dir) -> list[str]`：排序的合法 `.json` 普通非链接文件 stem。
  - `model_options_from_env(env) -> list[dict]`：复用现有 local 模型选项规则（Opus/Sonnet/Haiku/Fable、`X_MODEL` 优先于 `ANTHROPIC_DEFAULT_X_MODEL`、`validate_model` 过滤），输出 `[{"name": "Opus: x", "model": "x"}, ...]`。
  - `profile_summary(profile_dir, name) -> dict`：`{name, model_options, default_model, default_effort}`；`default_model` = patch 的 `model` 或 `env.ANTHROPIC_MODEL`（经 `validate_model`），`default_effort` = patch `effortLevel`（在 `EFFORT_LEVELS` 中才给）。
  - `safe_url(value) -> str`：`scheme://host[:port]` + 路径非 `/` 时 `"/…"`；非法返回 `"***"`。
  - `KEEP_SECRET = "__CC_SWITCH_KEEP__"`；`redact_settings_content(data) -> dict`：复制并替换 `env` 中键名匹配 `(?i)(TOKEN|KEY|SECRET|PASSWORD)` 或 `ANTHROPIC_BASE_URL` 的值为 `KEEP_SECRET`。
  - `restore_secret_placeholders(new, old_original) -> dict`：对 new 中值为 `KEEP_SECRET` 的 env 键，用 old_original 同名原值回填；旧文件没有该键抛 `SwitchError(400, "占位符没有可保留的原值")`；不修改入参。
- `CCSwitch.__init__(self, claude_dir, home=None)`：`self.home = Path(home or Path.home()).resolve()`，`self.config_dir = self.home / ".cc-switch"`，`self.profile_dir = self.config_dir / "profiles"`，`self.settings_path = self.home / ".claude" / "settings.json"`，`self.claude_dir = Path(claude_dir).expanduser().resolve()`；`operation(cwd)` 保留现有实现。

- [ ] **Step 1: 复制内置模板**

创建 `cc_switch_templates/base.json` 及 `profiles/{glm,gpt,kimi}.json`，内容与现装 cc-switch 一致（见 Files）。

- [ ] **Step 2: 写失败测试（`tests/test_cc_switch.py` 重写前半）**

覆盖（测试名即断言要点）：
- `test_validate_settings_and_private_rules`：非对象、空 model、非字符串 env 值、NUL、非法 URL 均报错且错误里不含输入 secret。
- `test_build_settings_merges_base_profile_private_and_rejects_cross_endpoint`：base 提供 env、profile 覆盖端点和 token；只换 URL 不给 TOKEN 报错；auth 覆盖 env；不安全键报错。
- `test_model_settings_keeps_managed_and_declared_keys_and_extras`：保留受管键、profile 声明的 `ENABLE_TOOL_SEARCH`、顶层 `effortLevel`/`model`，丢弃 base 未声明的普通 env。
- `test_load_profile_bundle_rejects_symlink_invalid_json_and_missing_private`：符号链接/profile 不存在/损坏 JSON 抛固定错误不含原文。
- `test_profile_summary_and_model_options_never_expose_secrets`：摘要含模型名与 effort，序列化后不含 token/URL/其他 env。
- `test_redact_and_restore_secret_placeholders`：脱敏后 token/URL/API_KEY 为 `KEEP_SECRET`，模型键保留；回填旧值；占位符无旧值报错。
- `test_validate_profile_name` 已在 Task 1 测过，不重复。

- [ ] **Step 3: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_cc_switch -v`
Expected: FAIL（新函数/新构造签名不存在）。

- [ ] **Step 4: 实现 `cc_switch.py` 纯逻辑部分**

仅实现上面 Interfaces 的函数与构造；旧 `status/apply/_command_argv/_binary/_log_failure` 暂留到 Task 3 删除（避免中间状态破坏现有调用）。

- [ ] **Step 5: 跑测试确认通过（旧测试允许失败，Task 3 重写）**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_cc_switch -v`
Expected: 新增测试 PASS（旧 CLI 测试若因构造变化失败可暂删，Task 3 补完整替换测试）。

- [ ] **Step 6: 提交**

```bash
git add -- cc_switch.py cc_switch_templates tests/test_cc_switch.py
git commit -m "feat: cc-switch profile 合并与摘要纯逻辑" -- cc_switch.py cc_switch_templates tests/test_cc_switch.py
```

---

### Task 3: cc-switch 文件操作、初始化、同步、global/local、脱敏编辑

**Files:**
- Modify: `cc_switch.py`（完成 `CCSwitch` 全部方法，删 CLI 逻辑）
- Test: `tests/test_cc_switch.py`

**Interfaces:**
- Consumes: Task 2 的函数与模板；`config.CLAUDE_DIR`；`home/.claude/settings.json`。
- Produces（`CCSwitch` 方法，全部异常用 `SwitchError(code, 固定中文)`）：
  - `env_available() -> tuple[bool, str | None]`；`status(cwd=None) -> dict`：
    - 无 cwd 与有 cwd 都含：`initialized`、`profiles`、`builtin_profiles`、`env_available`、`available`、`reason`、`token_set`、`base_url`（`safe_url` 或 None）、`global_view`（`{"scope","source_path","profile","model","base_url","token_set"}`，来源按 global→project settings.json→project local 逐层解析，`profile` 允许 `"(modified)"`/`"(mixed)"`/`"(unknown)"`）。
    - `available`：`self.claude_dir == (self.home / ".claude").resolve()` 且 initialized。
    - 有 cwd 时再加：`target_cwd`（resolve 后路径）、`target_path`、`revision`（sha256 或 `"absent"`）、`current_profile`（local `_ccSwitchProfile`）、`model_options`（只从 local 设置读，规则同 `model_options_from_env`）。
  - `profile_summary(name) -> dict`（Task 2 函数 + `builtin` 布尔经 manifest）。
  - `profile_edit(name) -> dict`：`{"name","content"（脱敏后 dict）,"revision"（文件原始字节 sha256）,"builtin"}`。
  - `profile_save(name, content, create=False, revision=None) -> dict`：`content` 为 dict 或 JSON 字符串；按 Task 2 规则解析/校验；更新时核对 revision（不符 `SwitchError(409, "配置已被外部修改，请刷新后重试")`）、回填占位符；创建时目标已存在报 400；写入后返回 `profile_edit` 结果。
  - `profile_delete(name) -> None`：不存在 404，内置（manifest 列表）400。
  - `base_get() -> dict`：`{content, revision}`（脱敏）；`base_save(content, revision=None) -> dict`：核对 revision、回填占位符、校验 `validate_settings` + `deep_merge` 安全检查、旧 base 备份到 backups、原子写，返回新 revision。
  - `init(token, base_url, confirm=False) -> list[str]`：校验 private（`base_url` 空/缺省按调用方传默认）；`private.json` 存在且 `not confirm` 抛 400；base 不存在写模板否则校验；`sync()`；替换旧 private 前备份；原子写 private 0600；返回 profile 名列表。
  - `sync() -> dict`：`{"synced": [受管名], "preserved": [冲突/修改保留名], "changed": [实际写入或更新文件的名字]}`；manifest 写 v2；旧数组/损坏 manifest 容错。
  - `apply_global(profile, confirm) -> dict`：`confirm` 必须为真（400）；`available` 检查；`load_profile_bundle`；移植 `applyProfile`：`clean_managed` 清理受管摘要、`retained` 保留用户改过的 env 键/顶层路径、`deepMerge(current, patch)`、写 `_ccSwitchProfile`/`_ccSwitchManaged`；旧 settings 备份到 `config_dir/backups`；原子写；更新 `state.json.activeProfile`；返回 `{**status(), "backed_up", "backup_path", "retained", "message"}`。
  - `apply_local(cwd, profile, revision, confirm) -> dict`：同 Task 3 设计 4.3（`_target` 符号链接检查、`_check_git_target` 移植：`git ls-files -z -- .claude/settings.local.json` 非空或 `git check-ignore` 非 0 → 固定拒绝；无 git 报错拒绝；备份、写、核对 `_ccSwitchProfile`，返回同 global 结构 + `target_cwd`/`target_path`/`revision`/`current_profile`）。
  - `load_env_settings(profile) -> dict`：`load_profile_bundle(...)[1]`；profile 不存在/未初始化抛 `SwitchError(400, "cc-switch profile 不存在或不可用：<name>")` 或 `SwitchError(400, "cc-switch 未初始化")`。
  - 内部辅助：`_read_json(file)`、`_write_json(file, data)`（同目录 temp 0600 + fsync + replace）、`_backup(file)`、`_with_lock()` contextmanager（线程锁 + `.write-lock` 目录，EEXIST 抛 `SwitchError(503, "配置繁忙...<lock path>")`）、`_digest_text`/`_snapshot`/`_parse_managed`/`_clean_managed`/`_build_managed` 按 cc-switch `merge.js` 移植（canonical JSON：数组递归、对象键排序；字符串用原文摘要）。
  - 删除 `_binary`、`_command_argv`、`_log_failure` 与 `subprocess` CLI 调用。

- [ ] **Step 1: 写失败测试**

在 `tests/test_cc_switch.py` 增加（用 `TemporaryDirectory` + 假 home/git 或真实临时 git 仓库，不触碰真实 `~/.cc-switch`）：
- `test_init_creates_base_private_templates_and_requires_confirm_on_replace`：首次 init 生成 base/private/profiles/manifest、private 0600（Unix）、第二次无 confirm 400、带 confirm 备份旧 private。
- `test_sync_preserves_modified_conflicts_and_retired_profiles`：修改内置 profile 后 sync 保留且移出 manifest；名字大小写冲突保留；同步返回 `changed`。
- `test_profile_create_edit_roundtrip_placeholder_revision_and_delete`：创建 → 含 token 的 profile 编辑读取脱敏 → 原样回存 token 不丢 → 改 token → revision 冲突 409 → 内置删除拒绝、自定义删除成功。
- `test_base_get_save_redacts_and_validates`：base 中 token 脱敏、占位符回填、损坏 JSON/非法值 400 且错误不含原文。
- `test_apply_global_cleans_managed_fields_and_preserves_user_edits`：首次写入 managed 摘要；第二次切换清除未改的旧受管字段、保留用户手动改过的键并出现在 `retained`、旧文件进 backups、state.activeProfile 更新。
- `test_apply_local_requires_git_ignore_and_revision_and_verifies_marker`：未初始化仓库（被跟踪/未被忽略）拒绝写入；已忽略仓库写入成功、备份、revision/confirm 校验；符号链接目标拒绝。
- `test_status_masks_secrets_and_available_respects_claude_config_dir`：status 响应序列化不含 token/URL 原值；自定义 `claude_dir` 时 `available=False`、reason 含 CLAUDE_CONFIG_DIR、`env_available` 仍按 initialized+profiles；未初始化 reason。
- `test_env_settings_missing_profile_and_uninitialized_errors`。

- [ ] **Step 2: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_cc_switch -v`
Expected: FAIL。

- [ ] **Step 3: 实现 Task 3 的 `CCSwitch` 方法并删旧 CLI 代码**

锁：所有 `~/.cc-switch` 读写用 `_with_lock()`；`operation(cwd)` 保留给 local 切换与启动串行。

- [ ] **Step 4: 跑测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_cc_switch -v`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add -- cc_switch.py tests/test_cc_switch.py
git commit -m "feat: cc-switch 初始化/同步/切换与脱敏编辑" -- cc_switch.py tests/test_cc_switch.py
```

---

### Task 4: 启动配置临时文件与解析辅助（`claude_sessions/cc_launch.py`）

**Files:**
- Create: `claude_sessions/cc_launch.py`
- Test: `tests/test_cc_launch.py`

**Interfaces:**
- Consumes: Task 2/3 的 `deep_merge`、`CCSwitch.load_env_settings`、`profile_default_model`/`profile_effort` 摘要、`config.CLAUDE_DIR`、`util._merge_hook_settings`、`util.safe_log`、`session_preferences` 的 `UNSET`、`validate_model`、`default_model`/`default_effort`。
- Produces:
  - `strip_settings_args(args: list[str]) -> tuple[list[str], list[str]]`：返回（去掉所有 `--settings value` / `--settings=value` 的副本，按出现顺序的 settings 值列表）。
  - `load_user_settings(values: list[str]) -> dict`：每个值若 `lstrip().startswith("{")` 直接 `json.loads`，否则当成文件路径读取 JSON；必须是 dict；后一个值深合并覆盖前一个（对象递归合并、数组/标量覆盖）；任何失败抛 `SwitchError(400, "无法读取 --claude-args 的 --settings 配置")`，不回显原文。
  - `build_profile_settings(patch: dict, user_settings: dict | None, hook_settings: dict | None = None) -> dict`：`deep_merge(patch, user_settings or {})`；若给 hook，用 `_merge_hook_settings` 合并（返回 None 时保留未加 hook 的结果并 `util.safe_log("[hosted] 已有 --settings 无法合并，跳过 AskUserQuestion hook 注册")`）。
  - `write_temp_settings(settings: dict) -> Path`：目录 `config.CLAUDE_DIR / "claude-sessions" / "cc-switch-env"`（0700），`tempfile.mkstemp(prefix=f"env-{os.getpid()}-", suffix=".json", dir=...)`、chmod 0600、写 JSON + fsync；路径登记到模块级 live 集合并注册 `atexit` 清理。
  - `remove_temp_settings(path: Path | None) -> None`：best-effort unlink 并从 live 集合移除。
  - `sweep_stale_settings(max_age_seconds=86400) -> int`：删除目录中 mtime 超过阈值的普通文件，返回删除数；目录不存在返回 0；异常吞掉。
  - `prepare_profile_launch(base_args: list[str], patch: dict, hook_settings: dict | None = None) -> tuple[list[str], Path]`：`cleaned, values = strip_settings_args(base_args)`，读用户 settings，组装、写临时文件，返回 `(cleaned, path)`；`deep_merge` 等校验错误转成 `SwitchError(400, "无法合并 --claude-args 的 --settings 配置")` 固定文案。
  - 解析辅助：
    - `effective_profile(mon, sid: str | None, cwd: str | None, override=UNSET) -> str | None`：`override` 非 UNSET 直接用；否则 `mon.profiles.get(sid)`（sid 非空）→ `mon.project_cc.get(project_root_cwd(mon, cwd))` 的 `profile` → None。
    - `project_root_cwd(mon, cwd: str) -> str`：`util.project_root(cwd)`，再对 `mon.project_map()` 里归一化匹配的祖先取项目根；无匹配用 `util.project_root(cwd)`；`cwd` 为空返回 `""`。
    - `effective_model(mon, sid: str | None, cwd: str | None) -> str | None`：`mon.preferences.get(sid)`（sid 非空）→ 项目默认 `model` → None。
    - `profile_patch(mon, profile: str | None) -> dict | None`：None 返回 None；否则 `mon.cc_switch.load_env_settings(profile)`（`SwitchError` 向上抛）。
    - `patch_default_model(patch: dict | None) -> str | None`：patch `model` 或 `env.ANTHROPIC_MODEL` 经 `validate_model`，非法忽略返回 None。
    - `patch_effort(patch: dict | None) -> str | None`：patch `effortLevel` 在 `EFFORT_LEVELS` 中才返回。
    - `launch_model(resolved: str | None, patch: dict | None, claude_args: list[str]) -> str | None`：`resolved` → `patch_default_model(patch)` → `default_model(claude_args)`。
    - `launch_effort(resolved: str | None, patch: dict | None, claude_args: list[str]) -> str | None`：`resolved` → `patch_effort(patch)` → `default_effort(claude_args)`。

- [ ] **Step 1: 写失败测试（`tests/test_cc_launch.py`，patch `config.CLAUDE_DIR` 到临时目录）**

- `test_strip_settings_args_removes_both_forms`：`["-p","--settings","a.json","--settings={\"x\":1}","--model","m"]` → 清理后 `["-p","--model","m"]`，values `["a.json","{\"x\":1}"]`。
- `test_load_user_settings_file_and_inline_merge_later_wins`：内联 JSON 覆盖文件键；不可读/非对象/坏 JSON 抛固定错误不含路径外原文。
- `test_build_profile_settings_user_overrides_profile_and_hook_preserved`：profile patch 的 `env` 与顶层 effort 保留，用户 settings 覆盖同名键，hook 合并进 `hooks.PreToolUse` 且不丢已有 hook；已有 monitor hook 幂等。
- `test_prepare_profile_launch_writes_0600_temp_and_cleanup_and_sweep`：返回 args 不含 `--settings`；文件内容正确、权限 0600（Unix）、remove 后不存在；`sweep_stale_settings(0)` 删除旧文件，新文件保留（用 mtime）。
- `test_resolution_helpers_precedence`：用 SimpleNamespace 假 mon（profiles/project_cc/preferences/cc_switch）验证 override > 会话 > 项目默认；`launch_model`/`launch_effort` 的 会话→profile→claude_args 顺序；`patch_default_model` 拒绝非法模型。

- [ ] **Step 2: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_cc_launch -v`
Expected: FAIL（模块不存在）。

- [ ] **Step 3: 实现 `claude_sessions/cc_launch.py`**

`project_root_cwd` 需大小写归一（`os.path.normcase(os.path.normpath(...))`）比较；`effective_profile` 的项目默认找不到记录返回 None；不吞 `SwitchError`（由调用方转成固定消息）。

- [ ] **Step 4: 跑测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_cc_launch -v`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add -- claude_sessions/cc_launch.py tests/test_cc_launch.py
git commit -m "feat: profile 启动临时 settings 与解析辅助" -- claude_sessions/cc_launch.py tests/test_cc_launch.py
```

---

### Task 5: Monitor 偏好接入与一次性/新会话启动

**Files:**
- Modify: `claude_sessions/core.py`
- Test: `tests/test_model_execution.py`

**Interfaces:**
- Consumes: Task 1 的 `ProfilePreferences`/`CCSwitchProjectPreferences`、Task 2–4 的 `cc_launch` 与 `SwitchError`。
- Produces（`Monitor`）：
  - `__init__` 新属性：`self.profiles = ProfilePreferences(config.CLAUDE_DIR/"claude-sessions"/"profile-preferences.json")`、`self.project_cc = CCSwitchProjectPreferences(config.CLAUDE_DIR/"claude-sessions"/"cc-switch-projects.json")`；启动时调用 `cc_launch.sweep_stale_settings()`（吞错）。
  - `send_message(..., model=UNSET, images=None, expected_hosted_id=UNSET)` 签名不变；`_send_message_locked` 解析生效模型（会话偏好或项目默认）并传入 hosted/队列；`remote_queues` 值改成 4 元组 `(job, text, model, profile)`，`profile` 在入队/启动时用 `cc_launch.effective_profile(self, sid, sess.cwd)` 解析并保存名字（不存 patch）；更新 `_run_job`、`session_jobs`/`cancel_job` 等所有解包点（`positions` 用 `item[0]`，托管 pending 仍 3 元组）。
  - `_run_job(self, sess, job, text, selected_model=None, profile=None)`：循环里每个 item 解包 4 元组；调 `cc_launch.profile_patch(self, profile)`（`SwitchError` → 固定失败 `job["error"]` 并跳过启动）；构建 cmd 时若 patch 非空用 `cc_launch.prepare_profile_launch(self.claude_args, patch)` 得到 `(clean_args, settings_path)`，`model_args(clean_args, launch_model)` 并追加 `["--settings", str(settings_path)]`；`_exec(job, cmd, cwd, text, settings_path=None)` 在 `finally` 删除临时文件（`FileNotFoundError`/超时/异常都删）；无 patch 时 cmd 构造完全同现在。
  - `new_session(cwd, text, model=UNSET, images=None, profile=UNSET)`：`profile` 字符串先 `validate_profile_name` 并确认存在（`cc_switch.list_profiles(profile_dir)`，不存在 400「所选 profile 不存在或不可用」）；`profile=None`/UNSET 表示跟随项目默认；传给 `_run_new_job(cwd, job, content, selected_model, key, explicit_profile, explicit_model)`；解析 launch profile/model（显式或无则项目默认），用 `cc_launch.prepare_profile_launch` 启动，成功后仅显式 profile/model 分别 `profiles.bind(sid, explicit_profile)` / `preferences.bind(sid, explicit_model)`（`bind` 失败记 `job["preference_error"]`，模式同现有 model）。
  - `host_session(cwd, resume_id, text, force=False, model=UNSET, approval=None, effort=UNSET, images=None, resume_source=None, profile=UNSET)`：本任务先加参数签名并把 profile 传给 `_host_session_locked`（实现细节由 Task 6 完成，若并行可先让 `_host_session_locked` 接受并忽略）。
  - `set_session_profile(self, sid, profile, model=UNSET) -> tuple[int, dict]` 与 `set_project_cc(self, cwd, profile=UNSET, model=UNSET) -> tuple[int, dict]` 的**签名与校验骨架**由 Task 6 实现（本任务可先不写，避免与 Task 6 重复；Task 5 只保证现有测试和一次性/新会话测试通过）。
  - `mark_affected_hosted(self, profiles=None, all_hosted=False) -> int` 由 Task 6 实现。

- [ ] **Step 1: 写失败测试（`tests/test_model_execution.py` 新增）**

沿用现有 setUp（fake_claude、临时 CLAUDE_DIR/项目）。新增：
- `test_one_shot_send_uses_project_default_profile_and_cleans_temp`：在 `mon.project_cc.set(cwd, profile="glm")` 并把临时 home/.cc-switch profiles 写好（或 patch `mon.cc_switch.load_env_settings` 返回 `{"env": {"ANTHROPIC_MODEL": "m-glm", "ANTHROPIC_AUTH_TOKEN": "s"}}`）；patch `subprocess.run` 记录 `cmd`/`env` 并读取 `--settings` 文件内容后返回成功 result；断言 cmd 只有一个 `--settings` 指向存在的临时文件、文件内容含 token；任务结束后 `not Path(settings_path).exists()`；`--model` 为 profile 默认 `m-glm`（覆盖 claude_args 的 --model）。
- `test_one_shot_send_timeout_or_failure_still_removes_temp_settings`：subprocess.run 抛 `TimeoutExpired`，断言临时文件被删且 job error 不含 token。
- `test_one_shot_send_missing_profile_fails_without_secret_and_no_fallback`：预喜好 profile 后删 profile 目录文件，断言 job failed 且 error 含「cc-switch profile 不存在或不可用」、subprocess 未被调用。
- `test_new_session_explicit_profile_binds_after_sid_but_project_default_does_not`：显式 profile 传 `/new` 后成功 result_session_id，断言 `mon.profiles.get(sid)` 绑定；`profile=None`（项目默认）不写入会话偏好。
- `test_remote_queue_cancel_and_jobs_still_work_with_profile_tuple`：有排队项时取消/队列投影（`remote_queues` 解包路径回归）。

- [ ] **Step 2: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_model_execution -v`
Expected: 新增测试 FAIL。

- [ ] **Step 3: 实现 `claude_sessions/core.py` 本任务部分**

注意 `_job_public` 已过滤 `_` 前缀键；不要把 patch 存进 job dict 或队列以外的地方；`remote_queues` 4 元组相关所有点（`_send_message_locked`、`_run_job`、`cancel_job`、`session_jobs`、`_job_summary` 调用）同步更新。

- [ ] **Step 4: 跑测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_model_execution -v`
Expected: PASS（未实现的 Task 6 测试尚未写）。

- [ ] **Step 5: 提交**

```bash
git add -- claude_sessions/core.py tests/test_model_execution.py
git commit -m "feat: 一次性与新会话按 profile 临时 settings 启动" -- claude_sessions/core.py tests/test_model_execution.py
```

---

### Task 6: Hosted env 启动、模型/effort 默认、配置切换失效

**Files:**
- Modify: `claude_sessions/hosted.py`
- Modify: `claude_sessions/core.py`
- Test: `tests/test_model_execution.py`（可同步扩展 `tests/fake_claude.py` 如需要）

**Interfaces:**
- Consumes: Task 4 `cc_launch`、Task 5 `Monitor`、Task 3 `CCSwitch`。
- Produces:
  - `Hosted.__init__(self, mon, cwd, resume_id=None, selected_model=None, approval=None, effort=None, resume_source=None, profile=None, selected_profile=None, profile_default_model=None, profile_effort=None, launch_model=None)`：
    - `self.profile`（生效 profile 名或 None）、`self.selected_profile`（显式会话覆盖，供 bind）、`self.profile_default_model`、`self.profile_effort`（合法档位或 None）、`self.launch_model`、`self.env_settings_path = None`。
    - `self.process_model = launch_model if launch_model is not None else (selected_model if selected_model is not None else default_model(mon.claude_args))`。
  - `Hosted.default_model(self) -> str | None`：`cc_launch.effective_model(self.mon, self.session_id, self.cwd)` → `self.profile_default_model` → `default_model(self.mon.claude_args)`；`Hosted.default_effort(self) -> str | None`：`self.effort` → `self.profile_effort` → `default_effort(self.mon.claude_args)`（注意 `self.effort` 仅存显式会话档位，None 表示跟随默认）。
  - `Hosted.start(self, first_text, profile_patch: dict | None = None)`：
    - 沿用现有 cmd 基础参数与 `--permission-mode` 逻辑。
    - `spawn_args = list(self.mon.claude_args)`；需要 hook 时构造 `hook_settings`。
    - `profile_patch is not None`：`spawn_args, settings_path = cc_launch.prepare_profile_launch(spawn_args, profile_patch, hook_settings)`；`cmd += ["--settings", str(settings_path)]`；`self.env_settings_path = settings_path`。否则保持现有 hook 合并逻辑（inline/合并/跳过）。
    - `cmd += effort_args(model_args(spawn_args, self.launch_model if self.launch_model is not None else self.selected_model), self.effort if self.effort is not None else self.profile_effort)`；`process_effort = self.effort if self.effort is not None else self.profile_effort`。
    - `Popen` 抛异常时清理 `env_settings_path` 并重新抛出。
  - `Hosted._cleanup_env_settings()`：删除并清空 `env_settings_path`；在 `_read_out` 进程退出收尾、`_shutdown_hosted` 遍历时、`start` 的 Popen 异常路径调用；`atexit` 由 cc_launch 兜底。
  - `Hosted._send_loop`：目标模型 `target = model if model is not None else (self.default_model() or default_model(self.mon.claude_args))`；其余逻辑不变。`_on_init` / `conversation_reset` 的 binder 列表加 `(self.mon.profiles, self.selected_profile)`。
  - `Hosted.set_effort(level)`：`self.effort = None` 时控制值取 `self.profile_effort`（有则 `apply_flag_settings({"effortLevel": profile_effort})`，否则 null）；保留显式档位行为与 `self.effort = level`。
  - `Hosted.info()` 增加 `"profile": self.profile`（若有测试严格比较再同步更新）。
  - `Monitor._host_session_locked(...)`：
    - 解析 `selected` 模型（现有）与显式 `profile`（`validate_profile_name` + 存在性；`UNSET`/None 不覆盖）。
    - 若 `resume_id` 且 `profile` 非 UNSET：按 `set_session_profile` 同规则保存（托管前 session 不能有活进程；可加内部参数跳过 busy 检查），profile 真正变化且 `model` 为 UNSET 时清空会话模型偏好。
    - `launch_profile = cc_launch.effective_profile(self, resume_id, cwd, override=显式 profile if 给 else UNSET)`；`patch = cc_launch.profile_patch(self, launch_profile)`（`SwitchError` → 对应 code 响应，不回显 secret）。
    - `effective_model = focused = cc_launch.effective_model(self, resume_id, cwd)`（若显式 model 更新了偏好，先保存偏好再读）；`launch_model = cc_launch.launch_model(effective_model, patch, self.claude_args)`；`profile_default_model = cc_launch.patch_default_model(patch)`；`profile_effort = cc_launch.patch_effort(patch)`。
    - 构造 `Hosted(..., profile=launch_profile, selected_profile=explicit_profile_or_None, profile_default_model=..., profile_effort=..., launch_model=launch_model)` 并 `h.start(text, profile_patch=patch)`。新会话显式 profile 在 `_on_init` bind；`selected_model` 保持显式会话模型（新会话 null 不 bind）。
  - `Monitor.set_session_profile(sid, profile, model=UNSET) -> tuple[int, dict]`：
    - 复用 `self._preference_target(sid)` 的会话存在/子代理只读/`starting_sids` 检查（错误码照其返回）；profile 非 None 时 `validate_profile_name` + 存在性（400「所选 profile 不存在或不可用」）；model 若给出且非 UNSET 用 `validate_model`；`self.profiles.error` / `self.preferences.error` 时返回 500 固定错误。
    - 存活托管 `h = self.hosted_by_sid.get(sid)`；`busy = bool(h and h.alive() and (h.current or h.pending or h.processing))` → 409「会话正在执行或排队，请完成后再切换配置」。
    - `old = self.profiles.get(sid)`；若 `profile != old`：`profiles.set(sid, profile)`（缺省先设 model 再设 profile，任一失败保持磁盘一致）；若 `model is UNSET` → `preferences.set(sid, None)`；若 `model is not UNSET` → `preferences.set(sid, model)`。若 profile 相同且 model 给出则只设 model。
    - 若 `profile != old` 且 h 存在（`h.status != "exited"`）→ `h.needs_rehost = True`；返回 200 `{selected_profile, effective_profile（cc_launch.effective_profile）, selected_model: preferences.get(sid), effective_model（cc_launch.effective_model）, needs_rehost: bool(h and h.needs_rehost)}`。
  - `Monitor.set_project_cc(cwd, profile=UNSET, model=UNSET) -> tuple[int, dict]`：
    - `known_project_cwd` 校验；合法项目根 `root = cc_launch.project_root_cwd(self, cwd)`；profile/model 校验同设计 7；`self.project_cc.error` 时返回 500 固定错误；旧值 `old = self.project_cc.get(root) or {"profile": None, "model": None}`。
    - 新值：`new_profile = old["profile"] if profile is UNSET else profile`；`profile_changed = new_profile != old["profile"]`；`new_model = old["model"] if model is UNSET else model`；若 `profile_changed and model is UNSET: new_model = None`。
    - 受影响 live hosted：cwd 归一到项目根等于 root 且 `h.selected_profile is None`（或与旧项目 profile 一致；以 `h.selected_profile is None` 为准）。`profile_changed` 且任一 `h.alive() and (h.current or h.pending or h.processing)` → 409「该目录有会话正在执行或排队，请完成后再切换默认配置」。
    - 保存 `project_cc.set(root, profile=new_profile, model=new_model)`；`profile_changed` 时对受影响 live hosted 置 `needs_rehost = True`；返回 200 `{project_profile: new_profile, project_model: new_model, affected_hosted: 标记数量}`。
  - `Monitor.mark_affected_hosted(self, profiles=None, all_hosted=False) -> int`：
    - 遍历 `list(self.hosted.values())`；条件：`all_hosted` → 全部；`profiles is None` → `h.profile is not None`；否则 `h.profile in profiles`；命中且 `h.status != "exited"` 置 `needs_rehost = True` 并计数返回。
  - `Hosted._enqueue`（`hosted.py:279`）与 `core.py:563` 的 needs_rehost 错误文案都改为「项目 cc-switch 配置已更改；请退出托管后重新托管以加载新配置」（现有测试如断言旧文案需同步）。

- [ ] **Step 1: 写失败测试**

在 `tests/test_model_execution.py` 新增（用 fake_claude 或 patch `Hosted._control`/`subprocess.Popen`；profile patch 可由 patch `mon.cc_switch.load_env_settings` 提供）：
- `test_hosted_start_with_profile_passes_single_settings_with_hook_and_cleans_on_exit`：断言 Popen cmd 只含一个 `--settings` 且指向存在文件；文件含 profile env + hook；进程退出/`_cleanup_env_settings` 后文件删除。
- `test_hosted_start_merges_user_settings_arg_and_strips_it`：`mon.claude_args=["--settings", '{"env":{"X":"user"}}', "--model", "arg"]` + profile patch；cmd 无用户内联 `--settings`，临时文件里 X=user 且 profile 其他键保留，--model 为 profile 默认（覆盖 arg）。
- `test_hosted_model_and_effort_default_follow_project_then_profile_then_args`：验证 `Hosted.default_model()`/`default_effort()` 与 spawn 的 `--effort`；`set_effort("default")` 在有 profile_effort 时控制发 profile 档位。
- `test_hosted_send_switches_to_new_project_default_model_without_rehost`：运行中改项目默认 model，再发 model=None 消息，断言 `set_model` 收到新模型且未设 needs_rehost。
- `test_set_session_profile_busy_409_idle_marks_rehost_and_clears_model`：存活托管忙时 409 且偏好未变；空闲时保存 profile、清会话模型、置 needs_rehost；模型被显式给出则保存。
- `test_set_project_profile_resets_model_and_marks_dependent_hosted`：项目默认 profile 变化清空项目 model；会话有 profile 覆盖的托管不标；无覆盖的标 needs_rehost；忙碌返回 409 且不保存。
- `test_mark_affected_hosted_rules`：`profiles=None` 只影响有 profile 的托管；`all_hosted=True` 影响全部；指定集合只影响匹配。
- `test_hosted_new_session_explicit_profile_binds_after_init`：`/hosted` 新建带显式 profile → Hosted.selected_profile 在 `_on_init` 后 bind 到 `mon.profiles`；项目默认不 bind。

- [ ] **Step 2: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_model_execution -v`
Expected: 新增测试 FAIL。

- [ ] **Step 3: 实现 `claude_sessions/hosted.py` 与 `claude_sessions/core.py` 本任务部分**

注意 `Hosted.start` 已有 hook `--settings` 分支保持给无 profile 场景使用；`_on_init` 与 `conversation_reset` 的 bind 循环加入 `(self.mon.profiles, self.selected_profile)`。

- [ ] **Step 4: 跑测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_model_execution -v`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add -- claude_sessions/hosted.py claude_sessions/core.py tests/test_model_execution.py tests/fake_claude.py
git commit -m "feat: 托管进程按 profile 启动与配置切换失效" -- claude_sessions/hosted.py claude_sessions/core.py tests/test_model_execution.py tests/fake_claude.py
```

---

### Task 7: HTTP 管理接口与投影

**Files:**
- Modify: `claude_sessions/config.py`（加 `CC_SWITCH_BODY_LIMIT = 256 * 1024`）
- Modify: `claude_sessions/http_api.py`
- Test: `tests/test_management_api.py`
- Test: `tests/test_api_projection.py`

**Interfaces:**
- Consumes: Task 1–6 的 `Monitor` 方法与 `CCSwitch` 方法、`cc_launch`。
- Produces（HTTP 路由，全部写接口走现有 `_safe_write_origin`/`_safe_json_write`；cc-switch 请求体用 `self._read_body(config.CC_SWITCH_BODY_LIMIT)`）：
  - `GET /` 页面路由集合加入 `"/profiles"`（回 SPA 模板）。
  - `GET /cc-switch`：有 `cwd` 时保留 `known_project_cwd` 校验（未知 400）；返回 `mon.cc_switch.status(cwd or None)` + `default_model=default_cli_model(mon.claude_args)`、`default_effort=default_cli_effort(mon.claude_args)`（保留现有字段，供旧前端回退）、`project_profile`、`project_model`（项目根经 `cc_launch.project_root_cwd(mon, cwd)` 查 `mon.project_cc.get`）、`project_default_model`（项目 model → 项目 profile 默认模型 → claude_args）、`project_default_effort`（项目 profile 的 effortLevel → claude_args effort）。无 cwd 只返回全局 status + claude_args defaults + 空项目字段（`project_profile/project_model/project_default_model/project_default_effort` 为 None）。响应 `no-store`。`SwitchError` 映射 `(e.code, {"error": e.message})`。
  - `GET /cc-switch/profile?name=` → `mon.cc_switch.profile_summary(name)`。
  - `GET /cc-switch/profile/edit?name=` → `mon.cc_switch.profile_edit(name)`。
  - `GET /cc-switch/base` → `mon.cc_switch.base_get()`。
  - `POST /cc-switch/init`：body dict；`token` 必须非空字符串；`base_url` 缺省/空串用 `"https://api.anthropic.com"`；`confirm = body.get("confirm") is True`；调用 `mon.cc_switch.init(token, base_url, confirm)`；`affected = mon.mark_affected_hosted(None)`；返回 `{**status, "affected_hosted": affected}`。
  - `POST /cc-switch/sync`：`result = mon.cc_switch.sync()`；`affected = mon.mark_affected_hosted(set(result.get("changed") or ()))`；返回 `{**result, "affected_hosted": affected, ...status}`。
  - `POST /cc-switch/profiles`：body `{name, content}`（`content` 为 JSON 文本字符串）；`mon.cc_switch.profile_save(name, content, create=True)`；返回 201/200 `{**mon.cc_switch.profile_edit(name)}`。
  - `POST /cc-switch/profiles/update`：body `{name, content, revision}`；`mon.cc_switch.profile_save(name, content, create=False, revision=revision)`；`affected = mon.mark_affected_hosted({name})`；返回 `{**mon.cc_switch.profile_edit(name), "affected_hosted": affected}`。
  - `DELETE /cc-switch/profiles/<name>`：`mon.cc_switch.profile_delete(name)`；`affected = mon.mark_affected_hosted({name})`；返回 `{ok: True, affected_hosted: affected}`。
  - `POST /cc-switch/base`：body `{content, revision}`；`mon.cc_switch.base_save(content, revision)`；`affected = mon.mark_affected_hosted(None)`；返回 `{**result, "affected_hosted": affected}`。
  - `POST /cc-switch/global`：body `{profile, confirm}`；`result = mon.cc_switch.apply_global(profile, confirm=body.get("confirm") is True)`；`affected = mon.mark_affected_hosted(all_hosted=True)`；返回 `{**result, "affected_hosted": affected}`。
  - `POST /cc-switch/local`：保留 busy 检查（同目录有 busy/新会话/hosted 执行中返回 409）；调用 `mon.cc_switch.apply_local(cwd, profile, body.get("revision"), confirm=body.get("confirm") is True)`；成功标记目标目录 hosted `needs_rehost`（保留现有循环）。
  - `POST /cc-switch/project`：body dict；`cwd = body.get("cwd")`；`code, resp = mon.set_project_cc(cwd, profile=body.get("profile", UNSET), model=body.get("model", UNSET))`；返回 `(resp, code)`。
  - `POST /sessions/<id>/profile`：`parts len==3, parts[2]=="profile"`；body dict 且必须含 `profile` 键（字符串或 None），可选 `model` 键；`code, resp = mon.set_session_profile(parts[1], body["profile"], body.get("model", UNSET))`；返回 `(resp, code)`。
  - 详情/列表投影：
    - 新 helper `cc_projection(mon, sid, cwd) -> dict` 返回 `selected_profile`、`effective_profile`、`effective_profile_missing`（profile 名存在但 `profile_summary` 失败）、`project_profile`、`project_model`、`profile_default_model`、`profile_effort`；`GET /sessions` 列表项（含 `unique_sessions` 与 SSE snapshot 的会话列表）加 `selected_profile/effective_profile/effective_profile_missing/project_profile/project_model` 五个字段；`GET /sessions/<id>` 与单会话 SSE 快照 detail 加全部字段（含 `profile_default_model`/`profile_effort`）。
    - `active_model(mon, sid, fallback=None, cwd=None)`：`h.process_model`（alive）→ 会话模型偏好 → 项目默认模型 → 生效 profile 默认模型 → `fallback`；调用点传入 cwd。
    - `default_model_value(mon, sid, detail)`：有会话模型覆盖返回 None（保持现有）；否则项目默认模型 → 生效 profile 默认模型 → 现有 hosted applied/init → claude_args → detail.model。
    - `default_effort_value(mon, sid)`：有会话档位覆盖按现有回退（仍返回 claude_args 默认）；否则 profile effortLevel（有效）→ 现有 hosted applied known → claude_args --effort → (None, False)。
  - `GET /cc-switch` 的旧测试断言更新为新字段契约（不再有 CLI `installed` 概念，`available`/`reason` 按设计 4.3）。

- [ ] **Step 1: 写失败测试**

在 `tests/test_management_api.py` 新增（沿用现有 HTTP 请求 helper 与临时 home/profiles；`self.mon.cc_switch` 换成指向临时目录的 `CCSwitch`）：
- `test_cc_switch_status_requires_known_cwd_when_given_and_allows_global_without_cwd`。
- `test_cc_switch_init_sync_profile_crud_base_and_global_endpoints`：走完整流程，断言响应不含 secret 原文、profile 编辑脱敏/占位符回存、revision 冲突 409、删除内置 400、sync changed/affected_hosted、global 写 settings 并备份。
- `test_cc_switch_project_default_and_session_profile_endpoints_validation`：未知 cwd 400、非法 profile 400、profile 缺失时启动校验、`POST /sessions/<id>/profile` 子代理 400、非法 JSON/缺键 400、body 超限 400/413（按 `_read_body` 行为）。
- `test_cc_switch_projection_and_default_values`：详情/列表含新字段；项目默认/model+profile 生效后 `default_model/default_effort/active_model` 顺序正确（含 profile missing 标记）。
- `test_management_actions_mark_affected_hosted`：用假 hosted 对象验证 init/base/sync/profile update/delete/global 返回正确的 `affected_hosted` 并置 needs_rehost。
- `test_profiles_page_route_returns_spa`。
在 `tests/test_api_projection.py` 更新/新增 `default_model_value`/`default_effort_value` 的 profile/project 层顺序断言。

- [ ] **Step 2: 跑测试确认失败**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_management_api tests.test_api_projection -v`
Expected: 新增测试 FAIL。

- [ ] **Step 3: 实现 `http_api.py`（及 `config.py` 常量）**

所有新增 handler 沿用现有 `_json(...)`；不要在响应/log/异常里回显请求体、profile 文件或 settings 原文。

- [ ] **Step 4: 跑测试确认通过**

Run: `PYTHONPATH=. uv run python -m unittest tests.test_management_api tests.test_api_projection -v`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add -- claude_sessions/http_api.py claude_sessions/config.py tests/test_management_api.py tests/test_api_projection.py
git commit -m "feat: cc-switch 管理接口与配置投影" -- claude_sessions/http_api.py claude_sessions/config.py tests/test_management_api.py tests/test_api_projection.py
```

---

### Task 8: 前端管理页、列表页项目默认与 composer 配置下拉

**Files:**
- Modify: `templates/index.html`
- Test: `tests/test_frontend_controls.js`

**Interfaces:**
- Consumes: Task 7 的 HTTP 契约与响应字段；前端现有 `fetchT`、`navigate`、`parseRoute`、`routePath`、`renderMain`、`composerHtml`/`bindModel`/`loadModelOptions`/`updateModelOptions`、`ccHtml`/`loadCc`/`renderCc`/`applyCc`、`flashSendSt`、`modelDrafts` 等。
- Produces（DOM id 与函数，供测试断言）：
  - 路由：`parseRoute("/profiles") -> {profiles: true, project: null, session: null, new: false}`；`routePath({profiles:true}) -> "/profiles"`；header 新按钮 `id="profbtn"`（文案含「配置」）在 `renderMain` 顶部按钮绑定 `navigate({profiles:true, project:null, session:null, new:false})`；CSS 在 `body.insession` 隐藏 `#profbtn`（与 `#usagebtn` 同规则）；窄屏不挤坏 header。
  - 管理页 `renderProfiles()`：在 `#main` 渲染：
    - `#profstate` 状态区：未初始化显示表单 `#cctoken`（type=password）、`#ccurl`（默认 `https://api.anthropic.com`）、`#ccinit` 提交按钮；已初始化显示 token 状态（`已设置`/`未设置`）、掩码 base URL、「修改凭据」按钮 `#cceditcred` 展开同一表单（提交带 `confirm:true`，`window.confirm` 二次确认）。
    - `#ccglobal` 全局状态区（`global_view` 字段），`#ccsync` 同步内置按钮，显示 `synced/preserved/affected_hosted` 提示。
    - `#ccbase` 折叠 JSON 编辑 textarea + `#ccbasesave`（带 revision），占位符说明「`__CC_SWITCH_KEEP__` 表示保留原值」。
    - `#ccprofiles` 列表：每行名称、内置/自定义标签、默认模型/effort、按钮 `编辑`（`data-cc-edit`）、`设为全局`（`data-cc-global`，confirm）、`删除`（`data-cc-delete`，自定义可用/内置 disabled）；`#ccnewprofile` 新建按钮/表单（名称 `#ccpname` + JSON textarea + 保存）。
    - 进入视图调 `GET /cc-switch`（无 cwd）加载状态；各操作成功后刷新；错误写内联状态区（不 innerHTML 未转义内容）。
  - 会话列表页面板 `ccHtml`/`loadCc`/`renderCc`/`applyCc`：标题改为「cc-switch 配置」；未初始化显示提示 + 「打开配置管理」按钮；初始化后：
    - env 区：最终调整移除（项目页不提供 env 项目默认设置，env 只在新建会话/会话页 composer 配置下拉选择；`POST /cc-switch/project` 后端保留兼容）。原实现为 `#ccenvprofile`、`#ccenvmodel`、`#ccenvmodelcustom`、`#ccenvsave`、`#ccenvclear`、`GET /cc-switch/profile?name=` 与 `POST /cc-switch/project`。
    - local 区保留：`#ccprofile` 下拉、`#ccapply` 应用 local（现有 confirm 文案与 `/cc-switch/local` 请求契约不变）、显示 `retained` 提示。
    - `打开配置管理` 按钮 `navigate` 到 `/profiles`。
  - composer（会话页 + 新建页）：
    - `modelControlsHtml()` 增加配置下拉 `#profilesel`（无 profiles/未初始化时 `hidden`/禁用）；选项 value `"default"`（标签 `项目默认（<profile 名或 未设置>）`）和 `profile:<name>`。
    - `bindProfile(key, selectedProfile)`、`saveProfile(key)`、`loadProfileOptions` 等：已有会话 onchange `POST /sessions/<id>/profile` `{profile: name|null}`，防并发串行/保存中/失败回滚并 `updateModelSt` 或状态提示；成功后清空模型草稿覆盖回「默认」、按新生效 profile 重载模型选项。新建页只更新草稿 `随首次发送提交`；`/new`、`/hosted` body 增加 `profile`（default → `null`）。
    - `loadModelOptions(key, cwd)` 改用 `/cc-switch?cwd=` 的 `profiles/project_profile/project_model/project_default_model/project_default_effort` 更新配置下拉与默认标签（新建页默认标签用 `project_default_model`/`project_default_effort`，缺失时回退 `default_model`/`default_effort`；已有会话以详情 `default_model`/`default_effort` 为准）；有生效 profile 时取 `/cc-switch/profile?name=` 的 `model_options`（按 profile 缓存）替代 local `model_options`，无 profile 仍用响应 `model_options`。
    - 详情 `applySessionDetail`：更新 `selected_profile/effective_profile/project_profile/project_model/profile_default_model/effective_profile_missing`；切换 `effective_profile` 时重置/刷新模型选项与默认标签，但不覆盖用户已 `touched` 的模型/配置草稿；profile 缺失时状态提示。
  - 所有新增模板字符串不得出现 `{{`；用 `esc()` 转义外部/服务端文本；Jinja 渲染检查。

- [ ] **Step 1: 写失败测试（`tests/test_frontend_controls.js`）**

更新现有 mock 响应（`/cc-switch?cwd=` 响应补 `profiles: []` 等可缺省字段保持旧测试通过），并新增：
- `test_profiles_route_and_management_page_init_profile_crud_and_global`：`/profiles` 路由渲染；未初始化表单提交 POST `/cc-switch/init`；初始化后渲染 profile 列表，编辑读取 `/cc-switch/profile/edit`、保存 `/cc-switch/profiles/update` 带 revision、新建 `/cc-switch/profiles`、删除 `/cc-switch/profiles/<name>`、设为全局 `/cc-switch/global` 带 confirm；响应/请求字段符合契约。
- `test_list_panel_keeps_local_apply_only`：列表页面板不渲染 env 项目默认区、不请求 `/cc-switch/project` 或 `/cc-switch/profile`；local apply 仍发 `/cc-switch/local` 契约字段。（原 `test_list_panel_env_default_saves_profile_and_model_and_keeps_local_apply` 随 env 项目默认面板移除而调整。）
- `test_composer_profile_select_switches_model_options_and_saves_session_override`：已有会话选 profile → POST `/sessions/id/profile`，模型选项换成该 profile 的；失败回滚并显示错误；新建页选 profile 随 `/hosted`/`/new` body 发送并重置不匹配模型草稿。
- `test_detail_profile_change_refreshes_defaults_without_overwriting_touched_model`：轮询详情 `effective_profile` 变化刷新选项/默认标签，`touched` 草稿不被覆盖。

- [ ] **Step 2: 跑测试确认失败**

Run: `node --test tests/test_frontend_controls.js`
Expected: 新增测试 FAIL。

- [ ] **Step 3: 实现 `templates/index.html`**

按现有样式（`.info-panel`、`.back`、`.ctl`、`.mut`、`details.fold`）补 CSS；管理页请求复用 `fetchT` 并做 `r.ok`/`j.error` 检查；所有外部文本 `esc()`。改完用真实模板渲染检查一次（避免 Jinja `{{` 冲突）。

- [ ] **Step 4: 跑前端测试**

Run: `node --test tests/test_frontend_controls.js`
Expected: PASS。

- [ ] **Step 5: 提交**

```bash
git add -- templates/index.html tests/test_frontend_controls.js
git commit -m "feat: cc-switch 管理页与配置模型选择器" -- templates/index.html tests/test_frontend_controls.js
```

---

### Task 9: 文档、全量集中测试与计划回写

**Files:**
- Modify: `CLAUDE.md`（cc-switch 集成、数据流/关键设计决策、模块列表：`cc_switch.py` 重写、`claude_sessions/cc_launch.py`、`cc_switch_templates/`）
- Modify: `claude_sessions/app.py`（接口/用法文档补充 `/profiles`、`/cc-switch/*`、`/sessions/<id>/profile`、`/cc-switch/project` 与 env/profile 说明）
- Modify: `README.md`、`README.zh-CN.md`（cc-switch 集成行）
- Modify: `docs/superpowers/plans/2026-12-21-cc-switch-merge.md`（末尾追加「实施说明」：偏差、修复与测试记录）
- 不新增代码文件；只做文档与集中验证。

**Interfaces:**
- Consumes: Task 1–8 的全部实现。
- Produces: 文档与一致的最终测试结果。

- [ ] **Step 1: 更新文档**

`CLAUDE.md` 写清：cc-switch 数据目录仍在 `~/.cc-switch`、Python 实现不再依赖 CLI；env 启动临时 `--settings` 与清理；项目默认/会话覆盖/模型与 effort 解析优先级；管理页 `/profiles`；编辑凭据只写不读与占位符；改动配置对托管 needs_rehost 的规则；安全边界（`~/.cc-switch` 文件预览拒绝保留）。`app.py` 文档和两个 README 同步。

- [ ] **Step 2: 全量测试**

Run:
```bash
PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/test_frontend_controls.js
```
Expected: 全部 PASS；若失败集中修复后重跑。

- [ ] **Step 3: 隔离配置目录冒烟（可选但推荐）**

按既有隔离配置目录做法，用临时 `CLAUDE_CONFIG_DIR`/home 指向临时 `~/.cc-switch` 数据，启动 `monitor.py`，打开 `/profiles` 与项目列表页确认初始化/切换/选择不报错且临时 settings 不残留；不调用真实模型可只做 init/profile 保存与页面渲染检查。

- [ ] **Step 4: 对照最终代码回写计划**

把实施中的偏差、测试调整和集中验证结果写进本文件末尾「实施说明」。

- [ ] **Step 5: 提交**

```bash
git add -- CLAUDE.md claude_sessions/app.py README.md README.zh-CN.md docs/superpowers/plans/2026-12-21-cc-switch-merge.md docs/superpowers/specs/2026-12-21-cc-switch-merge-design.md
git commit -m "docs: cc-switch 并入说明与计划回写" -- CLAUDE.md claude_sessions/app.py README.md README.zh-CN.md docs/superpowers/plans/2026-12-21-cc-switch-merge.md docs/superpowers/specs/2026-12-21-cc-switch-merge-design.md
```

## 实施说明（2026-12-21，执行后回写）

### 实施偏差与调整

- Task 3：`load_profile_bundle` 兼容传入 `~/.cc-switch` 配置目录或 `profiles` 子目录；`sync().preserved`
  只列冲突/被用户修改的内置 profile（退役/多余 profile 保留在盘上但不计入）；`apply_local` 的 Git
  保护按 cc-switch 语义在没有祖先 `.git` 时跳过，存在仓库时被跟踪/未忽略/git 不可用一律拒绝；
  `profile_save`/`base_save` 更新时缺 revision 视为不匹配返回 409；`safe_url` 丢弃 userinfo/query/
  fragment 对齐 `new URL().origin`；`init` 缺省 base_url 兜底官方地址；自定义 `CLAUDE_CONFIG_DIR`
  且未初始化时 reason 合并两类说明。Git 保护测试用临时 `HOME/USERPROFILE/GIT_CONFIG_GLOBAL/
  GIT_CONFIG_NOSYSTEM` 隔离本机全局忽略规则。
- Task 6：新会话启动模型优先显式 `model` 再回落到 `effective_model`；恢复已有会话且未传 profile 时
  把已保存的会话 profile 覆盖传给 `Hosted.selected_profile`（避免项目默认切换误标该会话的托管）；
  无 profile patch 时沿用旧调用形态 `Hosted.start(text)` / `_exec(...)` 以兼容测试替身；`_run_job`
  兼容旧 3 元组队列测试数据；更新现有 `test_clear_hosted_override_restores_service_model` 使其符合
  新的“会话 > 项目 > profile > 参数”模型优先级。
- Task 7：按设计 5.2 给 `POST /new`、`POST /hosted` 透传 `profile`，并在带 `resume_id` 的 `/hosted`
  202 回包补 `selected_profile`/`effective_profile`；`POST /cc-switch/profiles` 创建返回 201；
  cc-switch 路由（含错误响应）统一 `Cache-Control: no-store`。
- 后续（2026-12-23）：列表页「env 项目默认」区按用户要求移除，只保留 local 持久配置；会话页配置下拉
  在托管中禁用（先退出托管再切换）。新增 `cc_switch_cli.py` 命令模式（`cc-switch` console script 与
  `monitor.py cc-switch`），直接复用 `CCSwitch`/`cc_launch`/`util`，补齐 `init`/`sync`/`list`/`status`/
  `use`/`local`/`env`/`add`/`edit`/`remove` 与 `--apply-template`，并新增仅回环的
  `POST /cc-switch/invalidate` 与 `Monitor.mark_hosted_for_cwd` 公用标记逻辑；`status` 视图增加
  `anthropic_model`、CLI `env`/`local` 提示可能继承的下层键。
- Task 8：管理页编辑框/新建表单 id 使用 `#ccpedit`、`#ccpcontent`；初始化后自动加载一次 base.json；
  同步提示展示 `synced/preserved/changed/affected_hosted`；窄屏限制 `#profilesel` 宽度避免模型行溢出。

### 集中验证记录

- `PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py'`：858 tests OK。
  首次全量运行时 `test_scan_cache.ScanCacheTests.test_subagent_cwd_drift_is_anchored` 的 Windows
  `TemporaryDirectory` 清理偶发 `WinError 32`（单测单独运行与二次全量均通过，非本次逻辑改动）。
- `node --test tests/test_frontend_controls.js`：286 tests 全部 PASS。
- `templates/index.html` Jinja 实际渲染通过（仅保留原有一处 Jinja 表达式）。
- 用本机现有 `~/.cc-switch` 的 7 个 profile 做只读对照：Python 生成的 env patch 与已安装
  cc-switch CLI `env --print` 的键集合、非凭据模型/effort 值一致（CLI 对非受管键脱敏所以值不同属预期）。

### 审查后修复（2026-12-21）

- `load_profile_bundle` 目录身份判断改为检查 `profiles` 子目录，内部调用统一传 `config_dir`，修复 profile 名为
  `base`/`private` 时破坏所有 profile 加载的问题。
- `CCSwitch.profile_summary` 增加基于 base/private/profile/manifest 文件状态（size/mtime_ns/ino）的缓存并在
  `profile_save`/`profile_delete`/`base_save`/`init`/`sync` 后清空；`http_api` 投影循环与 `core` 解析改用
  请求级 `roots`（`cc_launch.normalized_project_map`）和锁内的 `Monitor.project_root_for`/`project_roots`，
  `Monitor.project_map` 改为按路径前缀查表，避免每会话重算与无锁读取。
- `status` 增加 `private_exists`；前端对「已有 private 但未完成初始化」进入替换确认流程（`confirm: true`），
  修改凭据时 Base URL 留空表示保持原地址（`keep_base_url: true`；`init(..., preserve_base_url=True)`），
  避免静默重置为官方地址。
- 会话页生效 profile 缺失时不再禁用配置下拉，仍可切回项目默认或其他 profile；补 `#profilewrap[hidden]`
  的 CSS 规则；新建页切换 profile 后默认模型/effort 标签跟随 profile 摘要刷新。
- `profile_delete` 在 manifest 缺失时拒绝删除（与 cc-switch 一致）；读写/删除路径检查直接父目录不是符号链接。
- `available` 要求存在可用 profile；`launch_model` 在无解析结果/profile 默认模型时返回 `None`，保留
  `--claude-args` 原有参数不做二次校验。
- 新增/更新回归测试：profile 名 `base`/`private`、摘要缓存失效、半初始化与保持 URL、缺失 manifest 删除、
  父目录符号链接、缺失 profile 下拉可操作、新建页默认标签、HTTP 半初始化保持 URL；项目根 `roots` 匹配。
  验证：Python 865 tests OK；前端 `node --test tests/test_frontend_controls.js` 287 tests 全 PASS。