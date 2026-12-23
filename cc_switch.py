"""cc-switch 兼容的 Python 实现：合并/校验/脱敏纯逻辑与文件操作。"""
import copy
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from session_preferences import EFFORT_LEVELS, validate_model, validate_profile_name


class SwitchError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_LOCKS_STATE = threading.local()
_PROCESS_LOCK = threading.RLock()
_ABSENT = "absent"

TEMPLATES_DIR = Path(__file__).resolve().parent / "cc_switch_templates"
BUNDLED_PROFILES_DIR = TEMPLATES_DIR / "profiles"
BUNDLED_BASE = TEMPLATES_DIR / "base.json"

TOKEN_KEY = "ANTHROPIC_AUTH_TOKEN"
URL_KEY = "ANTHROPIC_BASE_URL"
META_KEYS = frozenset({"_ccSwitchProfile", "_ccSwitchManaged"})
UNSAFE_KEYS = frozenset({"__proto__", "prototype", "constructor"})
MANAGED_KEYS = frozenset({
    TOKEN_KEY, URL_KEY, "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "API_TIMEOUT_MS", "CLAUDE_CODE_EFFORT_LEVEL",
})
_MANAGED_KEY_RE = re.compile(
    r"ANTHROPIC_DEFAULT_[A-Z0-9_]+_MODEL(?:_NAME|_DESCRIPTION|_SUPPORTED_CAPABILITIES)?")
KEEP_SECRET = "__CC_SWITCH_KEEP__"
_SECRET_KEY_RE = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)
_MANIFEST_HASH_RE = re.compile(r"[a-f0-9]{64}")


def managed_key(key):
    return isinstance(key, str) and (
        key in MANAGED_KEYS or _MANAGED_KEY_RE.fullmatch(key) is not None)


def endpoint(value):
    """校验 HTTP(S) 端点并去掉一个尾部斜杠（与 cc-switch endpoint 一致）。"""
    message = "ANTHROPIC_BASE_URL 必须为不含用户信息或片段的 HTTP(S) URL"
    if not isinstance(value, str) or not value or re.search(r"[\s\0]", value):
        raise ValueError(message)
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        raise ValueError(message) from None
    if (parts.scheme.lower() not in ("http", "https") or not parts.netloc
            or not parts.hostname or parts.username is not None
            or parts.password is not None or "@" in parts.netloc
            or parts.fragment or "#" in value):
        raise ValueError(message)
    return value[:-1] if value.endswith("/") else value


def validate_private(data):
    if not isinstance(data, dict):
        raise ValueError("cc-switch 凭据必须为 JSON 对象")
    token = data.get(TOKEN_KEY)
    if (not isinstance(token, str) or not token.strip()
            or re.search(r"[\r\n\0]", token)):
        raise ValueError("ANTHROPIC_AUTH_TOKEN 必须为非空且不含换行或 NUL 的字符串")
    endpoint(data.get(URL_KEY))
    return data


def validate_settings(data, source=""):
    """校验 settings 对象；任何错误信息都不包含配置内容。"""
    if not isinstance(data, dict):
        raise ValueError("配置必须为 JSON 对象")
    if "model" in data:
        model = data["model"]
        if not isinstance(model, str) or not model.strip():
            raise ValueError("配置中的 model 必须为非空字符串")
    if "env" in data:
        env = data["env"]
        if not isinstance(env, dict):
            raise ValueError("配置中的 env 必须为对象")
        for key, value in env.items():
            if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                raise ValueError("配置中的 env 键无效：必须为非空且不含 = 或 NUL 的字符串")
            if not isinstance(value, str):
                raise ValueError("配置中的 env 值必须为字符串")
            if "\0" in value:
                raise ValueError("配置中的 env 值不能包含 NUL 字符")
    return data


def _js_number_text(value):
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            return str(int(value))
        return repr(value)
    return None


def normalize_settings_env(data):
    """读取文件时把非凭据、非保留键的 bool/有限数字 env 值转为字符串。"""
    if not isinstance(data, dict) or not isinstance(data.get("env"), dict):
        return data
    normalized = {}
    for key, value in data["env"].items():
        if (isinstance(key, str) and key not in (TOKEN_KEY, URL_KEY)
                and key not in UNSAFE_KEYS):
            if isinstance(value, bool):
                normalized[key] = "true" if value else "false"
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                text = _js_number_text(value)
                if text is not None:
                    normalized[key] = text
                    continue
        normalized[key] = value
    result = dict(data)
    result["env"] = normalized
    return result


