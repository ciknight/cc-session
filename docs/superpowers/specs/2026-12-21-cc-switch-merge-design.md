# cc-switch 完整并入看板（env 启动 + 配置管理界面）设计

日期：2026-12-21
状态：已实施（见对应计划文档的实施说明）

## 1. 目标与为什么要做

现在的 cc-switch 接入只支持 `local`：会话列表页选 profile 后调外部 `cc-switch local <profile>`
覆盖项目的 `.claude/settings.local.json`，模型下拉再从这份 local 文件读 `*_MODEL`（`cc_switch.py:187`、
`templates/index.html:1536`）。用户需要：

1. 支持 cc-switch 的 `env` 语义：在会话列表页和会话页直接选配置（profile）和模型，启动 claude 时
   通过临时 `--settings` 文件注入 profile，**不写项目 local 文件**。
2. 把 cc-switch 的功能**完全并入本看板**（初始化、凭据、profile 增删改、base 模板、内置同步、
   全局 `use`、项目 `local`、env、状态），以后不再维护/依赖外部 `cc-switch` CLI。
3. 所有操作有网页入口，包括首次初始化凭据。

**成功标准**：不安装 `cc-switch`（Node）也能完成上述全部操作；已有 `~/.cc-switch` 的
base/private/profiles/manifest/backups 原样可用；会话列表页设项目默认 profile+模型，会话页可逐会话
覆盖，新会话/一次性消息/托管/续跑都按解析出的配置启动且不修改项目文件；凭据不回显到浏览器或日志。

## 2. 非目标

- 不做凭据撤销/轮换，变更凭据不会让已启动进程生效（需重托/重启）。
- 不给终端里手动运行的 claude 进程自动套用看板选择（只有看板启动的 claude 用 env 注入）。
- 不处理旧版 cc-switch SQLite（`secret_rules.load_known_values` 的可选凭据源），只接管
  `~/.cc-switch` 目录里的 JSON profile 体系。
- 不引入 Node/PowerShell 子进程或外部编辑器（`cc-switch edit` 的编辑器调用改成网页编辑；后续命令模式例外：
  CLI `edit`/`add` 按用户显式调用打开 `$VISUAL`/`$EDITOR`）。

## 3. 关键决策（已与用户确认/本设计采纳）

- **实现方式：方案 A**——用 Python 按 cc-switch 的规则合并 `base.json + profiles/<name>.json + private.json`，
  启动 claude 时写临时 settings 文件并用 `--settings <临时文件>` 注入；不调用 `cc-switch` CLI。
  （方案 B 包一层 CLI 会多进程、难清理、与 hook 的 `--settings` 冲突；方案 C 用进程环境变量会被
  Claude Code 的 settings `env` 覆盖，均已排除。）
- **数据目录沿用 `~/.cc-switch/` 与原格式**：`base.json`、`private.json`、`profiles/<name>.json`、
  `state.json`、`profiles.manifest.json`、`backups/`、`.write-lock`。现有 profile 无需迁移，
  外部 cc-switch 若还在也读写同一份文件（格式/锁/manifest 保持兼容）。配置目录固定取
  `Path.home() / ".cc-switch"`，不随 `CLAUDE_CONFIG_DIR` 改变。
- **范围**：项目级默认（会话列表页）+ 会话级覆盖（会话页/新建页 composer）+ 独立配置管理页
  （初始化/凭据/profile/base/全局/local/状态）。
- **模型解析**：会话覆盖 → 项目默认 → 生效 profile 的默认模型（patch 的 `model` 或
  `ANTHROPIC_MODEL`）→ `--claude-args` 的 `--model` → 不传 `--model`。前三种来源会通过 `--model`
  显式传给 claude（`model_args` 会剥掉 `--claude-args` 里的同名参数），确保 profile 的默认模型
  不被静态 `--claude-args --model` 压过。
- **思考档位解析**：会话思考覆盖 → 生效 profile 的 `effortLevel` → `--claude-args` 的 `--effort`。
  profile 的 `effortLevel` 生效时同样覆盖静态 `--effort`（托管 spawn 传对应 `--effort`/控制切回）。
- **切换配置时重置模型覆盖**：会话级或项目级的 profile 真正变化时，同一层保存的模型覆盖默认清空为
  null（跟随新 profile 的默认模型）；请求同时显式带了 `model` 时按所给值保存。界面切换配置下拉后
  模型选择回到「默认」，需要的话再单独选模型。
- **优先级**：profile 注入走 flagSettings（`--settings`），已实测高于项目 local 设置；
  profile 没写到的键仍可能从下层 settings 继承（与 `cc-switch env` 的既有提示一致）。
- **内置模板入库**：把 cc-switch 当前自带的 `glm/gpt/kimi` profile 和 `{"env": {}}` base 模板复制到
  仓库 `cc_switch_templates/`，供初始化与「同步内置」使用，不依赖外部包。

