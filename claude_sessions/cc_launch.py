"""cc-switch profile 启动辅助：临时 settings 文件与配置解析。

profile patch 只留在服务端内存和权限受限的临时文件里，对外只暴露 profile 名、
模型名与 effort 档位；临时文件在进程结束或服务退出时清理。
"""
import atexit
import copy
import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path

from cc_switch import SwitchError, deep_merge
from session_preferences import (EFFORT_LEVELS, UNSET, default_effort,
                                 validate_model)

from . import config, util
from .util import _merge_hook_settings

READ_SETTINGS_ERROR = "无法读取 --claude-args 的 --settings 配置"
MERGE_SETTINGS_ERROR = "无法合并 --claude-args 的 --settings 配置"

_LIVE_SETTINGS = set()
_LIVE_LOCK = threading.Lock()


def strip_settings_args(args):
    """去掉所有 `--settings value` / `--settings=value`，返回副本和按序出现的值。"""
    cleaned = []
    values = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--settings":
            if i + 1 < len(args):
                values.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if isinstance(arg, str) and arg.startswith("--settings="):
            values.append(arg.split("=", 1)[1])
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    return cleaned, values


def load_user_settings(values):
    """读取 --claude-args 里的 settings 值（内联 JSON 或文件），后者深合并覆盖前者。"""
    merged = {}
    try:
        for value in values:
            if not isinstance(value, str):
                raise ValueError("settings 参数无效")
            if value.lstrip().startswith("{"):
                data = json.loads(value)
            else:
                data = json.loads(Path(value).expanduser().read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("settings 必须是对象")
            merged = deep_merge(merged, data)
    except SwitchError:
        raise
    except Exception:
        # 不保留原始异常：解析错误文本可能包含 JSON 片段（凭据）
        raise SwitchError(400, READ_SETTINGS_ERROR) from None
    return merged


def build_profile_settings(patch, user_settings, hook_settings=None):
    """合并 profile patch 与用户 settings（用户显式键覆盖 profile），再并入 hook。"""
    merged = deep_merge(patch, user_settings or {})
    if hook_settings is not None:
        candidate = copy.deepcopy(merged)
        if _merge_hook_settings(candidate, hook_settings) is None:
            util.safe_log("[hosted] 已有 --settings 无法合并，跳过 AskUserQuestion hook 注册")
        else:
            merged = candidate
    return merged


def _settings_dir():
    return config.CLAUDE_DIR / "claude-sessions" / "cc-switch-env"


def write_temp_settings(settings):
    """把合并后的 settings 写入 0600 临时文件并登记；进程退出时兜底清理。"""
    folder = _settings_dir()
    temp = None
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass
        fd, name = tempfile.mkstemp(prefix=f"env-{os.getpid()}-", suffix=".json",
                                    dir=str(folder))
        temp = Path(name)
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(settings, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        if temp is not None:
            try:
                temp.unlink()
            except OSError:
                pass
        raise
    with _LIVE_LOCK:
        _LIVE_SETTINGS.add(temp)
    return temp


def remove_temp_settings(path):
    """best-effort 删除临时文件并从存活集合移除；不抛异常。"""
    if path is None:
        return
    target = Path(path)
    with _LIVE_LOCK:
        _LIVE_SETTINGS.discard(target)
    try:
        target.unlink()
    except OSError:
        pass


def _cleanup_live_settings():
    with _LIVE_LOCK:
        paths = list(_LIVE_SETTINGS)
        _LIVE_SETTINGS.clear()
    for path in paths:
        try:
            Path(path).unlink()
        except OSError:
            pass


atexit.register(_cleanup_live_settings)


def sweep_stale_settings(max_age_seconds=86400):
    """删除临时目录里 mtime 超过阈值的普通文件；返回删除数量，异常吞掉。"""
    deleted = 0
    try:
        folder = _settings_dir()
        if not folder.is_dir():
            return 0
        cutoff = time.time() - max_age_seconds
        try:
            entries = list(folder.iterdir())
        except OSError:
            return 0
        for entry in entries:
            try:
                st = entry.lstat()
                if entry.is_symlink() or not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_mtime >= cutoff:
                    continue
                entry.unlink()
                deleted += 1
            except OSError:
                continue
    except Exception:
        return deleted
    return deleted


def prepare_profile_launch(base_args, patch, hook_settings=None):
    """剥掉原 --settings，合并 profile/用户 settings/hook，写临时文件。"""
    cleaned, values = strip_settings_args(list(base_args))
    try:
        user_settings = load_user_settings(values)
        settings = build_profile_settings(patch, user_settings, hook_settings)
    except SwitchError:
        raise
    except Exception:
        raise SwitchError(400, MERGE_SETTINGS_ERROR) from None
    path = write_temp_settings(settings)
    return cleaned, path


# ---------- 配置解析辅助 ----------

def _norm(path):
    try:
        return os.path.normcase(os.path.normpath(str(path)))
    except (TypeError, ValueError):
        return str(path)


def normalized_project_map(pmap):
    """把 Monitor.project_map() 的结果归一化为 {归一化 cwd: 项目根}，供单次请求复用。"""
    if not isinstance(pmap, dict) or not pmap:
        return {}
    roots = {}
    for key, value in pmap.items():
        if not isinstance(key, str) or not isinstance(value, str) or not value:
            continue
        normalized = _norm(key)
        if normalized:
            roots[normalized] = value
    return roots


def project_root_from_roots(roots, cwd):
    """用已归一化的项目根映射解析 cwd；沿父目录向上找最深的匹配（与原最长匹配一致）。"""
    if not cwd or not isinstance(cwd, str):
        return ""
    root = util.project_root(cwd)
    if not isinstance(roots, dict) or not roots:
        return root
    target = _norm(root)
    prefix = target
    while prefix:
        value = roots.get(prefix)
        if value:
            return value
        parent = os.path.dirname(prefix)
        if parent == prefix or not parent:
            break
        prefix = parent
    return root


def project_root_cwd(mon, cwd, roots=None):
    """把会话 cwd 归并到项目根（worktree / 子目录 / 已有项目映射），空 cwd 返回空串。

    roots 是 normalized_project_map(mon.project_map()) 的结果；请求循环里预先算一次传入，
    避免每个会话都重算整张项目映射。未传入时优先走 Monitor.project_root_for（锁内快照），
    兼容只提供 project_map 的测试替身。
    """
    if not cwd or not isinstance(cwd, str):
        return ""
    if roots is None:
        resolver = getattr(mon, "project_root_for", None)
        if callable(resolver):
            try:
                resolved = resolver(cwd)
            except Exception:
                resolved = None
            if isinstance(resolved, str) and resolved:
                return resolved
            return util.project_root(cwd)
        project_map = getattr(mon, "project_map", None)
        try:
            pmap = project_map() if callable(project_map) else {}
        except Exception:
            pmap = {}
        roots = normalized_project_map(pmap)
    return project_root_from_roots(roots, cwd)


def effective_profile(mon, sid, cwd, override=UNSET, roots=None):
    """生效 profile：显式 override → 会话覆盖 → 项目默认 → None。"""
    if override is not UNSET:
        return override
    if sid:
        value = mon.profiles.get(sid)
        if value is not None:
            return value
    if cwd:
        root = project_root_cwd(mon, cwd, roots=roots)
        if root:
            record = mon.project_cc.get(root)
            if isinstance(record, dict):
                value = record.get("profile")
                if value is not None:
                    return value
    return None


def effective_model(mon, sid, cwd, roots=None):
    """生效模型覆盖：会话覆盖 → 项目默认模型 → None（不含 profile 默认）。"""
    if sid:
        value = mon.preferences.get(sid)
        if value is not None:
            return value
    if cwd:
        root = project_root_cwd(mon, cwd, roots=roots)
        if root:
            record = mon.project_cc.get(root)
            if isinstance(record, dict):
                value = record.get("model")
                if value is not None:
                    return value
    return None


def profile_patch(mon, profile):
    """读取 profile 的 env 启动 patch；SwitchError 向上抛给调用方处理。"""
    if profile is None:
        return None
    return mon.cc_switch.load_env_settings(profile)


def patch_default_model(patch):
    """patch 声明的默认模型（model 或 env.ANTHROPIC_MODEL），非法忽略。"""
    if not isinstance(patch, dict):
        return None
    candidates = [patch.get("model")]
    env = patch.get("env")
    if isinstance(env, dict):
        candidates.append(env.get("ANTHROPIC_MODEL"))
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            model = validate_model(candidate)
        except ValueError:
            continue
        if model is not None:
            return model
    return None


def patch_effort(patch):
    """patch 里合法的 effortLevel 档位。"""
    if not isinstance(patch, dict):
        return None
    level = patch.get("effortLevel")
    return level if isinstance(level, str) and level in EFFORT_LEVELS else None


def launch_model(resolved, patch, claude_args):
    """启动模型：解析结果 → profile 默认；都没有返回 None，保留 --claude-args 原有参数。"""
    if resolved is not None:
        return resolved
    value = patch_default_model(patch)
    if value is not None:
        return value
    return None


def launch_effort(resolved, patch, claude_args):
    """启动思考档位：解析结果 → profile 档位 → --claude-args 的 --effort。"""
    if resolved is not None:
        return resolved
    value = patch_effort(patch)
    if value is not None:
        return value
    return default_effort(claude_args)