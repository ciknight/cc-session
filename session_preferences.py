"""看板独立的会话偏好与整理元数据，不改 Claude 的配置或转录。"""
import json
import os
import re
import tempfile
import threading
import unicodedata
from pathlib import Path


UNSET = object()

# 托管审批五档：询问 / 自动 / 全部允许 / 只读规划 / 自动改文件
APPROVAL_MODES = ("ask", "auto", "full", "plan", "acceptEdits")

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def validate_model(model):
    if model is None:
        return None
    if (not isinstance(model, str) or not model or len(model) > 256
            or model != model.strip() or model.startswith("-")
            or any(unicodedata.category(c).startswith("C") or c.isspace() for c in model)):
        raise ValueError("模型必须为不含空白或控制字符的名称（最多 256 字符），或 null")
    return model


def default_model(args):
    model = None
    for i, arg in enumerate(args):
        if arg == "--model" and i + 1 < len(args):
            model = args[i + 1]
        elif arg.startswith("--model="):
            model = arg.split("=", 1)[1]
    return model


def default_effort(args):
    effort = None
    for i, arg in enumerate(args):
        if arg == "--effort" and i + 1 < len(args):
            effort = args[i + 1]
        elif arg.startswith("--effort="):
            effort = arg.split("=", 1)[1]
    return effort if effort in EFFORT_LEVELS else None


def _replace_arg(args, name, value):
    """剥掉 args 里已有的 --name / --name=value 后追加覆盖值；不修改原列表。"""
    result = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == name:
            i += 2
            continue
        if not arg.startswith(name + "="):
            result.append(arg)
        i += 1
    return result + [name + "=" + value]


def model_args(args, model):
    if model is None:
        return list(args)
    return _replace_arg(args, "--model", validate_model(model))


def validate_effort(level):
    """effort 接口值：low / medium / high / xhigh / max；default 规范化为 None（模型默认）。"""
    if level == "default":
        return None
    if level not in EFFORT_LEVELS:
        raise ValueError("effort 必须是 low / medium / high / xhigh / max / default")
    return level


def effort_args(args, effort):
    """有档位时剥掉用户自带的 --effort 再追加，模式与 model_args 一致。"""
    if effort is None:
        return list(args)
    return _replace_arg(args, "--effort", validate_effort(effort))


def _atomic_json_dump(path, payload, prefix, suffix=".tmp"):
    """原子写 JSON：同目录临时文件 + fsync + replace。

    主流程失败时清理临时文件；清理本身失败不能掩盖原始异常。
    """
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass


class _MapPreferences:
    """sid -> 单值偏好的共用实现：加载校验、原子保存与 bind/touched 语义。

    子类声明 field/prefix/suffix 与错误文案，并提供 _record_valid（加载时
    单条记录校验）和 _validate（set/bind 时的值校验）。
    """

    field = ""
    prefix = ""
    suffix = ".tmp"
    load_error = ""
    save_error = ""
    record_error = ""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.values = {}
        self.touched = set()
        self.error = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("version") != 1
                    or not isinstance(data.get(self.field), dict)):
                raise ValueError("格式或版本不支持")
            for sid, value in data[self.field].items():
                if not isinstance(sid, str) or not self._record_valid(value):
                    raise ValueError(self.record_error)
            self.values = data[self.field]
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.error = self.load_error

    @staticmethod
    def _record_valid(value):
        raise NotImplementedError

    @staticmethod
    def _validate(value):
        raise NotImplementedError

    def get(self, sid):
        with self.lock:
            return self.values.get(sid)

    def set(self, sid, value):
        value = self._validate(value)
        with self.lock:
            self._save(sid, value)
            self.touched.add(sid)
        return value

    def bind(self, sid, value):
        """新会话拿到 sid 后关联首轮选择，不覆盖随后手动保存的选择。"""
        with self.lock:
            if sid not in self.values and sid not in self.touched and value is not None:
                self._save(sid, self._validate(value))

    def _save(self, sid, value):
        if self.error:
            raise ValueError(self.error)
        updated = dict(self.values)
        if value is None:
            updated.pop(sid, None)
        else:
            updated[sid] = value
        try:
            _atomic_json_dump(self.path, {"version": 1, self.field: updated},
                              self.prefix, self.suffix)
        except OSError as exc:
            raise ValueError(self.save_error) from exc
        self.values = updated


