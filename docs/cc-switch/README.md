# cc-switch 遗留资料（上游已归档）

原独立的 Node CLI 项目 `cc-switch`（`github.com/ciknight/cc-switch`）已归档，本地仓库
`/f/code/cc-switch` 已于 2026-12-23 移除；其功能已完整迁入本项目。这里保留仍有助于理解兼容边界和
历史取舍的设计资料，避免后续维护丢失上下文。

## 迁入本项目的对应位置

| 原 cc-switch 能力 | 迁移后位置 |
| --- | --- |
| `base`/`private`/`profiles` 合并、校验、manifest、备份、锁、Git 保护 | `cc_switch.py` |
| `use` / `local` 写入与 `run` 清理逻辑 | `cc_switch.py`（`apply_global` / `apply_local`） |
| profile 临时 `--settings` 启动 | `claude_sessions/cc_launch.py` |
| 网页初始化、凭据修改、profile/base 编辑、同步、全局切换 | `templates/index.html`（`/profiles` 配置管理页） |
| 命令模式 `init/sync/list/status/use/local/env/add/edit/remove` | `claude_sessions/cc_switch_cli.py`（`cc-switch` / `monitor.py cc-switch`） |
| 会话/项目配置选择与模型联动 | composer 配置下拉、`/cc-switch/*` API、`session_preferences.py` |
| 整体并入设计与实施记录 | `docs/superpowers/specs/2026-12-21-cc-switch-merge-design.md`、`docs/superpowers/plans/2026-12-21-cc-switch-merge.md` |

`~/.cc-switch/` 数据目录与文件格式保持兼容：`base.json`、`private.json`、`profiles/`、
`state.json`、`profiles.manifest.json`（v2，兼容旧数组）、`backups/`、`.write-lock`。

## 仍然有效的兼容与安全约定

- `base + profile` 深度合并，profile 覆盖 base；`private.json` 仅提供缺省凭据，profile 同层写
  `ANTHROPIC_BASE_URL` 时必须同时提供配套 token，不能借用另一端点的密钥。
- 普通切换只写 `model`、受管 `env` 键及所选 profile 自己声明的额外顶层字段；`base.json` 的其余
  设置（permissions/plugins/hooks 等）只有显式 `--apply-template` 才合并。
- `_ccSwitchProfile` 记录切换名称，`_ccSwitchManaged` 按叶子摘要记录上次写入的受管字段；
  只清除可确认由工具写入且未被用户修改的字段，旧文件缺少摘要时不猜测删除。
- 内置 profile 以 `profiles.manifest.json` 摘要判定；被用户修改、大小写冲突或退役的 profile
  保留为自定义配置，不覆盖、不删除。
- `local` 只写当前项目 `.claude/settings.local.json`，不写 `state.json`；Git 仓库内必须未被跟踪且
  已被忽略，否则拒绝写入凭据。
- 覆盖已有 settings 或重新初始化凭据前自动备份到 `~/.cc-switch/backups/`。
- `env` 用 0600 临时 settings 启动终端 claude，退出清理，不改持久 settings/state；继承下层
  settings 的键只提示键名，不打印凭据值。
- `status` 按实际生效设置层展示，凭据永远不输出原值。

## 与归档前的 Node 实现的有意差异

- `status` 的 token 只显示「已设置/未设置」，不显示旧版的“前 7 位 + 后 4 位”掩码。
- `--apply-template` 只在 CLI 的 `use`/`local` 提供，网页管理页不提供。
- 原会话列表页的「env 项目默认」设置区已按用户要求移除，只保留 local 持久配置；env 选择通过
  新建会话/会话页 composer 的配置下拉完成（后端 `POST /cc-switch/project` 仍保留兼容）。
- 原 `postinstall` 自动同步内置 profile 不再需要；初始化和同步由网页配置管理页或
  `cc-switch init` / `cc-switch sync` 完成。
- `cc-switch env` 复用本项目的 `util.resolve_claude_bin` / `util.child_env`（Windows 优先原生
  `claude.exe`），没有复刻旧 Node launcher 对 `CC_SWITCH_CLAUDE` 绝对路径和 npm `.cmd` shim 的
  严格校验。
- 旧项目的自动记忆目录 `~/.claude/projects/F--code-cc-switch/memory/` 为空，没有额外自动记忆需要迁移；
  上游原始实现计划文档（`docs/superpowers/plans/`）未逐份复制，关键取舍已收录在本目录设计与本项目
  `docs/superpowers/` 中。

## 本目录文件

- `upstream-README.zh-CN.md` / `upstream-README.md`：归档前 cc-switch 的用户文档（保留原始命令说明与
  安全边界）。
- `design/2026-06-18-cc-switch-design.md`：最初的数据格式、合并逻辑、命令与编辑器设计。
- `design/2026-06-26-profile-token-precedence-design.md`：profile 内 token/base URL 覆盖 private 的优先级。
- `design/2026-08-15-local-command-and-profile-sync-design.md`：`local` 写 `settings.local.json`、
  不写全局 state 与 manifest 同步设计。
- `design/2026-08-16-status-effective-config-design.md`：`status` 按实际生效配置层解析与
  `_ccSwitchProfile` 元数据。
- `design/2026-11-15-env-command-design.md`：`env` 命令采用临时 `--settings` 注入的理由与约束。