## 4. 后端：`cc_switch.py` 重写为 Python 完整实现

`cc_switch.py` 保留模块名与 `CCSwitch` / `SwitchError`，去掉 `shutil.which`、`subprocess` 调 CLI
和 PowerShell/cmd shim 逻辑。外部 `profile_dir` 注入点保留（测试用）。

### 4.1 校验与合并（与 cc-switch 对齐）

- **profile 名称**：移植 cc-switch `validateProfileName`：1–120 字符，首字符为字母/数字/下划线，
  其余为字母/数字/下划线/点/连字符；不能以 `.` 结尾；禁止 Windows 保留名（`con/prn/aux/nul/com1-9/lpt1-9`
  前缀）。拒绝路径分隔符、符号链接和非普通文件。
- **JSON 读取**：拒绝符号链接与非普通文件；去 UTF-8 BOM；解析失败抛固定中文错误，**不包含原文/异常内容**
  （可能含凭据）。
- **settings 校验**：顶层为对象；`model` 存在时必须为非空字符串；`env` 存在时必须为对象，键非空且不含
  `=`/NUL，值必须为字符串且不含 NUL。从文件读 settings 时，对非凭据/非保留键的 bool/有限数字按 cc-switch
  规则转字符串（`ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_BASE_URL` 与 `__proto__` 等不安全键跳过）。
- **private 校验**：`ANTHROPIC_AUTH_TOKEN` 非空、无 `\r\n\0`；`ANTHROPIC_BASE_URL` 为 http(s)、无
  userinfo/fragment、无空白/NUL；比较时去掉尾部 `/`（与 cc-switch `endpoint` 一致）。
- **deepMerge**：对象递归合并、数组/标量覆盖；拒绝 `__proto__`/`prototype`/`constructor` 键。
- **auth 合并**：默认 token/url 取自 private；依次处理 base、profile 的 `env`：若该层写了 `BASE_URL`
  且与当前 auth URL 不一致又没在同一层写 TOKEN → 报错（不能借用另一端点的密钥）；随后用该层显式
  TOKEN/URL 覆盖 auth，并校验 auth 合法。最终 `env = {...merged.env, ...auth}`（auth 覆盖）。
- **`modelSettings(merged, profile)`（即 env 启动用的 patch）**：`env` 只保留受管键（
  `ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`、`ANTHROPIC_SMALL_FAST_MODEL`、
  `CLAUDE_CODE_SUBAGENT_MODEL`、`CLAUDE_CODE_AUTO_COMPACT_WINDOW`、`API_TIMEOUT_MS`、
  `CLAUDE_CODE_EFFORT_LEVEL`，以及 `^ANTHROPIC_DEFAULT_[A-Z0-9_]+_MODEL(_NAME|_DESCRIPTION|_SUPPORTED_CAPABILITIES)?$`）
  ∪ profile 自己声明的 env 键；`merged.model` 存在时带上 `model`；profile 的其他顶层字段（除 `env`/
  `model`/`_ccSwitchProfile`/`_ccSwitchManaged`）深合并进来。
- 合并结果只留在服务端内存/临时文件；对外摘要只含 profile 名、模型名（经 `validate_model` 过滤）、
  effort 档位和掩码后的端点信息。

### 4.2 文件操作与锁

- 原子写：同目录临时文件（0600）→ fsync → `os.replace`；目录不存在则 `0700` 创建。
- 备份：覆盖 settings（global/local）或替换 private 前，把原文件写到 `~/.cc-switch/backups/`，文件名
  与 cc-switch 一致（`<basename>.<毫秒时间戳>-<uuid>.bak`），返回备份路径（不是敏感信息）。
- 锁：`operation(cwd)` 保留现有的进程内 per-project `RLock`（串行化 local 切换与同项目启动）；
  `~/.cc-switch` 写操作使用独立线程锁 + cc-switch 兼容的 `.write-lock` 目录锁（跨进程，异常时删除；
  已被占用时报固定错误并提示锁路径，与 cc-switch 一致）。
- 所有路径操作前用 `lstat` 确认不是符号链接/特殊文件。

### 4.3 `CCSwitch` 方法

