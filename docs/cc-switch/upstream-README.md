# cc-switch

[![CI](https://github.com/ciknight/cc-switch/actions/workflows/ci.yml/badge.svg)](https://github.com/ciknight/cc-switch/actions/workflows/ci.yml) [MIT](LICENSE) · [简体中文](README.zh-CN.md) | English

Switch Claude Code models, endpoints and credentials. Use `use` for user settings, `local` for the current project, or `env` for one session.

## Install and start

Requires Node.js ≥ 18. Install Claude Code separately to launch sessions.

```bash
npm install -g cc-switch
cc-switch init                 # Enter a token and HTTP(S) endpoint; blank URL selects the official endpoint
cc-switch list
cc-switch use glm              # Example: check that your gateway supports the model first
cc-switch status
cc-switch env --print glm      # Redacted preview, no session
cc-switch env glm -- -c        # Continue a session
```

From source, `npm run setup` (or `make install` on macOS/Linux) installs dependencies, registers the global command, verifies its version and initializes your configuration. For development, use `npm install` and `npm link`. `npm run teardown` removes the global command but retains your configuration. The `npm pack` tarball does not bundle runtime dependencies; an offline installation still needs them cached locally.

## Upgrading

- **Installing no longer modifies your home configuration.** Run `cc-switch sync` after an upgrade. `init` also syncs, preserves existing `base.json` and asks before replacing credentials. Declining returns 2; invalid or incomplete input returns 1.
- **Ordinary switches update model, credential and related environment keys, plus every field and `env` entry written in the selected profile itself, such as `effortLevel`.** Non-model settings from `base.json`, including permissions, plugins, language, hooks and its other environment variables, are no longer applied by default. Existing grants are not automatically revoked. Check both user and local settings for old `bypassPermissions` or broad grants and remove them if unwanted. Only after reviewing and trusting the templates, use `use <profile> --apply-template` or `local <profile> --apply-template` to also merge the remaining `base.json` settings. Arrays are replaced as a whole.
- `_ccSwitchProfile` records the selected name. `_ccSwitchManaged` stores digests for the non-credential environment keys and top-level fields written by the last switch, one per leaf for objects. Switching removes stale fields only when they still match the last managed value. Check old overrides manually when migrating files without digests.
- Older releases could write tokens to `.claude/settings.json`. Check that file and Git history. Revoke or rotate exposed credentials before cleaning history. Preserve unrelated team settings.

## Commands

| Command | Behavior |
|---|---|
| `cc-switch init` | Initialize `~/.cc-switch/`, hide token input on a terminal, create the base template and sync presets |
| `cc-switch sync` | Explicitly update unchanged bundled profiles without initializing credentials |
| `cc-switch use <profile>` | Update `~/.claude/settings.json` |
| `cc-switch local <profile>` or `cc-switch use <profile> --local` | Update `./.claude/settings.local.json` |
| `cc-switch env <profile> [args...]` | Run `claude --settings <temporary file>` with inherited stdio and pass through normal exit codes |
| `cc-switch env --print <profile>` | Print a redacted preview. After the profile, `--print` goes to Claude Code |
| `cc-switch list`, `cc-switch status` | List profiles or show the settings file view for this directory |
| `cc-switch add <name>`, `cc-switch edit <name>` | Create or edit a profile. `VISUAL` takes precedence over `EDITOR`; arguments are supported, quote paths with spaces |
| `cc-switch edit --base`, `cc-switch edit --private` | Edit the base template or default credentials; choose exactly one target |
| `cc-switch remove <name>` | Delete a custom profile, without resetting settings snapshots or revoking credentials |

## Configuration and safeguards

`~/.cc-switch/profiles/<name>.json` overrides `~/.cc-switch/base.json` recursively. `private.json` supplies fallback `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` values. Changing the endpoint in the base or profile requires an explicit matching token in the same layer. Keep profiles containing credentials out of version control. Use strings for all `env` values. Example:

```json
{
  "env": { "ANTHROPIC_MODEL": "my-custom-model" }
}
```

- Default switches manage `model`, the following environment settings: `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_*_MODEL` and related descriptions, `ANTHROPIC_SMALL_FAST_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `CLAUDE_CODE_EFFORT_LEVEL`, `API_TIMEOUT_MS`, the two credential fields above, and every other top-level field or `env` entry present in the selected profile file, such as `effortLevel` or `ENABLE_TOOL_SEARCH`. Profile files are trusted and applied as written; `env --print` still redacts environment values outside the model list above. The remaining `base.json` settings, including its other environment variables, need `--apply-template`.
- **Persisted settings contain plaintext credentials.** In Git repositories, local writes require an untracked and ignored target. For example, add `.claude/settings.local.json` to `.git/info/exclude` at the repository root and verify with `git check-ignore .claude/settings.local.json`. Do not store credentials in untrusted or shared directories. Prefer `env` for temporary switches.
- Existing settings and replaced credentials are backed up under `~/.cc-switch/backups/`; the path is printed to stderr. To restore, stop other writers, verify the backup's origin, copy the chosen `.bak` back to the corresponding target and check permissions. Backups may contain old tokens; clean them up periodically. Sensitive files are created with mode `0600` on Unix. Windows relies on directory ACLs. After an interrupted write, remove the empty `.write-lock` directory only after confirming no other instances are running.
- `profiles.manifest.json` records hashes of managed files and accepts legacy name arrays. Edited, conflicting or retired profiles are retained as custom files. When ownership is uncertain, back up and compare the old file before moving it aside and running `sync` again.
- `status` merges user → shared project → local project fields. `state.json` is only a fallback for legacy global profile names. Mixed, changed and removed profiles are flagged. This file view does not simulate enterprise policies, shell variables, CLI options or running sessions. With `local` and `env`, lower-layer overrides can still apply to omitted model fields. Check any inheritance warnings.
- `env` leaves persistent settings and state untouched. Its temporary file contains a token and is removed on exit; a forced kill or power loss can leave it behind. Executables are resolved from absolute PATH directories excluding the working directory. Set `CC_SWITCH_CLAUDE` to an absolute trusted executable path to override discovery. Windows supports local drive paths to native `.exe` programs and verified standard npm `claude.cmd` shims, not arbitrary batch wrappers.

## Development

```bash
npm ci
npm test
npm pack --dry-run --ignore-scripts --offline
```

CI runs on pushes to `master` and pull requests across Ubuntu, Windows and macOS with Node 18, 22 and 24. Tests use isolated home directories and stand-ins, not real API credentials.
