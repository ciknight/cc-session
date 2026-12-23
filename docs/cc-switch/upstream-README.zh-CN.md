# cc-switch

[![CI](https://github.com/ciknight/cc-switch/actions/workflows/ci.yml/badge.svg)](https://github.com/ciknight/cc-switch/actions/workflows/ci.yml) [MIT](LICENSE) · 简体中文 | [English](README.md)

在 Claude Code 的多个模型、API 端点和凭据之间切换。`use` 更新全局配置，`local` 只更新当前目录的项目配置，`env` 只启动一次会话。

## 安装与快速上手

需要 Node.js ≥ 18。启动会话还需要单独安装 Claude Code。

```bash
npm install -g cc-switch
cc-switch init                  # 输入 Token 和 HTTP(S) 端点；URL 留空使用官方地址
cc-switch list
cc-switch use glm               # 示例：先确认自己的网关支持对应模型
cc-switch status
cc-switch env --print glm       # 脱敏预览，不启动会话
cc-switch env glm -- -c         # 继续会话
```

从源码可运行 `npm run setup`（macOS/Linux 也可用 `make install`），安装依赖、注册全局命令、验证版本并初始化。开发时可使用 `npm install` 和 `npm link`。`npm run teardown` 只移除全局命令，保留用户配置。`npm pack` 生成的压缩包不包括运行时依赖，离线安装仍需本地依赖缓存。

## 从旧版迁移

- **安装不再自动修改用户目录。** 升级后执行 `cc-switch sync`，无需重新输入凭据。`init` 也会同步，重复初始化只在确认后替换凭据，保留已有 `base.json`。拒绝替换返回 2，输入提前结束或无效返回 1。
- **普通切换更新模型、认证、相关环境变量，以及所选 profile 自身写明的全部字段和 `env` 键（如 `effortLevel`）。** 不再默认写入 `base.json` 中的权限、插件、语言、Hooks 及其他非模型环境变量。已有配置中的授权不会被自动撤销；如旧模板曾启用 `bypassPermissions` 或宽泛授权，请检查实际的全局及本地设置并按需移除。仅在已审查并信任模板时用 `use <profile> --apply-template` 或 `local <profile> --apply-template` 合并 `base.json` 的其余设置；数组整体替换。
- `_ccSwitchProfile` 记录切换名称，`_ccSwitchManaged` 记录上次写入的非凭据环境变量和顶层字段摘要，对象按叶子逐项记录。切换时只清除可确认由工具写入且未被修改的旧字段。旧版配置缺少摘要时不会猜测删除，请检查遗留模型覆盖项。
- 曾使用旧版本将凭据写入 `.claude/settings.json` 的项目，请检查该文件和 Git 历史。若已泄露，应先撤销或轮换凭据，再清理历史。不要直接删除含有其他团队设置的文件。

## 命令

| 命令 | 行为 |
|---|---|
| `cc-switch init` | 初始化 `~/.cc-switch/`，终端隐藏 Token 输入，复制初始基础模板并同步内置配置 |
| `cc-switch sync` | 显式更新未修改的内置 profile；不初始化凭据 |
| `cc-switch use <profile>` | 更新 `~/.claude/settings.json` |
| `cc-switch local <profile>` 或 `cc-switch use <profile> --local` | 更新 `./.claude/settings.local.json` |
| `cc-switch env <profile> [args...]` | 通过 `claude --settings <临时文件>` 启动子进程，继承标准输入输出并传递正常退出码 |
| `cc-switch env --print <profile>` | 输出脱敏预览；放在 profile 后的 `--print` 会透传给 Claude Code |
| `cc-switch list`、`cc-switch status` | 列出 profile、显示当前目录的文件配置视图 |
| `cc-switch add <name>`、`cc-switch edit <name>` | 新建或编辑 profile；先使用 `VISUAL` 再用 `EDITOR`，可包含参数，带空格的路径需加引号 |
| `cc-switch edit --base`、`cc-switch edit --private` | 编辑基础模板或默认凭据，两者不能与名称混用 |
| `cc-switch remove <name>` | 删除自定义 profile；不清空已写入的设置，不撤销凭据 |

## 配置和安全边界

`~/.cc-switch/base.json` 与 `~/.cc-switch/profiles/<name>.json` 按键递归合并，profile 优先。`private.json` 保存默认 `ANTHROPIC_AUTH_TOKEN` 和 `ANTHROPIC_BASE_URL`，仅作回退。若在 base 或 profile 更换端点，必须在同一层提供配套 Token。不要将含凭据的 profile 加入版本库。`env` 中所有值必须是字符串。例如：

```json
{
  "env": { "ANTHROPIC_MODEL": "my-custom-model" }
}
```

- 普通模式管理顶层 `model`、`env` 中的 `ANTHROPIC_MODEL`、`ANTHROPIC_DEFAULT_*_MODEL` 及相关描述、`ANTHROPIC_SMALL_FAST_MODEL`、`CLAUDE_CODE_SUBAGENT_MODEL`、`CLAUDE_CODE_AUTO_COMPACT_WINDOW`、`CLAUDE_CODE_EFFORT_LEVEL`、`API_TIMEOUT_MS`、上述两项凭据，以及所选 profile 文件中出现的其他顶层字段和 `env` 键（如 `effortLevel`、`ENABLE_TOOL_SEARCH`）。profile 文件视为可信内容，按原样写入；`env --print` 对上述清单外的环境变量值仍做脱敏处理。`base.json` 的其余设置（包括其中未列出的环境变量）需要 `--apply-template`。
- **持久设置包含明文凭据。** Git 仓库内目标必须未被跟踪且已被忽略，否则拒写。可在仓库根目录的 `.git/info/exclude` 中添加 `.claude/settings.local.json`，再用 `git check-ignore .claude/settings.local.json` 验证。不要在不可信或共享目录写入凭据。若只需临时切换，优先使用 `env`。
- 覆盖已有 settings 或重新初始化凭据前，旧文件保存在 `~/.cc-switch/backups/`，路径会打印到 stderr。需要恢复时停止写入，核对备份来源，将所选 `.bak` 复制回对应目标并检查权限。备份可能含旧密钥，请自行定期清理。Unix 下敏感文件按 `0600` 创建；Windows 依赖目录 ACL。写入被中断后，如出现残留 `.write-lock`，仅在确认没有其他实例运行时移除该空目录。
- `profiles.manifest.json` 记录内置文件摘要，兼容旧数组。已修改、同名冲突或退役的文件保留为自定义配置。升级遇到旧版文件归属不明时，请先保留副本并比较内容，再决定是否移走旧文件、重新执行 `sync`。
- `status` 按全局 → 项目共享 → 项目本地逐字段覆盖。`state.json` 仅作旧版全局名称的兼容缓存。混合、已修改或已删除的来源会标注；不模拟组织策略、Shell、启动参数或当前运行中的会话。`local` 和 `env` 叠加时，低层未覆盖的模型变量可能继续生效，出现提示时请检查相应字段。
- `env` 不更新持久 settings 或 state。临时文件含 Token，退出时清理；强制结束进程或断电可能留下文件。程序从绝对 PATH 目录解析，排除当前目录。也可将 `CC_SWITCH_CLAUDE` 设置为可信可执行文件的绝对路径。Windows 支持本地盘符的原生 `.exe` 和可验证的标准 npm `claude.cmd`，不执行任意批处理包装器。

## 开发

```bash
npm ci
npm test
npm pack --dry-run --ignore-scripts --offline
```

CI 在推送至 `master` 和提交 PR 时运行 Ubuntu、Windows、macOS × Node 18、22、24 测试。测试用临时用户目录和替身程序，不需要真实 API 凭据。