def validate_metadata_patch(patch):
    """校验整理字段的局部更新，返回独立的规范化副本。"""
    if (not isinstance(patch, dict) or not patch
            or set(patch) - {"alias", "pinned", "archived"}):
        raise ValueError("会话元数据必须为仅含 alias / pinned / archived 的非空对象")
    normalized = dict(patch)
    if "alias" in normalized:
        alias = normalized["alias"]
        if alias is not None:
            # 先拒绝控制字符，避免换行、制表符被 strip 静默清除。
            if (not isinstance(alias, str)
                    or any(unicodedata.category(c).startswith("C") for c in alias)):
                raise ValueError("别名必须为不含控制字符的字符串，或 null")
            alias = alias.strip()
            if len(alias) > 120:
                raise ValueError("别名最多 120 字符")
            normalized["alias"] = alias or None
    for field in ("pinned", "archived"):
        if field in normalized and type(normalized[field]) is not bool:
            raise ValueError("pinned / archived 必须为布尔值")
    return normalized


class PreferenceStoreError(ValueError):
    """本地偏好文件不可读或不可写；区别于请求参数错误，HTTP 层应返回 5xx。"""


MAX_STARRED_PROJECTS = 1000


def validate_project_path(cwd):
    """项目路径：非空、无控制字符、首尾无空白；不校验目录当前是否仍存在。

    星标只按看板展示的项目路径字符串匹配；项目暂时没有会话时保留记录，
    重新出现后自动恢复置顶。
    """
    if (not isinstance(cwd, str) or not cwd or len(cwd) > 4096
            or cwd != cwd.strip()
            or any(unicodedata.category(c).startswith("C") for c in cwd)):
        raise ValueError("项目路径必须为不含控制字符的字符串（最多 4096 字符）")
    return cwd


class ProjectStars:
    """按项目路径保存星标，侧栏把星标项目排在最上面。

    存储与 SessionMetadata 一致：整文件校验通过才加载，写入走原子替换；
    读取失败的存储拒绝写入，避免用内存空表覆盖损坏但可修复的文件。
    `revision` 随每次实际变更单调递增，客户端据此丢弃乱序到达的旧列表。
    旧版本文件没有 revision 字段时按 0 读取。
    """

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.starred = []
        self.revision = 0
        self.error = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or type(data.get("version")) is not int
                    or data["version"] != 1 or not isinstance(data.get("starred"), list)):
                raise ValueError("格式或版本不支持")
            revision = data.get("revision", 0)
            if type(revision) is not int or revision < 0:
                raise ValueError("revision 无效")
            seen = set()
            starred = []
            for cwd in data["starred"]:
                validate_project_path(cwd)
                if cwd in seen:
                    raise ValueError("项目路径重复")
                seen.add(cwd)
                starred.append(cwd)
            if len(starred) > MAX_STARRED_PROJECTS:
                raise ValueError("星标项目过多")
            self.starred = starred
            self.revision = revision
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.error = "项目星标文件无法读取或格式损坏，请先修复或移走该文件"

    def list(self):
        with self.lock:
            return list(self.starred)

    def snapshot(self):
        """返回同一时刻的 (星标列表, revision)，避免分两次读取时被写入打断。"""
        with self.lock:
            return list(self.starred), self.revision

    def set(self, cwd, starred):
        """设置单个项目的星标状态。

        返回 (规范化路径, 最新星标列表, revision, 是否实际改变)。未改变时不写文件、
        不推进 revision。
        """
        cwd = validate_project_path(cwd)
        if type(starred) is not bool:
            raise ValueError("starred 必须为布尔值")
        with self.lock:
            if self.error:
                raise PreferenceStoreError(self.error)
            if (cwd in self.starred) == starred:
                return cwd, list(self.starred), self.revision, False
            updated = [p for p in self.starred if p != cwd]
            if starred:
                if len(updated) >= MAX_STARRED_PROJECTS:
                    raise ValueError(f"星标项目最多 {MAX_STARRED_PROJECTS} 个")
                updated.append(cwd)
            revision = self.revision + 1
            try:
                _atomic_json_dump(self.path, {"version": 1, "starred": updated,
                                              "revision": revision},
                                  "project-stars-")
            except OSError as exc:
                raise PreferenceStoreError(
                    "项目星标保存失败，请检查目录权限或磁盘空间") from exc
            # 写入成功后才发布新状态
            self.starred = updated
            self.revision = revision
            return cwd, list(self.starred), revision, True