- `status(cwd=None)`：
  - 全局部分：`initialized`（base.json 与 private.json 存在且可读）、`profiles`（排序后的合法名称）、
    `builtin_profiles`（manifest 中的内置名）、`reason`（未初始化/目录不可用/无 profile 的固定说明）、
    `available`（允许 global/local 写配置：仅当 `config.CLAUDE_DIR == home/.claude` 时；沿用现有
    CLAUDE_CONFIG_DIR 不一致的禁用限制）、`env_available`（initialized 且有 profiles，env 启动不需要
    CLI 也不要求默认 CLAUDE_DIR）、凭据状态 `token_set`/`base_url`（掩码，只给 `safe_url`：
    scheme+host+port，路径非 `/` 时显示 `/…`）。
  - 带 `cwd` 时保留 local 相关字段：`target_cwd`、`target_path`、`revision`（目标文件 sha256 或
    `"absent"`）、`current_profile`（local 的 `_ccSwitchProfile`）、`model_options`（仍**只**从 local
    设置提取，字段解析规则不变）。
  - 全局视图：`global_view`（来源 scope/文件路径、profile 名、`model`、掩码端点与 token 状态；
    实现 cc-switch `status` 的 global→project shared→project local 逐字段 view 与 `(modified)`/
    `(mixed)` 标记，但 token 只返回是否设置）。
  - 项目默认与 profile 模型选项由 HTTP 层/调用方补充，或放进 `status` 返回值（实现时统一放
    `/cc-switch?cwd=` 响应里）。
- `profile_summary(name)`：校验名称存在；返回 `{name, builtin, model_options, default_model,
  default_effort}`。`model_options` 复用现有 local 解析（Opus/Sonnet/Haiku/Fable + `_MODEL`/
  `ANTHROPIC_DEFAULT_*_MODEL` 优先级、`validate_model` 过滤），`default_model` 取 patch 的 `model`
  或 `ANTHROPIC_MODEL`，`default_effort` 取 patch；不返回任何 env/凭据。
- `profile_edit(name)`：返回用于网页编辑的脱敏内容 + `revision`（文件字节 sha256）。脱敏规则：
  `env` 中键名匹配 `TOKEN|KEY|SECRET|PASSWORD`（不区分大小写）或 `ANTHROPIC_BASE_URL` 的值替换为
  固定占位符（如 `__CC_SWITCH_KEEP__`）；其余键和顶层字段原样展示。
- `profile_save(name, content, create, revision=None)`：解析/校验内容；若是更新：
  - `revision` 与当前文件不一致 → 409「配置已被外部修改，请刷新后重试」；
  - 内容中值为占位符的 env 键用旧文件里对应键的原值回填（旧文件不存在该键则报错「占位符没有可保留的原值」）；
    用户删掉该键即删除；新写明文值即替换。
  - 校验后原子写入；内置 profile 也可编辑，提示下次同步会保留为自定义。
- `profile_delete(name)`：存在且不在 manifest 内置列表才可删（与 cc-switch 一致）；不撤销已写入的设置。
- `base_get()` / `base_save(content, revision=None)`：同样的脱敏/占位符回填与校验（settings 校验 +
  deepMerge 安全检查），更新前备份旧 base 到 backups；revision 校验同上。
- `init(token, base_url, confirm=False)`：校验 private；`private.json` 已存在时必须 `confirm=True`
  否则 400；`base.json` 不存在时写内置模板，存在时校验；调用 `sync()`；替换 private 前备份；
  原子写 private（0600）；不写 state.json、不改 settings。
- `sync()`：移植 `syncLocked`：读取内置模板并校验；写 `profiles.manifest.json`（v2 `{version:2,
  profiles:{name:sha256}}`），兼容旧数组 manifest 和损坏 manifest（按内容重建归属）；目标 profile
  不存在/与模板哈希相同 → 写入或保留；目标存在且与旧 manifest 哈希不同（用户改过）或与其他 profile
  名字大小写冲突 → 保留冲突文件不覆盖；退役/多余 profile 保留；返回 `{synced, preserved}` 给界面提示。
- `apply_global(profile, confirm)`：移植 `applyProfile(local=False, recordState=True)`：
  - 目标 `home/.claude/settings.json`；要求 `available`（默认 CLAUDE_DIR）；覆盖前备份；
  - 用 `_ccSwitchManaged` 摘要（`buildManaged`/`cleanManaged`：非凭据 env 值及顶层字段逐叶子 sha256，
    字符串原文摘要、数组 canonical JSON）清理上次工具写入且未被用户修改的字段，保留用户改过的键并在
    结果 `retained` 中返回提示；`settings = deepMerge(current, patch)`（不带 base 模板，除非未来支持
    `--apply-template`）；写 `_ccSwitchProfile`、`_ccSwitchManaged`；更新 `state.json.activeProfile`。
  - 返回新 status、`backed_up`、`backup_path`、`retained`、`message`。
- `apply_local(cwd, profile, revision, confirm)`：移植同样逻辑到 `<cwd>/.claude/settings.local.json`：
  - `confirm=True`、profile 存在、目标目录/文件非符号链接、仓库目标必须未被 Git 跟踪且已被忽略
    （用 PATH/Git 可执行文件执行 `ls-files`/`check-ignore`，与 cc-switch `checkGitTarget` 一致；
    git 缺失/无法验证时报固定错误拒绝写入）；
  - 备份到 `~/.cc-switch/backups`；写后重新读取验证 `_ccSwitchProfile == profile`；
  - 返回新 status（含 revision/backup/retained/message）。HTTP 层的「同目录有忙碌任务拒绝切换」保留。
