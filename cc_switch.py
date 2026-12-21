"""cc-switch 兼容的 Python 实现：合并/校验/脱敏纯逻辑与文件操作。"""
import copy
import hashlib
import json
import math
import os
import re
import shutil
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
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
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


def _read_json(file, missing_message="cc-switch 配置文件不存在"):
    file = Path(file)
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
    directory = Path(profile_dir)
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


def _log_failure(stage, *, returncode=None, error=None, stderr=None):
    """仅记录白名单摘要；CLI 输出和异常原文可能含完整配置与凭据。"""
    fields = [f"[cc-switch] {stage}"]
    if returncode is not None:
        fields.append(f"退出码={returncode}")
    if error is not None:
        fields.append(f"异常类型={type(error).__name__}")
        for key in ("errno", "winerror"):
            value = getattr(error, key, None)
            if isinstance(value, int):
                fields.append(f"{key}={value}")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    if isinstance(stderr, str):
        text = stderr.lower()
        # 只将已知错误映射为固定提示，绝不复制原始匹配内容。
        reasons = (
            (("is not recognized as an internal or external command", "不是内部或外部命令"), "命令无法识别"),
            (("enoent", "no such file or directory"), "文件或命令不存在"),
            (("eacces", "eperm", "permission denied", "access is denied"), "访问被拒绝"),
            (("syntaxerror", "invalid json", "unexpected token"), "配置或脚本解析失败"),
        )
        reason = next((hint for patterns, hint in reasons if any(p in text for p in patterns)),
                      "未识别的 CLI 错误（原始输出已隐藏）")
        fields.append(f"原因={reason}")
    try:
        print("；".join(fields), flush=True)
    except (OSError, ValueError):
        pass  # 诊断输出失败不得覆盖原来的切换错误。