class SessionMetadata:
    """按会话保存别名、置顶与归档，版本与字段一起原子持久化。"""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.sessions = {}
        self.error = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or type(data.get("version")) is not int
                    or data["version"] != 1 or not isinstance(data.get("sessions"), dict)):
                raise ValueError("格式或版本不支持")
            loaded = {}
            for sid, record in data["sessions"].items():
                if (not isinstance(sid, str) or not isinstance(record, dict)
                        or set(record) != {"alias", "pinned", "archived", "revision"}
                        or type(record["revision"]) is not int or record["revision"] < 0):
                    raise ValueError("会话元数据记录无效")
                fields = validate_metadata_patch({key: record[key]
                                                  for key in ("alias", "pinned", "archived")})
                loaded[sid] = dict(fields, revision=record["revision"])
            # 整个文件校验通过才加载，坏记录不能造成部分读取后覆盖原文件。
            self.sessions = loaded
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.error = "会话元数据文件无法读取或格式损坏，请先修复或移走该文件"

    def _snapshot(self, sid):
        record = self.sessions.get(sid, {})
        return {"alias": record.get("alias"), "pinned": record.get("pinned", False),
                "archived": record.get("archived", False),
                "metadata_revision": record.get("revision", 0)}

    def get(self, sid):
        with self.lock:
            return self._snapshot(sid)

    def update(self, sid, patch):
        normalized = validate_metadata_patch(patch)
        with self.lock:
            if self.error:
                raise ValueError(self.error)
            current = self._snapshot(sid)
            record = {key: current[key] for key in ("alias", "pinned", "archived")}
            record.update(normalized)
            record["revision"] = current["metadata_revision"] + 1
            updated = dict(self.sessions)
            updated[sid] = record
            try:
                _atomic_json_dump(self.path, {"version": 1, "sessions": updated},
                                  "metadata-")
            except OSError as exc:
                raise ValueError("会话元数据保存失败，请检查目录权限或磁盘空间") from exc
            # 写入成功后才发布新状态；全部恢复默认也保留递增版本。
            self.sessions = updated
            return self._snapshot(sid)


class ModelPreferences(_MapPreferences):
    field = "models"
    prefix = "preferences-"
    load_error = "模型偏好文件无法读取或格式损坏，请先修复或移走该文件"
    save_error = "模型偏好保存失败，请检查目录权限或磁盘空间"
    record_error = "会话模型记录无效"

    @staticmethod
    def _record_valid(value):
        try:
            return validate_model(value) is not None
        except ValueError:
            return False

    _validate = staticmethod(validate_model)


class EffortPreferences(_MapPreferences):
    """看板独立的托管思考档位；spawn 带 --effort，使重托管后保持。"""

    field = "efforts"
    prefix = "efforts-"
    load_error = "思考档位文件无法读取或格式损坏，请先修复或移走该文件"
    save_error = "思考档位保存失败，请检查目录权限或磁盘空间"
    record_error = "思考档位记录无效"

    @staticmethod
    def _record_valid(value):
        return value in EFFORT_LEVELS

    @staticmethod
    def _validate(level):
        if level is not None and level not in EFFORT_LEVELS:
            raise ValueError("思考档位必须是 low / medium / high / xhigh / max，或 null")
        return level


class ApprovalPreferences(_MapPreferences):
    """看板独立的托管审批模式，不修改 Claude 配置或转录。"""

    field = "approvals"
    prefix = "approvals-"
    load_error = "审批模式文件无法读取或格式损坏，请先修复或移走该文件"
    save_error = "审批模式保存失败，请检查目录权限或磁盘空间"
    record_error = "审批模式记录无效"

    @staticmethod
    def _record_valid(value):
        return value in APPROVAL_MODES

    @staticmethod
    def _validate(mode):
        if mode not in APPROVAL_MODES:
            raise ValueError("审批模式必须是 ask / auto / full / plan / acceptEdits")
        return mode

    def get(self, sid, default="full"):
        with self.lock:
            # 偏好不可读不等于从未设置。详情保守展示，恢复托管另行拒绝并提示修复。
            if self.error:
                return "ask"
            return self.values.get(sid, default)


