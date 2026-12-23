"""cc-switch 命令模式：直接复用 cc_switch.CCSwitch，不经过外部 Node CLI。

常用命令：
  cc-switch init
  cc-switch sync
  cc-switch list
  cc-switch status
  cc-switch use [--apply-template] <profile> [--local]
  cc-switch local [--apply-template] <profile>
  cc-switch env [--print] <profile> [args...]
  cc-switch add <name>
  cc-switch edit <profile> | --base | --private
  cc-switch remove <profile>

写配置类命令直接读写 ~/.cc-switch 与 ~/.claude/settings*.json，并在成功后尽力通知
本机运行中的 claude-sessions（POST /cc-switch/invalidate），让存活托管进程被标记
needs_rehost；服务未运行时静默跳过。凭据不会打印到终端。
"""
import argparse
import getpass
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

import cc_switch
from cc_switch import CCSwitch, SwitchError

from . import cc_launch, config, util

DEFAULT_SERVER_URL = "http://127.0.0.1:8765"


def _new_cc_switch():
    return CCSwitch(config.CLAUDE_DIR)


def _parser():
    ap = argparse.ArgumentParser(
        prog="cc-switch",
        description="Claude Code cc-switch 配置切换（由 claude-sessions 内置提供，不依赖外部 CLI）",
    )
    ap.add_argument("--version", action="version",
                    version=f"cc-switch (claude-sessions; data dir {Path.home() / '.cc-switch'})")
    ap.add_argument("--url", default=None,
                    help=f"运行中的 claude-sessions 服务地址，默认用 CLAUDE_SESSIONS_URL 或 {DEFAULT_SERVER_URL}")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="交互输入凭据并同步内置 profile")
    sub.add_parser("sync", help="同步内置 profile（保留本地修改与退役 profile）")
    sub.add_parser("list", help="列出所有 profile，并标记当前生效项")
    sub.add_parser("status", help="显示当前目录生效的 settings（凭据脱敏）")
    use = sub.add_parser("use", help="把 profile 应用到全局 ~/.claude/settings.json")
    use.add_argument("--local", action="store_true", help="改为写入当前项目的 .claude/settings.local.json")
    use.add_argument("--apply-template", action="store_true",
                     help="同时合并 base.json 的其余设置（permissions/hooks 等）")
    use.add_argument("profile")
    local = sub.add_parser("local", help="把 profile 应用到当前项目的 .claude/settings.local.json")
    local.add_argument("--apply-template", action="store_true",
                       help="同时合并 base.json 的其余设置（permissions/hooks 等）")
    local.add_argument("profile")
    env = sub.add_parser("env", help="用指定 profile 的临时 settings 启动一次终端 claude")
    env.add_argument("--print", dest="preview", action="store_true",
                     help="只打印脱敏后的 settings 预览，不启动 claude")
    env.add_argument("profile")
    env.add_argument("args", nargs=argparse.REMAINDER,
                     help="传给 claude 的参数（profile 之后全部透传）")
    add = sub.add_parser("add", help="创建自定义 profile 骨架并用编辑器打开")
    add.add_argument("name")
    edit = sub.add_parser("edit", help="用编辑器打开 profile、base.json 或 private.json")
    edit.add_argument("profile", nargs="?")
    edit.add_argument("--base", action="store_true", help="编辑 base.json")
    edit.add_argument("--private", action="store_true", help="编辑 private.json（含凭据）")
    remove = sub.add_parser("remove", help="删除自定义 profile")
    remove.add_argument("profile")
    return ap


def _server_url(args, notify_url):
    if notify_url is not None:
        return notify_url
    return (args.url or os.environ.get("CLAUDE_SESSIONS_URL") or DEFAULT_SERVER_URL).strip()