class CCSwitch:
    def __init__(self, claude_dir, home=None):
        self.home = Path(home or Path.home()).resolve()
        self.config_dir = self.home / ".cc-switch"
        self.profile_dir = self.config_dir / "profiles"
        self.settings_path = self.home / ".claude" / "settings.json"
        self.claude_dir = Path(claude_dir).expanduser().resolve()
        # 旧 CLI 逻辑在 Task 3 删除前继续可用
        self.command = "cc-switch"
        self.timeout = 30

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
        if settings.exists() and not settings.is_file():
            raise SwitchError(400, "目标配置必须是普通文件")
        return project, settings

    def _revision(self, target):
        try:
            data = target.read_bytes()
        except FileNotFoundError:
            return _ABSENT
        except OSError as exc:
            raise SwitchError(500, "无法读取目标配置文件") from exc
        return hashlib.sha256(data).hexdigest()

    def _binary(self):
        # 允许管理员显式配置安装命令；默认只查询 PATH，不寻找邻仓代码。
        candidate = self.command
        if candidate == "cc-switch":
            candidate = shutil.which("cc-switch.ps1") or shutil.which("cc-switch")
        else:
            candidate = shutil.which(candidate) if not Path(candidate).is_absolute() else candidate
        return candidate

    def _command_argv(self, binary, profile):
        path = Path(binary)
        suffix = path.suffix.lower()
        if os.name == "nt" and suffix == ".ps1":
            shell = shutil.which("pwsh") or shutil.which("powershell")
            if not shell:
                raise SwitchError(503, "找到 cc-switch，但系统中没有 PowerShell 执行器")
            return [shell, "-NoProfile", "-NonInteractive", "-File", str(path), "local", profile]
        if os.name == "nt" and suffix == ".cmd":
            if any(c in str(path) for c in '&|<>^()%!"'):
                raise SwitchError(503, "cc-switch 安装路径含不安全的命令行字符，请使用 PowerShell shim")
            shell = os.environ.get("COMSPEC", "cmd.exe")
            # 该 .cmd 是 PATH 中解析出的已安装命令，profile 已限于安全文件名。
            # CMD 命令体必须保留双层引号，不能让 subprocess 再按 argv 转义。
            prefix = subprocess.list2cmdline([shell, "/d", "/s", "/c"])
            return f'{prefix} ""{path}" local {profile}"'
        return [str(path), "local", profile]

    def status(self, cwd):
        project, target = self._target(cwd)
        binary = self._binary()
        profiles = []
        model_options = []
        try:
            if self.profile_dir.is_dir():
                profile_files = sorted(
                    (p for p in self.profile_dir.glob("*.json")
                     if p.is_file() and not p.is_symlink() and _NAME.fullmatch(p.stem)),
                    key=lambda p: p.stem,
                )
                if binary:
                    profiles = [p.stem for p in profile_files]
        except OSError:
            profiles = []
        available = self.claude_dir == (self.home / ".claude").resolve()
        reason = None
        if not binary:
            reason = "未安装 cc-switch，无法切换项目配置"
        elif not available:
            reason = "cc-switch 使用默认 ~/.claude；当前 CLAUDE_CONFIG_DIR 不同，已禁用配置切换"
        elif not profiles:
            reason = "cc-switch 未找到可用的 profile"
        current = None
        if target.exists():
            try:
                value = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(value, dict):
                    if isinstance(value.get("_ccSwitchProfile"), str):
                        current = value["_ccSwitchProfile"]
                    env = value.get("env")
                    if isinstance(env, dict):
                        # 仅取当前目录 local 配置，不读取其他 profile 或全局配置的模型。
                        for family in ("Opus", "Sonnet", "Haiku", "Fable"):
                            key = f"{family.upper()}_MODEL"
                            model = env.get(key) if key in env else env.get(f"ANTHROPIC_DEFAULT_{key}")
                            try:
                                model = validate_model(model)
                            except ValueError:
                                continue
                            if model is not None:
                                model_options.append({"name": f"{family}: {model}", "model": model})
            except (OSError, UnicodeError, json.JSONDecodeError):
                pass
        return {"installed": bool(binary), "available": bool(binary and available and profiles),
                "reason": reason, "profiles": profiles, "model_options": model_options,
                "current_profile": current, "target_cwd": str(project), "target_path": str(target),
                "revision": self._revision(target)}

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

    def apply(self, cwd, profile, revision, confirm=False):
        if not confirm:
            raise SwitchError(400, "请先确认目标配置将被整体覆盖")
        if not isinstance(profile, str) or not _NAME.fullmatch(profile):
            raise SwitchError(400, "profile 名称无效")
        project, target = self._target(cwd)
        lock = self.operation(str(project))
        with lock:
            state = self.status(str(project))
            if not state["installed"]:
                raise SwitchError(503, state["reason"])
            if not state["available"]:
                raise SwitchError(400, state["reason"] or "项目配置不可用")
            if profile not in state["profiles"]:
                raise SwitchError(400, "所选 profile 不存在或不可用")
            if not isinstance(revision, str) or revision != state["revision"]:
                raise SwitchError(409, "目标配置已变化，请刷新后重新确认")
            binary = self._binary()
            if not binary:
                raise SwitchError(503, "未安装 cc-switch，无法切换项目配置")
            backup_path = None
            backed_up = target.exists()
            if backed_up:
                try:
                    original = target.read_bytes()
                    backup_dir = self.claude_dir / "claude-sessions" / "backups" / hashlib.sha256(
                        str(target).encode("utf-8", "surrogatepass")).hexdigest()[:16]
                    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    fd, name = tempfile.mkstemp(prefix=time.strftime("%Y%m%d-%H%M%S-"),
                                                suffix=".json", dir=backup_dir)
                    backup_path = Path(name)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(original)
                        stream.flush()
                        os.fsync(stream.fileno())
                except OSError as exc:
                    raise SwitchError(500, "备份原配置失败，未调用 cc-switch") from exc
            try:
                proc = subprocess.run(self._command_argv(binary, profile), cwd=str(project),
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=self.timeout,
                                      text=True, encoding="utf-8", errors="replace", check=False)
            except subprocess.TimeoutExpired as exc:
                _log_failure("执行超时", error=exc)
                raise SwitchError(504, "cc-switch 执行超时；目标配置可能已改变，请刷新核实") from exc
            except OSError as exc:
                _log_failure("无法启动命令", error=exc)
                raise SwitchError(503, "无法运行已安装的 cc-switch 命令") from exc
            if proc.returncode:
                _log_failure("CLI 执行失败", returncode=proc.returncode, stderr=proc.stderr)
                raise SwitchError(500, f"cc-switch 切换失败（退出码 {proc.returncode}，详见服务端日志）；目标配置可能已改变，请刷新核实")
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                _log_failure("目标配置无法读取或解析", error=exc)
                raise SwitchError(500, "cc-switch 已退出，但目标配置无法验证；请刷新核实") from exc
            if not isinstance(data, dict) or data.get("_ccSwitchProfile") != profile:
                _log_failure("目标 profile 不匹配")
                raise SwitchError(500, "cc-switch 已退出，但目标 profile 与请求不一致；请刷新核实")
            result = self.status(str(project))
            result.update(backed_up=backed_up, backup_path=str(backup_path) if backup_path else None,
                          message="local 配置已写入；已有托管进程未重启，请退出后重新托管")
            return result