PROFILE_NAME_ERROR = (
    "profile 名称必须为 1-120 个字母、数字、下划线开头，可含字母、数字、下划线、点或连字符，"
    "不能以点结尾，也不能是 Windows 保留名"
)
_RESERVED_PROFILE_NAME = re.compile(
    r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|\Z)", re.IGNORECASE)


def _profile_char_valid(char, first):
    category = unicodedata.category(char)
    if category.startswith(("L", "N")) or char == "_":
        return True
    return not first and char in ".-"


def validate_profile_name(name):
    """与 cc-switch validateProfileName 对齐：禁止路径、尾部点和 Windows 保留名。"""
    if (not isinstance(name, str) or not 1 <= len(name) <= 120
            or not _profile_char_valid(name[0], True)
            or any(not _profile_char_valid(char, False) for char in name[1:])
            or name.endswith(".")
            or _RESERVED_PROFILE_NAME.match(name)):
        raise ValueError(PROFILE_NAME_ERROR)
    return name


class ProfilePreferences(_MapPreferences):
    """会话级 profile 覆盖；None 表示跟随项目默认，不写入存储。"""

    field = "profiles"
    prefix = "profile-preferences-"
    load_error = "profile 偏好文件无法读取或格式损坏，请先修复或移走该文件"
    save_error = "profile 偏好保存失败，请检查目录权限或磁盘空间"
    record_error = "会话 profile 记录无效"

    @staticmethod
    def _record_valid(value):
        if value is None:
            return False
        try:
            validate_profile_name(value)
            return True
        except ValueError:
            return False

    @staticmethod
    def _validate(value):
        if value is None:
            return None
        return validate_profile_name(value)


def default_project_key(cwd):
    """项目默认配置的存储键：规范化绝对路径，Windows 上大小写不敏感。"""
    cwd = validate_project_path(cwd)
    return os.path.normcase(os.path.normpath(str(Path(cwd).expanduser().resolve())))


class CCSwitchProjectPreferences:
    """按项目根保存默认 profile 与模型（只存名称/ID，不存凭据）。"""

    load_error = "cc-switch 项目配置文件无法读取或格式损坏，请先修复或移走该文件"
    save_error = "cc-switch 项目配置保存失败，请检查目录权限或磁盘空间"

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.projects = {}
        self.error = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or type(data.get("version")) is not int
                    or data["version"] != 1 or not isinstance(data.get("projects"), dict)):
                raise ValueError("格式或版本不支持")
            loaded = {}
            for key, record in data["projects"].items():
                if not isinstance(key, str) or not key:
                    raise ValueError("项目路径无效")
                validate_project_path(key)
                if (not isinstance(record, dict)
                        or set(record) != {"profile", "model"}):
                    raise ValueError("项目配置记录无效")
                profile = record["profile"]
                if profile is not None:
                    profile = validate_profile_name(profile)
                model = validate_model(record["model"])
                loaded[key] = {"profile": profile, "model": model}
            self.projects = loaded
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.error = self.load_error

    def get(self, cwd):
        key = default_project_key(cwd)
        with self.lock:
            record = self.projects.get(key)
            if record is None:
                return None
            return {"profile": record["profile"], "model": record["model"]}

    def set(self, cwd, profile=UNSET, model=UNSET):
        key = default_project_key(cwd)
        if profile is not UNSET and profile is not None:
            profile = validate_profile_name(profile)
        if model is not UNSET and model is not None:
            model = validate_model(model)
        with self.lock:
            if self.error:
                raise PreferenceStoreError(self.error)
            current = self.projects.get(key) or {"profile": None, "model": None}
            new_profile = current["profile"] if profile is UNSET else profile
            new_model = current["model"] if model is UNSET else model
            if new_profile == current["profile"] and new_model == current["model"]:
                return {"profile": new_profile, "model": new_model}
            updated = dict(self.projects)
            if new_profile is None and new_model is None:
                updated.pop(key, None)
            else:
                updated[key] = {"profile": new_profile, "model": new_model}
            try:
                _atomic_json_dump(self.path, {"version": 1, "projects": updated},
                                  "cc-switch-projects-")
            except OSError as exc:
                raise PreferenceStoreError(self.save_error) from exc
            self.projects = updated
            return {"profile": new_profile, "model": new_model}