def _notify_server(url, payload, timeout=1.0):
    """通知运行中的看板标记存活托管进程；不可达/失败静默返回 None。"""
    if not url:
        return None
    try:
        request = urllib.request.Request(
            url.rstrip("/") + "/cc-switch/invalidate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # 绕过 http_proxy，避免本机通知发给代理
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8") or "{}")
        affected = data.get("affected_hosted")
        return affected if isinstance(affected, int) else None
    except Exception:
        return None


def _report_invalidation(affected):
    if isinstance(affected, int) and affected > 0:
        print(f"提示：已标记 {affected} 个存活托管进程，需退出后重新托管")


def _print_switch_result(profile, scope_label, result, settings_path):
    print(f'已切换 profile "{profile}"（{scope_label}）')
    print(f"写入：{result.get('target_path') or settings_path}")
    if result.get("backed_up") and result.get("backup_path"):
        print(f"已备份原文件：{result['backup_path']}")
    retained = result.get("retained")
    if retained:
        print("保留了用户修改的字段：" + "、".join(str(item) for item in retained))


def _warn_inherited(cc, patch, cwd, skip_local=False):
    keys = cc.inherited_keys(patch, cwd, skip_local=skip_local)
    if keys:
        print("提示：可能从下层 settings 继承：" + "、".join(keys), file=sys.stderr)


def _cmd_list(cc, cwd):
    status = cc.status(cwd)
    names = status.get("profiles") if isinstance(status.get("profiles"), list) else []
    builtin = {str(name).lower() for name in (status.get("builtin_profiles") or [])}
    view = status.get("global_view") if isinstance(status.get("global_view"), dict) else {}
    active = view.get("profile")
    if isinstance(active, str) and active:
        if active.startswith("("):
            print(f"当前生效配置：{active}")
        elif active not in names:
            print(f"当前生效配置：{active}（已删除）")
    if not names:
        print("没有可用的 profile，请先运行 cc-switch init。")
        return 0
    for name in names:
        prefix = "*" if name == active else " "
        tag = "内置" if str(name).lower() in builtin else "自定义"
        suffix = "  ← 当前生效" if name == active else ""
        print(f"{prefix} {name} ({tag}){suffix}")
    return 0


def _cmd_status(cc, cwd):
    status = cc.status(cwd)
    view = status.get("global_view") if isinstance(status.get("global_view"), dict) else {}
    if not status.get("initialized"):
        print("提示：cc-switch 尚未初始化。")
    source = view.get("source_path") or "未设置"
    scope = view.get("scope") or "无"
    print(f"来源           : {source}（{scope}）")
    print(f"当前 profile   : {view.get('profile') or '未设置'}")
    print(f"模型 (顶层)    : {view.get('model') or '未设置'}")
    anthropic_model = view.get("anthropic_model")
    if isinstance(anthropic_model, str) and anthropic_model:
        print(f"ANTHROPIC_MODEL: {anthropic_model}")
    print(f"BASE_URL       : {view.get('base_url') or '未设置'}")
    print(f"AUTH_TOKEN     : {'已设置' if view.get('token_set') else '未设置'}")
    return 0


def _read_input(prompt):
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        raise SwitchError(400, "操作已取消") from None


def _read_secret(prompt):
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt):
        raise SwitchError(400, "操作已取消") from None


def _cmd_init(cc, url):
    status = cc.status(None)
    replace = bool(status.get("private_exists"))
    if replace:
        answer = _read_input("替换现有凭据并保留 base.json？(y/N): ").strip().lower()
        if answer != "y":
            print("保留现有配置。")
            return 2
    token = _read_secret("ANTHROPIC_AUTH_TOKEN（隐藏输入）: ").strip()
    if not token:
        raise SwitchError(400, "ANTHROPIC_AUTH_TOKEN 不能为空")
    base_url = _read_input(
        "ANTHROPIC_BASE_URL（默认 https://api.anthropic.com）: ").strip()
    profiles = cc.init(token, base_url, confirm=replace)
    print(f"cc-switch 已初始化：{cc.config_dir}")
    if profiles:
        print("可用 profile：" + "、".join(profiles))
    _report_invalidation(_notify_server(url, {"scope": "profiles"}))
    return 0


def _cmd_sync(cc, url):
    result = cc.sync()
    synced = result.get("synced") or []
    preserved = result.get("preserved") or []
    changed = result.get("changed") or []
    if synced:
        print("已同步内置 profile：" + "、".join(synced))
    if preserved:
        print("保留本地修改或冲突：" + "、".join(preserved))
    if not synced and not preserved:
        print("没有可同步的 profile。")
    if changed:
        _report_invalidation(_notify_server(
            url, {"scope": "profiles", "profiles": list(changed)}))
    return 0


def _cmd_remove(cc, profile, cwd, url):
    try:
        active = cc.active_profile(cwd)
    except Exception:
        active = None
    cc.profile_delete(profile)
    if active == profile:
        print("提示：删除 profile 不会撤销凭据或更改已生效的设置。")
    print(f'已删除 profile "{profile}"。已有 settings 快照保持不变。')
    _report_invalidation(_notify_server(
        url, {"scope": "profiles", "profiles": [profile]}))
    return 0


def _editor_command():
    raw = (os.environ.get("VISUAL") or os.environ.get("EDITOR") or "").strip()
    if not raw:
        raw = "notepad" if os.name == "nt" else "nano"
    if os.path.isabs(raw) and os.path.exists(raw):
        return [raw]
    parts = []
    word = ""
    quote = ""
    for char in raw:
        if quote:
            if char == quote:
                quote = ""
            else:
                word += char
        elif char in "\"'":
            quote = char
        elif char.isspace():
            if word:
                parts.append(word)
                word = ""
        else:
            word += char
    if word:
        parts.append(word)
    if quote or not parts:
        raise SwitchError(400, "VISUAL/EDITOR 配置无效")
    return parts