- `load_env_settings(profile)`：校验 profile 存在并返回 patch（`modelSettings` 结果）；供启动使用。
- 可选模板 `--apply-template`：界面不提供（与「完整合并」不冲突，属于 cc-switch 的高级选项，本设计
  不暴露；后续命令模式已在 CLI `use`/`local` 暴露该选项并调用 `CCSwitch.apply_global/local(apply_template=True)`）。

## 5. 项目默认 / 会话覆盖（偏好存储与解析）

### 5.1 新存储（`session_preferences.py`）

- `ProfilePreferences(_MapPreferences)`：存 `claude-sessions/profile-preferences.json`，
  `{version:1, profiles:{sid: profileName}}`；值为合法 profile 名；`set(sid, None)` 删除记录
  （回到跟随项目默认）；加载损坏阻止写入，错误文案同 ModelPreferences；`bind` 语义同模型。
- `CCSwitchProjectPreferences`：存 `claude-sessions/cc-switch-projects.json`，
  `{version:1, projects:{pathKey:{profile: str|null, model: str|null}}}`；
  `pathKey = os.path.normcase(os.path.normpath(str(Path(cwd).resolve())))`（Windows 大小写不敏感）；
  只存 profile 名和模型 ID（无凭据）；`set(cwd, profile, model)` 校验
  `validate_profile_name` / `validate_model`，支持局部更新；原子写、损坏文件返回错误阻止写入；
  `get(cwd)` 返回 `{profile, model}` 或 None。
- 新文件路径都挂在 `config.CLAUDE_DIR/claude-sessions/` 下；`Monitor.__init__` 构造。

### 5.2 解析顺序

- 生效 profile（启动用）：`session_profile(sid)`（非 None）→ `project_default(project_cwd).profile`
  → 无（不注入 profile，行为同现在）。
- 生效模型：`session_model(sid)`（非 None）→ `project_default(project_cwd).model` → 生效 profile
  的默认模型（`profile_default_model`）→ 无（不传 `--model`，沿用 `--claude-args` 的 `--model`）。
  解析出前三种之一时通过 `model_args` 显式传 `--model`（自动剥掉 `--claude-args` 的同名参数）；
  只有 `--claude-args --model` 生效时保持原样。显式传入的 `model` 参数（API/消息体）仍校验并写入/
  清除会话模型偏好，语义不变。
- 生效思考档位（托管）：`session_effort(sid)`（非 None）→ 生效 profile 的 `effortLevel` → 无（沿用
  `--claude-args --effort`）。profile 档位生效时，spawn 用 `effort_args` 传 `--effort <profile 档位>`
  （剥掉静态 `--effort`）；在线切回「默认」用 `apply_flag_settings` 设回 profile 档位（没有 profile
  档位才传 null）。
- 项目归属：会话 cwd 先经 `util.project_root` / `mon.project_map()` 归并到项目根（worktree 归并、
  会话列表页的项目键即项目根）；找不到项目键时用 `Path(cwd).resolve()` 归一化路径兜底。
- 启动前校验生效 profile 仍存在且可用；缺失时：一次性任务标记失败并给固定错误「cc-switch profile
  不存在或不可用：<name>」，托管返回 400/409；不静默回退到其他配置。详情投影给出
  `effective_profile_missing: true` 供界面提示。
- 新建会话参数：`/new`、`/hosted` body 增加可选 `profile`（string|null；缺省/null 表示跟随项目默认，
  字符串表示显式选择）。仅**显式**选择的 profile/model 在拿到新 sid 后 `bind` 成会话偏好（同现有
  模型的 bind 规则），跟随默认不固化，后续改项目默认能继续生效。
- `/hosted` 带已有 `resume_id` 且显式传了 `profile` 键时：按 `POST /sessions/<id>/profile` 同样的
  校验与重置规则保存会话覆盖（托管前该会话不允许有活进程，不存在忙碌冲突），再用生效结果启动；
  未传 `profile` 键（UNSET）则按现有会话偏好/项目默认解析。响应附带 `selected_profile`/
  `effective_profile`。
- 切换配置重置模型覆盖：会话 profile 改变（`POST /sessions/<id>/profile` 或 `/hosted` 带
  `resume_id`+`profile`）且请求未同时给 `model` 时，清空该会话的模型偏好（`preferences.set(sid,
  None)`）；项目默认 profile 改变且请求未同时给 `model` 键时，项目默认模型置 null。只改模型不改
  profile 不影响另一项。

## 6. env 启动（把 profile 应用到 claude 进程）

### 6.1 临时 `--settings` 文件

- 仅当解析出生效 profile 时启用；没有 profile 时完全走现有逻辑（含现有的 hook 内联 JSON 与
  `--claude-args --settings` 处理）。