def _check_unsafe(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in UNSAFE_KEYS:
                raise ValueError("配置包含不安全的键")
            _check_unsafe(item)
    elif isinstance(value, list):
        for item in value:
            _check_unsafe(item)


def deep_merge(base, override):
    if not isinstance(base, dict):
        base = {}
    if not isinstance(override, dict):
        raise ValueError("配置必须为对象")
    _check_unsafe(base)
    _check_unsafe(override)
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict):
            existing = result.get(key)
            result[key] = deep_merge(existing if isinstance(existing, dict) else {}, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def build_settings(base, profile, priv):
    validate_settings(base, "base.json")
    validate_settings(profile, "profile")
    validate_private(priv)
    # 地址变化必须在同一层显式提供配套凭据，不能借用另一端点的密钥。
    auth = {URL_KEY: priv[URL_KEY], TOKEN_KEY: priv[TOKEN_KEY]}
    for layer in (base, profile):
        env = layer.get("env") if isinstance(layer.get("env"), dict) else {}
        if (URL_KEY in env and endpoint(env[URL_KEY]) != endpoint(auth[URL_KEY])
                and TOKEN_KEY not in env):
            raise ValueError(
                "修改 ANTHROPIC_BASE_URL 时必须在同一配置中显式提供 ANTHROPIC_AUTH_TOKEN")
        for key in (TOKEN_KEY, URL_KEY):
            if key in env:
                auth[key] = env[key]
        validate_private(auth)
    merged = deep_merge(base, profile)
    merged_env = merged.get("env") if isinstance(merged.get("env"), dict) else {}
    env = dict(merged_env)
    env.update(auth)
    result = dict(merged)
    result["env"] = env
    return result


def model_settings(merged, profile):
    if not isinstance(merged, dict) or not isinstance(profile, dict):
        raise ValueError("配置必须为对象")
    declared = profile.get("env") if isinstance(profile.get("env"), dict) else {}
    merged_env = merged.get("env") if isinstance(merged.get("env"), dict) else {}
    env = {key: copy.deepcopy(value) for key, value in merged_env.items()
           if managed_key(key) or key in declared}
    extras = {}
    for key, value in profile.items():
        if key not in ("env", "model") and key not in META_KEYS:
            extras[key] = copy.deepcopy(value)
    base = {"env": env}
    if merged.get("model"):
        base["model"] = merged["model"]
    return deep_merge(base, extras)


def _file_kind(file):
    try:
        info = os.lstat(file)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SwitchError(500, "cc-switch 配置路径无法访问") from exc
    if stat.S_ISLNK(info.st_mode):
        return "link"
    if stat.S_ISREG(info.st_mode):
        return "file"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    return "other"


def _checked_parent(file):
    """确认直接父目录不是符号链接或特殊文件（不存在的父目录留给后续缺失判断）。"""
    parent_kind = _file_kind(Path(file).parent)
    if parent_kind is not None and parent_kind != "dir":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")


def _read_json(file, missing_message="cc-switch 配置文件不存在"):
    file = Path(file)
    _checked_parent(file)
    kind = _file_kind(file)
    if kind is None:
        raise SwitchError(404, missing_message)
    if kind != "file":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    try:
        raw = file.read_bytes()
    except OSError as exc:
        raise SwitchError(500, "cc-switch 配置文件无法读取") from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SwitchError(500, "cc-switch 配置无法解析") from exc
    try:
        return json.loads(
            text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
    except (json.JSONDecodeError, ValueError) as exc:
        raise SwitchError(500, "cc-switch 配置无法解析") from exc


def _read_settings_file(file, missing_message="cc-switch 配置文件不存在"):
    data = _read_json(file, missing_message)
    try:
        data = normalize_settings_env(data)
        validate_settings(data)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    return data


def list_profiles(profile_dir):
    directory = Path(profile_dir)
    try:
        kind = _file_kind(directory)
    except SwitchError:
        return []
    if kind != "dir":
        return []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    names = []
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        stem = entry.name[:-5]
        try:
            validate_profile_name(stem)
        except ValueError:
            continue
        names.append(stem)
    return sorted(names)


def load_profile_bundle(profile_dir, name):
    try:
        validate_profile_name(name)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    raw_dir = Path(profile_dir)
    try:
        raw_kind = _file_kind(raw_dir)
    except SwitchError:
        raw_kind = None
    if raw_kind is not None and raw_kind != "dir":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    directory = raw_dir
    # 兼容调用方传入 ~/.cc-switch（配置目录）或其 profiles 子目录。
    # 注意不能检查 base.json/private.json 是否存在：合法 profile 名也可以叫 base/private，
    # 那会在 profiles 子目录里产生同名文件，导致目录身份误判。
    if raw_dir.name == "profiles" and not (raw_dir / "profiles").is_dir():
        directory = raw_dir.parent
    try:
        kind = _file_kind(directory)
    except SwitchError:
        kind = None
    if kind is None:
        raise SwitchError(400, "cc-switch 未初始化")
    if kind != "dir":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    base_path = directory / "base.json"
    private_path = directory / "private.json"
    for file in (base_path, private_path):
        try:
            file_kind = _file_kind(file)
        except SwitchError:
            file_kind = None
        if file_kind is None:
            raise SwitchError(400, "cc-switch 未初始化")
        if file_kind != "file":
            raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    profiles_dir = directory / "profiles"
    try:
        profiles_kind = _file_kind(profiles_dir)
    except SwitchError:
        profiles_kind = None
    if profiles_kind is None:
        raise SwitchError(400, f"cc-switch profile 不存在或不可用：{name}")
    if profiles_kind != "dir":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    profile_path = profiles_dir / f"{name}.json"
    try:
        profile_kind = _file_kind(profile_path)
    except SwitchError:
        profile_kind = None
    if profile_kind is None:
        raise SwitchError(400, f"cc-switch profile 不存在或不可用：{name}")
    if profile_kind != "file":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    base = _read_settings_file(base_path)
    profile = _read_settings_file(profile_path)
    priv = _read_json(private_path)
    try:
        validate_private(priv)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    try:
        merged = build_settings(base, profile, priv)
        patch = model_settings(merged, profile)
    except ValueError as exc:
        raise SwitchError(400, str(exc)) from exc
    return merged, patch


def model_options_from_env(env):
    if not isinstance(env, dict):
        return []
    options = []
    for family in ("Opus", "Sonnet", "Haiku", "Fable"):
        key = f"{family.upper()}_MODEL"
        model = env.get(key) if key in env else env.get(f"ANTHROPIC_DEFAULT_{key}")
        try:
            model = validate_model(model)
        except ValueError:
            continue
        if model is not None:
            options.append({"name": f"{family}: {model}", "model": model})
    return options


def profile_summary(profile_dir, name):
    merged, patch = load_profile_bundle(profile_dir, name)
    env = patch.get("env") if isinstance(patch.get("env"), dict) else {}
    default_model = None
    for candidate in (patch.get("model"), env.get("ANTHROPIC_MODEL")):
        if candidate is None:
            continue
        try:
            default_model = validate_model(candidate)
        except ValueError:
            continue
        if default_model is not None:
            break
    effort = patch.get("effortLevel")
    default_effort = effort if isinstance(effort, str) and effort in EFFORT_LEVELS else None
    return {"name": name, "model_options": model_options_from_env(env),
            "default_model": default_model, "default_effort": default_effort}


def safe_url(value):
    if not isinstance(value, str) or not value or re.search(r"[\s\0]", value):
        return "***"
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return "***"
        port = parts.port
    except ValueError:
        return "***"
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    origin = f"{parts.scheme.lower()}://{host}"
    if port is not None:
        origin += f":{port}"
    return origin + ("" if parts.path in ("", "/") else "/…")


def redact_settings_content(data):
    result = copy.deepcopy(data)
    if isinstance(result, dict) and isinstance(result.get("env"), dict):
        for key in list(result["env"]):
            if isinstance(key, str) and (key == URL_KEY or _SECRET_KEY_RE.search(key)):
                result["env"][key] = KEEP_SECRET
    return result


def redact_settings_preview(data):
    """启动预览用途的脱敏副本：受管的非凭据键保留原值，URL 化简，令牌/其他值打码。"""
    result = copy.deepcopy(data)
    if isinstance(result, dict) and isinstance(result.get("env"), dict):
        for key, value in list(result["env"].items()):
            if key == URL_KEY:
                result["env"][key] = safe_url(value)
            elif managed_key(key) and key != TOKEN_KEY:
                result["env"][key] = value
            else:
                result["env"][key] = "***"
    return result


def restore_secret_placeholders(new, old_original):
    result = copy.deepcopy(new)
    if not isinstance(result, dict) or not isinstance(result.get("env"), dict):
        return result
    old_env = old_original.get("env") if isinstance(old_original, dict) else None
    for key, value in result["env"].items():
        if value == KEEP_SECRET:
            if not isinstance(old_env, dict) or key not in old_env:
                raise SwitchError(400, "占位符没有可保留的原值")
            result["env"][key] = old_env[key]
    return result



def _ensure_dir(directory):
    directory = Path(directory)
    kind = _file_kind(directory)
    if kind is None:
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise SwitchError(500, "cc-switch 配置目录创建失败") from exc
        kind = _file_kind(directory)
    if kind != "dir":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    return directory


def _write_json(file, data):
    file = Path(file)
    _ensure_dir(file.parent)
    kind = _file_kind(file)
    if kind is not None and kind != "file":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    except (TypeError, ValueError) as exc:
        raise SwitchError(500, "cc-switch 配置保存失败，请检查目录权限或磁盘空间") from exc
    temp_path = None
    try:
        fd, temp_path = tempfile.mkstemp(
            prefix=".cc-switch-", suffix=".tmp", dir=file.parent)
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, file)
        temp_path = None
    except OSError as exc:
        raise SwitchError(500, "cc-switch 配置保存失败，请检查目录权限或磁盘空间") from exc
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _read_json_raw(file, missing_message="cc-switch 配置文件不存在"):
    file = Path(file)
    _checked_parent(file)
    kind = _file_kind(file)
    if kind is None:
        raise SwitchError(404, missing_message)
    if kind != "file":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    try:
        raw = file.read_bytes()
    except OSError as exc:
        raise SwitchError(500, "cc-switch 配置文件无法读取") from exc
    try:
        text = raw.decode("utf-8-sig")
        data = json.loads(
            text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise SwitchError(500, "cc-switch 配置无法解析") from exc
    return data, raw


def _raw_digest(file):
    file = Path(file)
    _checked_parent(file)
    kind = _file_kind(file)
    if kind is None:
        return None
    if kind != "file":
        raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
    try:
        raw = file.read_bytes()
    except OSError as exc:
        raise SwitchError(500, "cc-switch 配置文件无法读取") from exc
    return hashlib.sha256(raw).hexdigest()


def _backup(config_dir, file):
    file = Path(file)
    if _file_kind(file) != "file":
        raise SwitchError(400, "备份目标必须是普通文件")
    backups = Path(config_dir) / "backups"
    _ensure_dir(backups)
    if os.name != "nt":
        try:
            os.chmod(backups, 0o700)
        except OSError:
            pass
    dest = backups / f"{file.name}.{int(time.time() * 1000)}-{uuid.uuid4()}.bak"
    try:
        raw = file.read_bytes()
    except OSError as exc:
        raise SwitchError(500, "备份原配置失败") from exc
    try:
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as exc:
        raise SwitchError(500, "备份原配置失败") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
    except OSError as exc:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise SwitchError(500, "备份原配置失败") from exc
    return str(dest)


def _digest_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(value):
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        parts = []
        for key in sorted(value):
            parts.append(json.dumps(key, ensure_ascii=False) + ":" + _canonical_json(value[key]))
        return "{" + ",".join(parts) + "}"
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        text = _js_number_text(value)
        return text if text is not None else "null"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _leaf_digest(value):
    if isinstance(value, str):
        return _digest_text(value)
    return _digest_text(_canonical_json(value))


def _snapshot(value):
    if isinstance(value, dict):
        return {key: _snapshot(item) for key, item in value.items()}
    return _leaf_digest(value)


def _parse_managed(raw):
    env = {}
    top = {}
    if not isinstance(raw, dict):
        return {"env": env, "top": top}
    if isinstance(raw.get("env"), dict) or isinstance(raw.get("top"), dict):
        if isinstance(raw.get("env"), dict):
            for key, value in raw["env"].items():
                if key not in UNSAFE_KEYS:
                    env[key] = value
        if isinstance(raw.get("top"), dict):
            for key, value in raw["top"].items():
                if key != "env" and key not in META_KEYS and key not in UNSAFE_KEYS:
                    top[key] = value
    else:
        for key, value in raw.items():
            if key == "model":
                top["model"] = value
            elif managed_key(key):
                env[key] = value
    return {"env": env, "top": top}


def _build_managed(patch):
    env = {}
    top = {}
    if not isinstance(patch, dict):
        return {"env": env, "top": top}
    for key, value in patch.items():
        if key == "env":
            if isinstance(value, dict):
                for name, text in value.items():
                    if name not in (TOKEN_KEY, URL_KEY):
                        env[name] = (_digest_text(text) if isinstance(text, str)
                                     else _leaf_digest(text))
        elif key not in META_KEYS:
            top[key] = _snapshot(value)
    return {"env": env, "top": top}


def _clean_tree(target, tree, retained, prefix=()):
    if not isinstance(target, dict) or not isinstance(tree, dict):
        return
    for key, entry in tree.items():
        if key not in target:
            continue
        path = prefix + (key,)
        if isinstance(entry, str):
            if _leaf_digest(target[key]) == entry:
                del target[key]
            else:
                retained.append(list(path))
        elif isinstance(target[key], dict):
            _clean_tree(target[key], entry, retained, path)
            if not target[key]:
                del target[key]
        else:
            retained.append(list(path))


def _clean_managed(current, raw):
    edited = {"env": [], "top": []}
    if not isinstance(current, dict):
        return edited
    parsed = _parse_managed(raw)
    current_env = current.get("env") if isinstance(current.get("env"), dict) else {}
    for key, hash_value in parsed["env"].items():
        if key not in current_env:
            continue
        if isinstance(current_env[key], str) and _digest_text(current_env[key]) == hash_value:
            del current_env[key]
        else:
            edited["env"].append(key)
    _clean_tree(current, parsed["top"], edited["top"])
    return edited


def _tree_matches(target, tree):
    if not isinstance(target, dict) or not isinstance(tree, dict):
        return False
    for key, entry in tree.items():
        if key not in target:
            return False
        if isinstance(entry, str):
            if _leaf_digest(target[key]) != entry:
                return False
        elif not _tree_matches(target[key], entry):
            return False
    return True


def _is_managed_modified(settings, raw):
    if not isinstance(settings, dict):
        return True
    parsed = _parse_managed(raw)
    settings_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for key, hash_value in parsed["env"].items():
        value = settings_env.get(key)
        if not isinstance(value, str) or _digest_text(value) != hash_value:
            return True
    if not _tree_matches(settings, parsed["top"]):
        return True
    for key in settings_env:
        if (managed_key(key) and key not in (TOKEN_KEY, URL_KEY)
                and key not in parsed["env"]):
            return True
    if settings.get("model") and "model" not in parsed["top"]:
        return True
    return False


def _has_path(target, segments):
    node = target
    for segment in segments:
        if not isinstance(node, dict) or segment not in node:
            return False
        node = node[segment]
    return True


class CCSwitch:
    def __init__(self, claude_dir, home=None):
        self.home = Path(home or Path.home()).resolve()
        self.config_dir = self.home / ".cc-switch"
        self.profile_dir = self.config_dir / "profiles"
        self.settings_path = self.home / ".claude" / "settings.json"
        self.claude_dir = Path(claude_dir).expanduser().resolve()
        self._summary_cache = {}
        self._summary_lock = threading.Lock()

    def _clear_summary_cache(self):
        with self._summary_lock:
            self._summary_cache.clear()

    def _profile_cache_key(self, name):
        """profile 摘要缓存键：base/private/profile/manifest 的文件状态；异常路径绕过缓存。"""
        markers = []
        for path in (self.config_dir / "base.json", self.config_dir / "private.json",
                     self.profile_dir / f"{name}.json", self._manifest_path()):
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                markers.append(("missing", str(path)))
                continue
            except OSError:
                return None
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return None
            markers.append((st.st_size, st.st_mtime_ns, st.st_ino))
        return (name, tuple(markers))

    @contextmanager
    def _with_lock(self):
        with _PROCESS_LOCK:
            stack = getattr(_LOCKS_STATE, "dirs", None)
            if stack is None:
                stack = []
                _LOCKS_STATE.dirs = stack
            key = str(self.config_dir)
            nested = key in stack
            if not nested:
                _ensure_dir(self.config_dir)
                lock = self.config_dir / ".write-lock"
                try:
                    os.mkdir(lock, 0o700)
                except FileExistsError as exc:
                    raise SwitchError(
                        503,
                        f"配置繁忙，请稍后重试；若没有其他 cc-switch 进程运行，请删除残留锁：{lock}",
                    ) from exc
                except OSError as exc:
                    raise SwitchError(500, "无法创建 cc-switch 配置锁") from exc
            stack.append(key)
            try:
                yield
            finally:
                stack.pop()
                if not nested:
                    try:
                        os.rmdir(self.config_dir / ".write-lock")
                    except OSError:
                        pass

    def operation(self, cwd):
        """串行化同一项目的配置切换和调用方保护的进程启动。"""
        if not isinstance(cwd, str) or not cwd:
            raise SwitchError(400, "必须指定项目目录")
        try:
            project = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SwitchError(400, "项目路径无效或不可访问") from exc
        if not project.is_dir():
            raise SwitchError(400, "项目路径不是目录")
        key = os.path.normcase(str(project))
        with _LOCKS_GUARD:
            lock = _LOCKS.setdefault(key, threading.RLock())
        return lock

    def _target(self, cwd):
        if not isinstance(cwd, str) or not cwd:
            raise SwitchError(400, "必须指定项目目录")
        try:
            project = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SwitchError(400, "项目路径无效或不可访问") from exc
        if not project.is_dir():
            raise SwitchError(400, "项目路径不是目录")
        config_dir = project / ".claude"
        settings = config_dir / "settings.local.json"
        # 不允许配置目录或目标文件将写入重定向到项目之外。
        if config_dir.is_symlink() or settings.is_symlink():
            raise SwitchError(400, "目标配置路径不能是符号链接")
        if config_dir.exists() and not config_dir.is_dir():
            raise SwitchError(400, "目标配置路径不是目录")
        if settings.exists() and not settings.is_file():
            raise SwitchError(400, "目标配置必须是普通文件")
        return project, settings

    def _revision(self, target):
        try:
            data = Path(target).read_bytes()
        except FileNotFoundError:
            return _ABSENT
        except OSError as exc:
            raise SwitchError(500, "无法读取目标配置文件") from exc
        return hashlib.sha256(data).hexdigest()

    def _manifest_path(self):
        return self.config_dir / "profiles.manifest.json"

    def _read_manifest(self):
        path = self._manifest_path()
        kind = _file_kind(path)
        if kind is None:
            return {"names": [], "hashes": {}}
        if kind != "file":
            raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
        try:
            data = _read_json(path)
        except SwitchError as exc:
            if exc.code == 404:
                return {"names": [], "hashes": {}}
            raise SwitchError(500, "cc-switch profile 清单无效") from exc
        if isinstance(data, list):
            names = []
            for item in data:
                try:
                    names.append(validate_profile_name(item))
                except ValueError as exc:
                    raise SwitchError(500, "cc-switch profile 清单无效") from exc
            return {"names": names, "hashes": {}}
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 2 or not isinstance(data.get("profiles"), dict)):
            raise SwitchError(500, "cc-switch profile 清单无效")
        hashes = {}
        for name, value in data["profiles"].items():
            try:
                validate_profile_name(name)
            except ValueError as exc:
                raise SwitchError(500, "cc-switch profile 清单无效") from exc
            if not isinstance(value, str) or _MANIFEST_HASH_RE.fullmatch(value) is None:
                raise SwitchError(500, "cc-switch profile 清单无效")
            hashes[name] = value
        return {"names": list(hashes.keys()), "hashes": hashes}

    def _is_builtin(self, name):
        names = self._read_manifest()["names"]
        return any(entry.lower() == name.lower() for entry in names)

    def _try_manifest_names(self):
        try:
            return self._read_manifest()["names"]
        except SwitchError:
            return []

    def _read_private_optional(self):
        try:
            data = _read_json(self.config_dir / "private.json")
            validate_private(data)
        except (SwitchError, ValueError):
            return None
        return data

    def _initialized(self):
        base_path = self.config_dir / "base.json"
        private_path = self.config_dir / "private.json"
        for file in (base_path, private_path):
            try:
                if _file_kind(file) != "file":
                    return False
            except SwitchError:
                return False
        try:
            _read_settings_file(base_path)
        except SwitchError:
            return False
        try:
            validate_private(_read_json(private_path))
        except (SwitchError, ValueError):
            return False
        return True

    def env_available(self):
        if not self._initialized():
            return False, "cc-switch 尚未初始化"
        if not list_profiles(self.profile_dir):
            return False, "cc-switch 未找到可用的 profile"
        return True, None

    def _global_status(self):
        initialized = self._initialized()
        profiles = list_profiles(self.profile_dir)
        builtin = self._try_manifest_names()
        env_ok, _ = self.env_available()
        default_claude = (self.home / ".claude").resolve()
        custom_claude = self.claude_dir != default_claude
        available = (not custom_claude) and initialized and bool(profiles)
        reasons = []
        if not initialized:
            reasons.append("cc-switch 尚未初始化")
        if custom_claude:
            reasons.append("cc-switch 使用默认 ~/.claude；当前 CLAUDE_CONFIG_DIR 不同，已禁用配置切换")
        if initialized and not profiles:
            reasons.append("cc-switch 未找到可用的 profile")
        reason = "；".join(reasons) if reasons else None
        try:
            private_exists = _file_kind(self.config_dir / "private.json") is not None
        except SwitchError:
            private_exists = False
        private = self._read_private_optional()
        token_set = bool(private and private.get(TOKEN_KEY))
        raw_base = private.get(URL_KEY) if private else None
        base_url = safe_url(raw_base) if isinstance(raw_base, str) and raw_base else None
        return {
            "initialized": initialized,
            "private_exists": private_exists,
            "profiles": profiles,
            "builtin_profiles": builtin,
            "env_available": env_ok,
            "available": available,
            "reason": reason,
            "token_set": token_set,
            "base_url": base_url,
        }

    def _read_settings_tolerant(self, file):
        try:
            if _file_kind(file) != "file":
                return None
            return _read_settings_file(file)
        except SwitchError:
            return None

    def _global_view(self, project=None):
        candidates = [("global", self.settings_path)]
        if project is not None:
            candidates.append(("project", Path(project) / ".claude" / "settings.json"))
            candidates.append(("local", Path(project) / ".claude" / "settings.local.json"))
        layers = []
        for scope, file in candidates:
            settings = self._read_settings_tolerant(file)
            if settings is not None:
                layers.append((scope, str(file), settings))
        if not layers:
            return {"scope": None, "source_path": None, "profile": None,
                    "model": None, "anthropic_model": None, "base_url": None, "token_set": False}
        state_profile = None
        try:
            state = _read_json(self.config_dir / "state.json")
            if isinstance(state, dict) and "activeProfile" in state:
                state_profile = validate_profile_name(state["activeProfile"])
        except (SwitchError, ValueError):
            state_profile = None
        env = {}
        model = None
        profile_name = None
        source = None
        for scope, source_path, settings in layers:
            settings_env = (settings.get("env")
                            if isinstance(settings.get("env"), dict) else {})
            keys = [key for key in settings_env if managed_key(key)]
            if not settings.get("model") and not keys and not settings.get("_ccSwitchProfile"):
                continue
            inherited = (bool(model) and not settings.get("model")) or any(
                key not in keys for key in env)
            if settings.get("model"):
                model = settings["model"]
            for key in keys:
                env[key] = settings_env[key]
            profile_name = settings.get("_ccSwitchProfile")
            if not profile_name and scope == "global":
                profile_name = state_profile
            if not isinstance(profile_name, str):
                profile_name = None
            managed = settings.get("_ccSwitchManaged")
            if isinstance(managed, dict) and _is_managed_modified(settings, managed):
                profile_name = "(modified)"
            if inherited:
                profile_name = "(mixed)"
            source = (scope, source_path)
        if source is None:
            source = (layers[-1][0], layers[-1][1])
        raw_base = env.get(URL_KEY)
        base_url = safe_url(raw_base) if isinstance(raw_base, str) and raw_base else None
        return {
            "scope": source[0],
            "source_path": source[1],
            "profile": profile_name or "(unknown)",
            "model": model,
            "anthropic_model": env.get("ANTHROPIC_MODEL"),
            "base_url": base_url,
            "token_set": bool(env.get(TOKEN_KEY)),
        }

    def _read_local_tolerant(self, target):
        try:
            kind = _file_kind(target)
            if kind != "file":
                return None
            raw = Path(target).read_bytes()
            text = raw.decode("utf-8-sig")
            return json.loads(
                text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        except (SwitchError, OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None

    def active_profile(self, cwd=None):
        """当前生效的 cc-switch profile（全局/项目/本地设置层），供默认标签轻量读取。"""
        project = None
        target = None
        if cwd is not None:
            project, target = self._target(cwd)
        name = self._global_view(project).get("profile")
        if isinstance(name, str) and name and name not in (
                "(modified)", "(mixed)", "(unknown)"):
            return name
        if target is not None:
            local = self._read_local_tolerant(target)
            current = local.get("_ccSwitchProfile") if isinstance(local, dict) else None
            if isinstance(current, str) and current:
                return current
        return None

    def inherited_keys(self, patch, cwd=None, skip_local=False):
        """启动/local 写入前，找出可能从下层 settings 继承的受管键（只含键名，不含值）。"""
        paths = [self.settings_path]
        if cwd:
            project = Path(cwd).expanduser()
            paths.append(project / ".claude" / "settings.json")
            if not skip_local:
                paths.append(project / ".claude" / "settings.local.json")
        patch_env = patch.get("env") if isinstance(patch.get("env"), dict) else {}
        inherited = set()
        for path in paths:
            settings = self._read_settings_tolerant(path)
            if not isinstance(settings, dict):
                continue
            if settings.get("model") and not patch.get("model"):
                inherited.add("model")
            env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
            for key in env:
                if managed_key(key) and key not in patch_env:
                    inherited.add(key)
        return sorted(inherited)

    def status(self, cwd=None):
        result = self._global_status()
        project = None
        target = None
        if cwd is not None:
            project, target = self._target(cwd)
        result["global_view"] = self._global_view(project)
        if cwd is not None:
            result["target_cwd"] = str(project)
            result["target_path"] = str(target)
            result["revision"] = self._revision(target)
            local = self._read_local_tolerant(target)
            current = local.get("_ccSwitchProfile") if isinstance(local, dict) else None
            result["current_profile"] = current if isinstance(current, str) else None
            env = (local.get("env")
                   if isinstance(local, dict) and isinstance(local.get("env"), dict) else {})
            result["model_options"] = model_options_from_env(env)
        return result

    def profile_summary(self, name):
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        key = self._profile_cache_key(name)
        if key is not None:
            with self._summary_lock:
                cached = self._summary_cache.get(key)
            if cached is not None:
                return copy.deepcopy(cached)
        summary = profile_summary(self.config_dir, name)
        summary["builtin"] = self._is_builtin(name)
        if key is not None:
            with self._summary_lock:
                if len(self._summary_cache) >= 256:
                    self._summary_cache.clear()
                self._summary_cache[key] = copy.deepcopy(summary)
        return summary

    def profile_path(self, name):
        """校验并返回可编辑的 profile 文件路径（拒绝符号链接/非普通文件）。"""
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        dir_kind = _file_kind(self.profile_dir)
        if dir_kind is None:
            raise SwitchError(404, "cc-switch profile 不存在")
        if dir_kind != "dir":
            raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
        path = self.profile_dir / f"{name}.json"
        kind = _file_kind(path)
        if kind is None:
            raise SwitchError(404, "cc-switch profile 不存在")
        if kind != "file":
            raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
        return path

    def config_file_path(self, filename):
        """校验并返回 base.json / private.json 路径（父目录与文件都不是符号链接/特殊文件）。"""
        if filename not in ("base.json", "private.json"):
            raise SwitchError(400, "无效的配置文件")
        path = self.config_dir / filename
        _checked_parent(path)
        kind = _file_kind(path)
        if kind is None:
            raise SwitchError(404, "文件不存在")
        if kind != "file":
            raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
        return path

    def profile_edit(self, name):
        path = self.profile_path(name)
        name = validate_profile_name(name)
        data, raw = _read_json_raw(path)
        try:
            data = normalize_settings_env(data)
            validate_settings(data)
            deep_merge({}, data)
        except ValueError as exc:
            raise SwitchError(400, str(exc)) from exc
        return {
            "name": name,
            "content": redact_settings_content(data),
            "revision": hashlib.sha256(raw).hexdigest(),
            "builtin": self._is_builtin(name),
        }

    @staticmethod
    def _parse_content(content):
        if isinstance(content, str):
            try:
                content = json.loads(
                    content, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
            except (json.JSONDecodeError, ValueError) as exc:
                raise SwitchError(400, "配置内容不是有效的 JSON") from exc
        return content

    def profile_save(self, name, content, create=False, revision=None):
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        parsed = self._parse_content(content)
        with self._with_lock():
            _ensure_dir(self.profile_dir)
            path = self.profile_dir / f"{name}.json"
            kind = _file_kind(path)
            if kind is not None and kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            old_data = None
            if create:
                if kind is not None:
                    raise SwitchError(400, "profile 已存在")
            else:
                if kind is None:
                    raise SwitchError(404, "cc-switch profile 不存在")
                old_data, raw = _read_json_raw(path)
                if revision != hashlib.sha256(raw).hexdigest():
                    raise SwitchError(409, "配置已被外部修改，请刷新后重试")
            restored = restore_secret_placeholders(
                parsed, old_data if isinstance(old_data, dict) else {})
            try:
                validate_settings(restored)
                deep_merge({}, restored)
            except ValueError as exc:
                raise SwitchError(400, str(exc)) from exc
            _write_json(path, restored)
            self._clear_summary_cache()
        return self.profile_edit(name)

    def profile_delete(self, name):
        try:
            name = validate_profile_name(name)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        with self._with_lock():
            dir_kind = _file_kind(self.profile_dir)
            if dir_kind is None:
                raise SwitchError(404, "cc-switch profile 不存在")
            if dir_kind != "dir":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            path = self.profile_dir / f"{name}.json"
            kind = _file_kind(path)
            if kind is None:
                raise SwitchError(404, "cc-switch profile 不存在")
            if kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            manifest_kind = _file_kind(self._manifest_path())
            if manifest_kind is None:
                raise SwitchError(400, "缺少 profile 清单，请先同步内置后再删除 profile")
            if manifest_kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            if self._is_builtin(name):
                raise SwitchError(400, "内置 profile 不能删除")
            try:
                os.unlink(path)
            except FileNotFoundError as exc:
                raise SwitchError(404, "cc-switch profile 不存在") from exc
            except OSError as exc:
                raise SwitchError(500, "删除 profile 失败") from exc
            self._clear_summary_cache()

    def base_get(self):
        path = self.config_dir / "base.json"
        data, raw = _read_json_raw(path, missing_message="cc-switch 未初始化")
        try:
            data = normalize_settings_env(data)
            validate_settings(data)
            deep_merge({}, data)
        except ValueError as exc:
            raise SwitchError(400, str(exc)) from exc
        return {"content": redact_settings_content(data),
                "revision": hashlib.sha256(raw).hexdigest()}

    def base_save(self, content, revision=None):
        parsed = self._parse_content(content)
        with self._with_lock():
            path = self.config_dir / "base.json"
            kind = _file_kind(path)
            if kind is None:
                raise SwitchError(404, "cc-switch 未初始化")
            if kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            old_data, raw = _read_json_raw(path)
            if revision != hashlib.sha256(raw).hexdigest():
                raise SwitchError(409, "配置已被外部修改，请刷新后重试")
            restored = restore_secret_placeholders(
                parsed, old_data if isinstance(old_data, dict) else {})
            try:
                validate_settings(restored)
                deep_merge({}, restored)
            except ValueError as exc:
                raise SwitchError(400, str(exc)) from exc
            _backup(self.config_dir, path)
            _write_json(path, restored)
            self._clear_summary_cache()
            return {"revision": _raw_digest(path) or _ABSENT}

    def _read_bundled_base(self):
        try:
            data, _ = _read_json_raw(BUNDLED_BASE, missing_message="cc-switch 内置模板缺失")
            data = normalize_settings_env(data)
            validate_settings(data)
        except (SwitchError, ValueError) as exc:
            raise SwitchError(500, "cc-switch 内置模板无效") from exc
        return data

    def _bundled_profiles(self):
        bundled = []
        for name in list_profiles(BUNDLED_PROFILES_DIR):
            path = BUNDLED_PROFILES_DIR / f"{name}.json"
            try:
                data = _read_settings_file(path)
            except SwitchError as exc:
                raise SwitchError(500, "cc-switch 内置模板无效") from exc
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            bundled.append((name, data, _digest_text(text)))
        return bundled

    def _sync_locked(self):
        profiles_dir = self.profile_dir
        _ensure_dir(profiles_dir)
        bundled = self._bundled_profiles()
        try:
            previous = self._read_manifest()
        except SwitchError:
            previous = {"names": [], "hashes": {}}
        managed = {}
        preserved = []
        changed = []
        existing = list_profiles(profiles_dir)
        for name, data, digest in bundled:
            file = profiles_dir / f"{name}.json"
            kind = _file_kind(file)
            if kind is not None and kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            current = None
            if kind == "file":
                try:
                    current = hashlib.sha256(file.read_bytes()).hexdigest()
                except OSError as exc:
                    raise SwitchError(500, "cc-switch 配置文件无法读取") from exc
            if current != digest:
                case_conflict = any(other != name and other.lower() == name.lower()
                                    for other in existing)
                modified = current is not None and current != previous["hashes"].get(name)
                if modified or case_conflict:
                    preserved.append(name)
                    continue
                _write_json(file, data)
                changed.append(name)
            managed[name] = digest
        _write_json(self._manifest_path(),
                    {"version": 2, "profiles": managed})
        self._clear_summary_cache()
        return {"synced": list(managed.keys()), "preserved": preserved,
                "changed": changed}

    def sync(self):
        with self._with_lock():
            return self._sync_locked()

    def init(self, token, base_url, confirm=False, preserve_base_url=False):
        if preserve_base_url and (base_url is None or base_url == ""):
            old = self._read_private_optional()
            if old and isinstance(old.get(URL_KEY), str) and old.get(URL_KEY):
                base_url = old[URL_KEY]
        if base_url is None or base_url == "":
            base_url = "https://api.anthropic.com"
        private = {TOKEN_KEY: token, URL_KEY: base_url}
        try:
            validate_private(private)
        except ValueError as exc:
            raise SwitchError(400, str(exc)) from exc
        bundled_base = self._read_bundled_base()
        with self._with_lock():
            private_path = self.config_dir / "private.json"
            base_path = self.config_dir / "base.json"
            private_kind = _file_kind(private_path)
            if private_kind is not None and private_kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            if private_kind is not None and not confirm:
                raise SwitchError(400, "cc-switch 已初始化；替换凭据需要确认")
            base_kind = _file_kind(base_path)
            if base_kind is None:
                _write_json(base_path, bundled_base)
            elif base_kind != "file":
                raise SwitchError(400, "cc-switch 配置路径不能是符号链接或非普通文件")
            else:
                _read_settings_file(base_path)
            result = self.sync()
            if private_kind is not None:
                _backup(self.config_dir, private_path)
            _write_json(private_path, private)
            self._clear_summary_cache()
        return result["synced"]

    def _check_git_target(self, target):
        target = Path(target)
        cwd = target.parent.parent
        root = cwd
        while True:
            try:
                os.lstat(root / ".git")
                break
            except OSError:
                pass
            parent = root.parent
            if parent == root:
                return
            root = parent
        name = "git.exe" if os.name == "nt" else "git"
        binary = None
        norm_cwd = os.path.normcase(os.path.normpath(str(cwd)))
        for directory in (os.environ.get("PATH") or "").split(os.pathsep):
            if not directory or not os.path.isabs(directory):
                continue
            if os.path.normcase(os.path.normpath(directory)) == norm_cwd:
                continue
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                binary = candidate
                break
        if not binary:
            raise SwitchError(400, "无法验证 Git 保护：未找到 git，拒绝写入项目配置")
        env = {key: value for key, value in os.environ.items()
               if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
        relative = ".claude/settings.local.json"

        def git(*args, allow_unignored=False):
            try:
                proc = subprocess.run([binary, *args], cwd=str(cwd), env=env,
                                      capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SwitchError(400, "无法验证 Git 保护，拒绝写入项目配置") from exc
            if allow_unignored and proc.returncode == 1:
                return ""
            if proc.returncode != 0:
                raise SwitchError(400, "无法验证 Git 保护，拒绝写入项目配置")
            return proc.stdout.decode("utf-8", errors="replace")

        if git("ls-files", "-z", "--", relative):
            raise SwitchError(400, "目标配置已被 Git 跟踪，拒绝写入项目配置")
        if not git("check-ignore", "--", relative, allow_unignored=True):
            raise SwitchError(400, "目标配置未被 Git 忽略，请先加入忽略规则")

    def _apply_profile_locked(self, profile, patch, target, record_state, local,
                              merge_settings=None):
        target = Path(target)
        kind = _file_kind(target)
        if kind is not None and kind != "file":
            raise SwitchError(400, "目标配置路径不能是符号链接或非普通文件")
        exists = kind == "file"
        if exists:
            try:
                current = _read_settings_file(target)
            except SwitchError as exc:
                raise SwitchError(400, "目标配置文件无法读取或格式无效，拒绝覆盖") from exc
        else:
            current = {}
        edited = _clean_managed(current, current.get("_ccSwitchManaged"))
        retained = []
        seen = set()
        patch_env = patch.get("env") if isinstance(patch.get("env"), dict) else {}
        current_env = current.get("env") if isinstance(current.get("env"), dict) else {}
        for key in list(current_env.keys()):
            if (managed_key(key) or key in edited["env"]) and key not in patch_env:
                if key not in seen:
                    retained.append(key)
                    seen.add(key)
        for segments in edited["top"]:
            if not _has_path(patch, segments):
                name = ".".join(segments)
                if name not in seen:
                    retained.append(name)
                    seen.add(name)
        if current.get("model") and not patch.get("model") and "model" not in seen:
            retained.append("model")
            seen.add("model")
        settings = deep_merge(current, patch if merge_settings is None else merge_settings)
        settings["_ccSwitchProfile"] = profile
        settings["_ccSwitchManaged"] = _build_managed(patch)
        backed_up = exists
        backup_path = _backup(self.config_dir, target) if exists else None
        _write_json(target, settings)
        if local:
            try:
                written, _ = _read_json_raw(target)
            except SwitchError as exc:
                raise SwitchError(500, "写入后校验 profile 标记失败") from exc
            if not isinstance(written, dict) or written.get("_ccSwitchProfile") != profile:
                raise SwitchError(500, "写入后校验 profile 标记失败")
        if record_state:
            try:
                _write_json(self.config_dir / "state.json",
                            {"activeProfile": profile})
            except SwitchError:
                pass  # 设置已写入，state.json 缓存失败只影响状态展示
        return backed_up, backup_path, retained

    def apply_global(self, profile, confirm=False, apply_template=False):
        if not confirm:
            raise SwitchError(400, "请先确认目标配置将被整体覆盖")
        try:
            profile = validate_profile_name(profile)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        global_status = self._global_status()
        if not global_status["available"]:
            raise SwitchError(400, global_status["reason"] or "cc-switch 全局配置不可用")
        with self._with_lock():
            merged, patch = load_profile_bundle(self.config_dir, profile)
            backed_up, backup_path, retained = self._apply_profile_locked(
                profile, patch, self.settings_path, record_state=True, local=False,
                merge_settings=merged if apply_template else None)
            result = self.status()
            result.update(
                backed_up=backed_up,
                backup_path=backup_path,
                retained=retained,
                message="全局配置已写入；已有进程未重启，请重新启动 claude 后生效",
            )
            return result

    def apply_local(self, cwd, profile, revision, confirm=False, apply_template=False):
        if not confirm:
            raise SwitchError(400, "请先确认目标配置将被整体覆盖")
        try:
            profile = validate_profile_name(profile)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        global_status = self._global_status()
        if not global_status["available"]:
            raise SwitchError(400, global_status["reason"] or "cc-switch 配置不可用")
        project, target = self._target(cwd)
        with self.operation(str(project)), self._with_lock():
            merged, patch = load_profile_bundle(self.config_dir, profile)
            if revision != self._revision(target):
                raise SwitchError(409, "目标配置已变化，请刷新后重新确认")
            self._check_git_target(target)
            backed_up, backup_path, retained = self._apply_profile_locked(
                profile, patch, target, record_state=False, local=True,
                merge_settings=merged if apply_template else None)
            result = self.status(str(project))
            result.update(
                backed_up=backed_up,
                backup_path=backup_path,
                retained=retained,
                message="local 配置已写入；已有托管进程未重启，请退出后重新托管",
            )
            return result

    def load_env_settings(self, profile):
        try:
            name = validate_profile_name(profile)
        except ValueError as exc:
            raise SwitchError(400, "profile 名称无效") from exc
        if not self._initialized():
            raise SwitchError(400, "cc-switch 未初始化")
        path = self.profile_dir / f"{name}.json"
        kind = _file_kind(path)
        if kind != "file":
            raise SwitchError(400, f"cc-switch profile 不存在或不可用：{name}")
        try:
            _merged, patch = load_profile_bundle(self.config_dir, name)
        except SwitchError as exc:
            if exc.code == 404 or "不存在或不可用" in exc.message:
                raise SwitchError(400, f"cc-switch profile 不存在或不可用：{name}") from exc
            raise
        return patch