def _open_editor(path):
    parts = _editor_command()
    kwargs = {}
    if os.name == "nt" and not os.path.isabs(parts[0]):
        kwargs["cwd"] = os.path.dirname(sys.executable)
    try:
        result = subprocess.run([*parts, str(path)], **kwargs)
    except OSError:
        raise SwitchError(500, f"编辑器启动失败，请手动编辑：{path}") from None
    if result.returncode != 0:
        raise SwitchError(500, f"编辑器执行失败，请手动编辑：{path}")


def _cmd_add(cc, name):
    cc.profile_save(name, {"model": "sonnet"}, create=True)
    path = cc.profile_path(name)
    print(f"已创建 profile：{path}")
    _open_editor(path)
    return 0


def _cmd_edit(cc, args):
    chosen = sum(bool(item) for item in (args.profile, args.base, args.private))
    if chosen != 1:
        raise SwitchError(400, "请指定一个 profile 名称、--base 或 --private")
    if args.profile:
        path = cc.profile_path(args.profile)
        status = cc.status(None)
        builtin = {str(item).lower() for item in (status.get("builtin_profiles") or [])}
        if args.profile.lower() in builtin:
            print("提示：编辑内置 profile 后，同步会将其修改保留为自定义 profile。")
    elif args.base:
        path = cc.config_file_path("base.json")
    else:
        path = cc.config_file_path("private.json")
    _open_editor(path)
    return 0


def _cmd_use(cc, args, cwd, url):
    if args.local:
        return _cmd_local(cc, args.profile, cwd, url, args.apply_template)
    result = cc.apply_global(args.profile, confirm=True,
                             apply_template=args.apply_template)
    _print_switch_result(args.profile, "全局", result, cc.settings_path)
    _report_invalidation(_notify_server(url, {"scope": "global"}))
    return 0


def _cmd_local(cc, profile, cwd, url, apply_template=False):
    patch = cc.load_env_settings(profile)
    revision = cc.status(cwd).get("revision")
    result = cc.apply_local(cwd, profile, revision, confirm=True,
                            apply_template=apply_template)
    _print_switch_result(profile, "local", result, cc.settings_path)
    _warn_inherited(cc, patch, cwd, skip_local=True)
    target_cwd = result.get("target_cwd") or str(Path(cwd).resolve())
    _report_invalidation(_notify_server(url, {"scope": "local", "cwd": target_cwd}))
    return 0


def _run_claude(cmd, env):
    """在终端前台运行 claude；Ctrl+C 交给共享控制台里的子进程自己收尾。"""
    proc = subprocess.Popen(cmd, env=env)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        try:
            return proc.wait(timeout=5)
        except KeyboardInterrupt:
            return 130


def _cmd_env(cc, args):
    patch = cc.load_env_settings(args.profile)
    if args.preview:
        print(json.dumps(cc_switch.redact_settings_preview(patch),
                         ensure_ascii=False, indent=2))
        return 0
    raw_args = list(args.args or [])
    if raw_args and raw_args[0] == "--":
        raw_args = raw_args[1:]
    _warn_inherited(cc, patch, os.getcwd())
    raw_bin = (os.environ.get("CC_SWITCH_CLAUDE") or "").strip() or "claude"
    claude_bin = util.resolve_claude_bin(raw_bin)
    settings_path = cc_launch.write_temp_settings(patch)
    try:
        cmd = [claude_bin, "--settings", str(settings_path), *raw_args]
        model = cc_launch.patch_default_model(patch)
        suffix = f"，模型: {model}" if model else ""
        print(f'[cc-switch] 会话配置 "{args.profile}"{suffix}', file=sys.stderr, flush=True)
        code = _run_claude(cmd, util.child_env(cwd=os.getcwd()))
        return code if isinstance(code, int) else 1
    finally:
        cc_launch.remove_temp_settings(settings_path)


def main(argv=None, *, cc=None, cwd=None, notify_url=None):
    args = _parser().parse_args(argv)
    cc = cc if cc is not None else _new_cc_switch()
    cwd = str(cwd) if cwd is not None else os.getcwd()
    try:
        if args.command == "init":
            return _cmd_init(cc, _server_url(args, notify_url))
        if args.command == "sync":
            return _cmd_sync(cc, _server_url(args, notify_url))
        if args.command == "list":
            return _cmd_list(cc, cwd)
        if args.command == "status":
            return _cmd_status(cc, cwd)
        if args.command == "use":
            return _cmd_use(cc, args, cwd, _server_url(args, notify_url))
        if args.command == "local":
            return _cmd_local(cc, args.profile, cwd, _server_url(args, notify_url),
                              args.apply_template)
        if args.command == "env":
            return _cmd_env(cc, args)
        if args.command == "add":
            return _cmd_add(cc, args.name)
        if args.command == "edit":
            return _cmd_edit(cc, args)
        if args.command == "remove":
            return _cmd_remove(cc, args.profile, cwd, _server_url(args, notify_url))
    except SwitchError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 2