- 组装一个 settings 对象：
  1. `patch = cc_switch.load_env_settings(profile)`；
  2. 若用户 `--claude-args` 里有 `--settings`（内联 JSON 或文件路径）：读出对象后与 patch 深合并，
     **用户 `--settings` 覆盖 profile 同名键**（匹配 cc-switch env 中后出现的 `--settings` 优先，
     同时保留 profile 未被覆盖的键）；文件不可读/非对象时报固定启动错误（不回显内容）；
  3. 托管进程还需要 AskUserQuestion hook：把 hook settings 用现有 `_merge_hook_settings` 语义并入
     合并结果的 `hooks.PreToolUse`（保留用户原有 hooks）。
  从 spawn 参数中剥掉原有 `--settings <value>`/`--settings=<value>`，只追加一个
  `--settings <临时文件路径>`。
- 临时文件：放在 `config.CLAUDE_DIR/claude-sessions/cc-switch-env/`（目录 0700、文件 0600，
  `mkstemp` + fsync，文件名带 pid/随机串）；写 JSON。
- 清理：
  - 一次性消息（`_exec` 的 `subprocess.run`）：`finally` 删除，超时/异常同样删。
  - 托管：交给 `Hosted` 持有路径，进程退出（`_read_out` 收尾）、`_terminate_process`/服务 atexit
    shutdown、或启动失败时删除；`_shutdown_hosted` 一并清理残留路径。
  - 启动时尽力清理该目录超过 24 小时的遗留文件（服务被强杀时可能留下，与 `cc-switch env` 同样的
    风险边界，文档注明）。

### 6.2 各启动点接入

- `core._run_job`（已有会话一次性消息）：`_send_message_locked` 解析生效模型与 profile（读偏好/
  项目默认，按 5.2）；传 profile 给 `_exec`；`_exec` 生成临时 settings 并注入命令行，job 失败时
  错误信息不含凭据。
- `core.new_session` / `_run_new_job`：接受 `profile` 参数；`_run_new_job` 解析生效 profile/model；
  首轮成功后若有显式 profile，`profiles.bind(sid, explicit)`。
- `core.host_session` / `Hosted.start`：`host_session` 接受 `profile=UNSET`；解析生效 profile/model；
  `Hosted` 新增字段：
  - `selected_profile`（显式会话覆盖，供新 sid bind 与投影展示）、`profile`（本次进程实际使用的
    profile，None 表示未选）、`profile_default_model`（patch 的 model/ANTHROPIC_MODEL）、
    `profile_effort`（patch 的合法 effortLevel）、`env_settings_path`（临时文件路径）。
  - `start()` 用 6.1 生成带 hook 的临时 settings，追加 `--settings <file>`；`--model` 仍用现有
    `model_args`，传生效模型（显式会话模型或项目默认；都没有则不传，由 profile/settings 决定）。
  - `_on_init` / `conversation_reset` 绑定显式 `selected_profile` 到 `mon.profiles.bind`。
  - 进程启动 `Popen` 失败也要删除临时文件。
- 模型默认与在线切换：
  - 有效模型解析统一按 5.2（会话覆盖 → 项目默认 → `profile_default_model` → 静态 `--claude-args`）。
    `Hosted.default_model()` = 项目默认模型（当前 cwd，可为后续变更）→ `profile_default_model` →
    `default_model(mon.claude_args)`；spawn 时把 5.2 解析出的生效模型传给 `model_args`，初始化
    `process_model` 用该值。
  - `_send_loop` 收到 `model=None` 时用 `Hosted.default_model()` 作为 `set_model` 目标；项目默认模型
    变更后下一次发送通过控制切换进程模型，不需要重托（项目默认**模型**单独变化不标 needs_rehost）。
  - `Hosted.default_effort()`：`profile_effort` 优先于 `claude_args` 的 `--effort`，供「默认」标签与
    在线切回默认时使用（`set_effort(None)` 在进程活着且有 `profile_effort` 时用
    `apply_flag_settings({"effortLevel": profile_effort})`，否则 null）。会话显式思考档位仍通过
    `--effort`/控制优先。
- 项目默认 / 会话 profile 变更对存活托管进程：
  - `POST /sessions/<id>/profile`：body `{profile: string|null, model?: string|null}`；校验会话存在且
    非子代理、profile 存在或 null；profile 真正变化且未带 `model` 时清空会话模型偏好（见 5.2）；该
    会话存活托管进程忙碌（`current`/`pending`/`processing`）→ 409；否则保存偏好，若该会话有活着的
    托管进程则置 `needs_rehost = True`（发送时沿用现有 409 提示，文案改为 cc-switch 配置已更改，
    退出后重新托管）。返回 `{selected_profile, effective_profile, selected_model, needs_rehost}`。
  - `POST /cc-switch/project` 改 profile 时：若请求未带 `model` 键，项目默认模型清空为 null；
    检查该项目下没有会话级 profile 覆盖、并且当前依赖项目默认的存活托管进程，若忙碌 → 409；否则
    保存，并把这些托管进程标 `needs_rehost = True`；只改模型不改 profile 不标 needs_rehost。
  - **编辑配置本身的影响**：`profile_save` / `profile_delete` / `init`（替换凭据）/ `base_save` /
    `sync` / `apply_global` 会改变已有 profile 的合并结果或全局设置，因此同样要让受影响的存活托管
    进程失效（不杀进程，当前回合跑完；新消息返回需重托的 409）：编辑/删除 profile 影响
    `hosted.profile == 该 profile` 的进程；`init`/`base_save` 影响所有 `hosted.profile is not None`
    的进程；`sync` 影响内容实际变化的 profile；`apply_global` 影响所有存活托管进程。响应带
    `affected_hosted` 数量与提示文案，管理页展示。
  - 无托管进程的一次性消息下次发送自然使用新配置（已入队的任务保持入队时解析的模型/profile）。
- 子代理会话：仍只读，`/profile` 等接口返回 400。

## 7. HTTP API

沿用现有 `_safe_write_origin` / `_safe_json_write` 防跨站与 JSON Content-Type 校验；新增请求体上限
（如 `CC_SWITCH_BODY_LIMIT = 256 * 1024`），错误信息固定、不回显请求体/文件内容/凭据。

- `GET /cc-switch?cwd=<项目路径>`（已有）：
  - 保留现有字段（`initialized`/`available`/`reason`/`profiles`/`builtin_profiles`/
    `model_options`/`current_profile`/`target_cwd`/`target_path`/`revision`/`default_model`/
    `default_effort`），用 Python 实现取代 CLI 检查；`installed` 字段去掉或固定为 true（由前端同步
    改版，测试更新）。
  - 新增：`env_available`、`token_set`、`base_url`（掩码）、`global_view`（掩码）、`project_profile`、
    `project_model`、`project_default_model`（界面「默认」标签：项目模型 → 生效 profile 默认模型 →
    `--claude-args`）。`cwd` 缺失时只返回全局部分；未知 cwd 仍 400。
- `GET /cc-switch/profile?name=<profile>`：模型摘要（4.3 `profile_summary`）。
- `GET /cc-switch/profile/edit?name=<profile>`：脱敏内容 + revision（管理页编辑用）。
- `POST /cc-switch/init`：`{token, base_url, confirm?}` → 新 status + `affected_hosted` 提示。
- `POST /cc-switch/sync`：同步内置 → `{synced, preserved, affected_hosted, ...status}`。
- `POST /cc-switch/profiles`：创建 `{name, content}`。
- `POST /cc-switch/profiles/update`：更新 `{name, content, revision}`（revision 不符 409）。
- `DELETE /cc-switch/profiles/<name>`：删除自定义 profile，返回 `{affected_hosted}`。
- `GET /cc-switch/base` / `POST /cc-switch/base`：读取脱敏 base 内容 + revision / 保存
  `{content, revision}`，响应带 `affected_hosted`。
- `POST /cc-switch/global`：`{profile, confirm}` → 应用全局（同目录/进程锁保护，返回 status+backup+
  `affected_hosted`）。
- `POST /cc-switch/local`（已有）：语义不变，改为内部 Python 实现（备份改到 `~/.cc-switch/backups`，
  返回 `retained`）；忙碌检查、revision 校验、needs_rehost 标记保留。
- `POST /cc-switch/project`：`{cwd, profile: string|null, model?: string|null}`，设项目默认（校验已监控
  项目目录，profile 存在或 null，模型 `validate_model`）；profile 变化且未带 `model` 键时模型置 null
  （见 5.2），带 `model` 键（含 null）则按所给值保存；按 6.2 处理托管进程；返回
  `{project_profile, project_model, affected_hosted}`。
- `POST /sessions/<id>/profile`：`{profile: string|null, model?: string|null}`，会话覆盖，语义见 6.2。
- 投影补充：
  - `GET /sessions` 列表项与 `/sessions/<id>` 详情：`selected_profile`（会话覆盖）、
    `effective_profile`（解析结果）、`effective_profile_missing`、`project_profile`、`project_model`。
  - 详情还有 `profile_default_model`、`profile_effort`（来自生效 profile 的脱敏摘要）。
  - `default_model_value`：无会话模型覆盖时优先项目默认模型 → 生效 profile 默认模型 → 托管实际观测
    applied/init（沿用现有规则）→ `--claude-args` → 详情最近模型；
    `default_effort_value` 在无会话档位覆盖时优先生效 profile 的 effortLevel → 托管实际观测 →
    `--claude-args` → 未知。
  - `active_model`：托管进程 `process_model` 优先，其次会话模型覆盖、项目默认模型、profile 默认模型，
    最后回退最近回复模型（保持现有测试兼容，新增项目/profile 层）。
  - 单会话 SSE 快照复用同一 detail 投影。
- `GET /profiles`：与管理 `/pending`、`/hosted`、`/usage` 一样回 SPA 模板。

## 8. 前端

### 8.1 新管理页 `/profiles`（header「配置」按钮）

- `parseRoute`/`routePath`/`renderMain` 增加 `{profiles: true}` 视图；header 新增按钮（如「配置」），
  会话视图里与用量按钮一样隐藏；窄屏遵守现有 header 压缩规则。
- 页面内容（中文）：
  1. **初始化/凭据**：未初始化时显示表单（Token 密码框、Base URL 输入框默认
     `https://api.anthropic.com`、说明凭据只保存到 `~/.cc-switch/private.json`）；已初始化时显示
     `Token 已设置 / 未设置`、掩码 Base URL（`https://host/…`）与「修改凭据」按钮（展开同一表单，
     提交带 `confirm: true`，二次确认替换）。提交后刷新状态与 profile 列表；错误内联展示。
  2. **全局状态**：展示 `global_view`（来源层级/文件、当前 profile、模型、掩码端点）与
     `base.json` 折叠编辑区（textarea，占位符说明「保留原值」；保存带 revision，冲突 409 提示刷新），
     「同步内置 profile」按钮（显示 synced/preserved 提示）。
  3. **Profiles 列表**：名称、内置/自定义标签、默认模型/effort 摘要；操作「编辑」（打开内联/弹层 JSON
     编辑，展示脱敏内容与占位符说明，保存带 revision）、「设为全局」（confirm 后 POST
     `/cc-switch/global`，显示备份路径和 retained 提示）、「删除」（自定义可删，内置禁用并说明；
     confirm）；「新建 profile」表单（名称 + JSON 编辑，默认骨架如 `{"env": {"ANTHROPIC_MODEL": ""}}`
     或 `{"model": "sonnet"}`）。保存/删除期间按钮禁用防重复。
  4. 提示文字：项目级 local/env 在会话列表页设置；全局应用影响 `~/.claude/settings.json` 且只对之后
     启动的 claude 生效；凭据不会回显。
- 凭据字段永不回填真实值：token 输入框只写不读；编辑区占位符由服务端回填。

### 8.2 会话列表页面板（`ccHtml`/`loadCc`/`renderCc`/`applyCc`）

- `ccpanel` 改造为「cc-switch 配置」：
  - 未初始化：提示「尚未初始化 cc-switch」+ 按钮跳到 `/profiles` 管理页。
  - **env 项目默认**区：后续调整移除（页面不提供设置项目默认的操作，env 只在新建会话/会话页
    composer 的配置下拉选择；后端 `POST /cc-switch/project` 保留兼容）。原设计为配置下拉
    （「不指定（沿用已有 Claude 设置）」+ profile 列表）、模型下拉（「跟随配置默认」+ 当前配置的
    模型档 + 自定义 ID 输入）、「保存为项目默认」「清除」按钮；切换配置下拉时按
    `/cc-switch/profile?name=` 拉取模型选项；保存 POST `/cc-switch/project`。
  - **local 持久配置**区（保留现功能）：当前 profile、profile 下拉、「应用 local」确认流程与现有文案
    （整文件覆盖、自动备份、同目录共享、不重启托管），仍走 `/cc-switch/local`；底层改为 Python 实现后
    备份路径可能来自 `~/.cc-switch/backups`，提示照返回值显示。
  - 链接「打开配置管理…」→ 导航 `/profiles`。

### 8.3 Composer（会话页 + 新建页）

- `modelControlsHtml` 在模型行加入「配置」下拉 `#profilesel`：
  - 选项：`default`（标签 `项目默认（<profile or 未设置>）`）→ 会话覆盖为 null；各 profile
    `profile:<name>`。无 profiles 或未初始化时不渲染/禁用该下拉（保持现有模型控件不坏）。
  - 已有会话：初始值由详情 `selected_profile` 决定；onchange POST `/sessions/<id>/profile`（只带
    `profile`，服务端按 5.2 在该层 profile 真正变化时清空会话模型覆盖），成功显示 `已保存`（有存活
    托管则提示「已保存，退出后重新托管生效」），失败回滚选择并显示错误；请求防并发串行（沿用
    `saveModel` 的版本/队列模式），保存期间控件显示保存中。改 profile 后模型选择重置到「默认」并按
    新的生效 profile 重新加载模型选项。重托（`/hosted`）可用 `selectedModel`/草稿 profile 一并提交；
    服务端按 `/sessions/<id>/profile` 同样规则处理。
  - 新建页：选择存草稿（`随首次发送提交`），随 `/new`、`/hosted` 请求体带 `profile`（default →
    null）；成功后若显式选择了 profile 再绑定到新 sid（服务端 bind）。切换 profile 时若当前模型草稿
    不是新 profile 的选项/自定义，重置到「默认」。
  - 模型下拉选项来源：有生效 profile 时用该 profile 的 `profile_summary.model_options`（按 profile
    名缓存，切换/刷新时重取）；无 profile 时仍用 `/cc-switch?cwd=` 的 local `model_options`。
    「默认」标签来自详情/`/cc-switch?cwd=` 的 `default_model`（含项目默认与 profile 默认模型）；
    详情轮询发现 `effective_profile` 或默认值变化时刷新模型选项与默认标签，但不覆盖未保存的
    自定义/已改动选择（沿用 `touched`/版本守卫）。
  - 详情轮询/新建页 `/cc-switch?cwd=` 更新 `project_profile`/`project_model` 变化时同步「项目默认」标签。

## 9. 安全与边界

- 凭据永不进浏览器/日志：响应只含掩码 URL、`token_set`、profile 名、模型名；编辑占位符回填在服务端
  完成；错误固定文案；HTTP 日志只记录路径；`_log_failure` 类函数不打印文件内容/异常原文。
- 文件预览对 `~/.cc-switch` 的拒绝保留；新临时目录在 `CLAUDE_DIR` 内（预览本就拒绝直接读取
  `CLAUDE_DIR` 内部记录），确保权限 0700/0600，不参与消息/目录扫描。
- 本地写入（local/global）保留现有安全语义：符号链接拒绝、Git 忽略检查、备份、revision 校验、
  管理字段摘要清理只删确认为工具写入的字段。
- 并发：全局 `cc_switch` 线程锁 + 文件锁；local 切换与同项目启动沿用 `operation(cwd)`；凭据/配置
  读取靠原子替换保证一致快照。
- 兼容：`~/.cc-switch` 格式不变；旧 profile 里的自定义 env 键、顶层字段、凭据覆盖规则按 cc-switch
  语义生效；`CLAUDE_CONFIG_DIR` 非默认时 global/local 禁用并给 reason，env 仍可使用（`env_available`）。
- 局限（文档注明）：profile 未覆盖的键可能从下层 local/global 设置继承（cc-switch 既有行为）；
  强制结束服务可能留下临时 settings 文件（启动清扫 >24h 文件）；修改配置不影响已运行进程，需重托。

## 10. 测试与文档

- 重写/扩充 `tests/test_cc_switch.py`：
  - 合并与校验：base+profile+private 合并、auth URL/TOKEN 同层规则、不安全键、数值规范化、
    `modelSettings` 过滤、profile 名校验（含 Windows 保留名/Unicode）、损坏文件不泄原文。
  - 操作：init（首次/替换确认/备份模板创建）、sync（内置/修改保留/冲突/退役/旧 manifest）、
    profile/base 脱敏读取与占位符回填 + revision 冲突、删除内置拒绝、global/local 的 managed 摘要
    清理、用户修改保留、备份、git 未忽略/被跟踪拒绝（临时 git 仓库或 mock）、原子写/锁、状态掩码。
- 偏好与解析测试：ProfilePreferences / CCSwitchProjectPreferences 读写/损坏/绑定；项目归并
  （子目录/worktree）；解析优先级；profile 缺失报错。
- 启动测试（mock Popen/run）：临时 settings 包含 profile patch、用户 `--settings` 覆盖与 hook 合并、
  单个 `--settings` 参数、结束后删除（含超时/托管退出/启动失败）；一次性/新会话/托管/续跑都生效；
  显式 profile 绑定新 sid、跟随项目默认不固化；项目/会话 profile 变更的 409/needs_rehost 行为；
  模型默认解析与 hosted `set_model`；effort 默认来自 profile。
- HTTP 测试：新旧端点状态码/校验/防跨站/大小限制；响应不含 secret 原文；`/cc-switch?cwd=` 仅已知
  项目、缺 cwd 只给全局；详情/列表投影字段；`/profiles` 页面路由。
- 前端 `tests/test_frontend_controls.js`：更新现有 `/cc-switch` mock 契约；新增 profile 下拉/模型
  选项联动/保存与错误回滚、项目默认面板保存、管理页初始化/profile 编辑/删除/全局应用渲染与请求、
  占位符展示、未初始化状态、旧测试对 ccpanel 文案与 local 流程的调整。
- 文档：更新 `CLAUDE.md` 的 cc-switch 集成说明、`claude_sessions/app.py` 用法文档、README 集成行；
  新增本设计对应的计划文档。

## 11. 留给实现者的自由

- 管理页的具体 CSS/布局（弹层 vs 内联编辑）、占位符字面量、固定错误文案的措辞、端点路径细节的
  微调，只要满足上面的契约与安全约束。
- 合并/校验辅助函数在 `cc_switch.py` 内的拆分方式；模板目录是否放 `cc_switch_templates/`。
- 测试夹具组织与 mock 方式。