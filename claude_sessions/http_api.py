"""HTTP/SSE 层：REST 路由、AskUserQuestion hook 回调、SSE 事件流与静态资源。"""
import hmac
import io
import itertools
import json
import math
import os
import queue
import secrets
import threading
import time
from collections import Counter
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote, unquote

from jinja2 import Environment, FileSystemLoader, select_autoescape

from session_preferences import (EFFORT_LEVELS, PreferenceStoreError, UNSET,
                                 default_effort as default_cli_effort,
                                 default_model as default_cli_model, validate_metadata_patch)
from cc_switch import SwitchError

from . import cc_launch, config, fileview, system, tool_tasks, util
from .secret_display import mask_text
from .commands import scan_slash_commands
from .interactions import Interaction
from .transcript import (_align_line_start, _parse_message_chunk, _absorb_orphan_tool_parts,
                         read_tool_result)
from .util import path_is_within

_jinja = Environment(
    loader=FileSystemLoader(str(config.TEMPLATE_DIR)),
    autoescape=select_autoescape(["html"]),
)

# 会话内容是按展示打码后的副本给出的，且随新事件实时变化：不让代理/浏览器缓存
_NO_STORE = (("Cache-Control", "no-store"),)


def decode_url_path(path):
    """逐段解码请求路径中的百分号转义。

    前端用 encodeURIComponent 拼接会话 ID，子代理 ID 里的 ``::`` 会变成
    ``%3A%3A``；不还原就按编码后的字符串查会话，永远 404。逐段解码后再
    交给路由切分：编码的 ``%2F`` 只会变成额外路径段、查不到任何会话，
    不会绕过 ``ensure_subagent`` 的字符校验。query 仍交给 parse_qs。
    """
    if "%" not in path:
        return path
    return "/".join(unquote(seg) for seg in path.split("/"))


def _project_roots(mon):
    """锁内取一次项目映射并归一化；单测假对象或读取失败时返回 {}。"""
    project_map = getattr(mon, "project_map", None)
    if not callable(project_map):
        return {}
    lock = getattr(mon, "lock", None)
    try:
        if lock is not None:
            with lock:
                pmap = project_map()
        else:
            pmap = project_map()
    except Exception:
        return {}
    return cc_launch.normalized_project_map(pmap)


def _project_root_cwd(mon, cwd, roots=None):
    """项目根目录：优先按看板的 project_map 归并；假对象或无归并时退回 util 规则。"""
    if not isinstance(cwd, str) or not cwd:
        return ""
    try:
        root = cc_launch.project_root_cwd(mon, cwd, roots=roots)
    except (AttributeError, TypeError, ValueError, OSError):
        root = ""
    return root or util.project_root(cwd) or cwd


def _project_cc_record(mon, cwd, roots=None):
    """项目默认 cc-switch 记录；属性缺失（旧调用/单测假对象）或读取失败时返回 None。"""
    project_cc = getattr(mon, "project_cc", None)
    if project_cc is None:
        return None
    root = _project_root_cwd(mon, cwd, roots=roots)
    if not root:
        return None
    try:
        record = project_cc.get(root)
    except (AttributeError, TypeError, ValueError, OSError):
        return None
    return record if isinstance(record, dict) else None


def _effective_profile_name(mon, sid, cwd, roots=None):
    """会话覆盖 → 项目默认；不静默回退其他 profile（缺失时名字仍保留供投影标记）。"""
    if getattr(mon, "profiles", None) is None:
        return None
    try:
        name = cc_launch.effective_profile(mon, sid, cwd, roots=roots)
    except (AttributeError, TypeError, ValueError, OSError):
        return None
    return name if isinstance(name, str) and name else None


def _profile_summary(mon, name):
    """生效 profile 的脱敏摘要；不存在或不可用时返回 None（不向上抛凭据相关信息）。"""
    if not name:
        return None
    try:
        summary = mon.cc_switch.profile_summary(name)
    except (SwitchError, ValueError, OSError, AttributeError, TypeError):
        return None
    return summary if isinstance(summary, dict) else None


def _profile_default_model(summary):
    value = (summary or {}).get("default_model")
    return value if isinstance(value, str) and value else None


def _profile_default_effort(summary):
    value = (summary or {}).get("default_effort")
    return value if value in EFFORT_LEVELS else None


_PROFILE_SENTINELS = {"(modified)", "(mixed)", "(unknown)"}


def _status_default_profile(status):
    """从 cc-switch status 取当前实际生效的 profile 名（全局/项目/本地设置层）。"""
    if not isinstance(status, dict):
        return None
    view = status.get("global_view")
    if isinstance(view, dict):
        name = view.get("profile")
        if isinstance(name, str) and name and name not in _PROFILE_SENTINELS:
            return name
    current = status.get("current_profile")
    if isinstance(current, str) and current:
        return current
    return None


def default_profile_name(mon, cwd, project_profile=None):
    """界面「项目默认」选项展示的 profile：项目默认优先，未设置时回退当前生效配置。"""
    if isinstance(project_profile, str) and project_profile:
        return project_profile
    switch = getattr(mon, "cc_switch", None)
    if switch is None:
        return None
    try:
        active = getattr(switch, "active_profile", None)
        if callable(active):
            name = active(cwd)
            return name if isinstance(name, str) and name else None
        return _status_default_profile(switch.status(cwd))
    except (AttributeError, TypeError, ValueError, OSError, SwitchError):
        return None


def cc_projection(mon, sid, cwd, roots=None):
    """列表/详情共用的 cc-switch 投影；不包含任何凭据或配置原文。"""
    profiles = getattr(mon, "profiles", None)
    selected_profile = None
    if profiles is not None and sid:
        try:
            selected_profile = profiles.get(sid)
        except (AttributeError, TypeError, ValueError):
            selected_profile = None
    if not isinstance(selected_profile, str):
        selected_profile = None
    effective_profile = _effective_profile_name(mon, sid, cwd, roots=roots)
    record = _project_cc_record(mon, cwd, roots=roots)
    project_profile = record.get("profile") if record else None
    project_model = record.get("model") if record else None
    if not isinstance(project_profile, str):
        project_profile = None
    if not isinstance(project_model, str):
        project_model = None
    summary = _profile_summary(mon, effective_profile) if effective_profile else None
    missing = bool(effective_profile) and summary is None
    return {
        "selected_profile": selected_profile,
        "effective_profile": effective_profile,
        "effective_profile_missing": missing,
        "project_profile": project_profile,
        "project_model": project_model,
        "profile_default_model": None if missing else _profile_default_model(summary),
        "profile_effort": None if missing else _profile_default_effort(summary),
    }


def _cc_switch_payload(mon, cwd=None):
    """GET /cc-switch 的响应：全局 status（含掩码凭据）+ claude_args 默认 + 项目默认层。"""
    status = mon.cc_switch.status(cwd or None)
    payload = {
        **status,
        "default_model": default_cli_model(mon.claude_args),
        "default_effort": default_cli_effort(mon.claude_args),
        "project_profile": None,
        "project_model": None,
        "default_profile": _status_default_profile(status),
        "project_default_model": None,
        "project_default_effort": None,
    }
    if cwd:
        roots = _project_roots(mon)
        record = _project_cc_record(mon, cwd, roots=roots)
        project_profile = record.get("profile") if record else None
        project_model = record.get("model") if record else None
        if not isinstance(project_profile, str):
            project_profile = None
        if not isinstance(project_model, str):
            project_model = None
        summary = _profile_summary(mon, project_profile) if project_profile else None
        profile_model = _profile_default_model(summary)
        profile_effort = _profile_default_effort(summary)
        payload.update({
            "project_profile": project_profile,
            "project_model": project_model,
            "default_profile": project_profile or _status_default_profile(status),
            "project_default_model": (project_model or profile_model
                                      or default_cli_model(mon.claude_args)),
            "project_default_effort": profile_effort or default_cli_effort(mon.claude_args),
        })
    return payload


def active_model(mon, sid, fallback=None, cwd=None, roots=None):
    """当前实际生效/选用的模型：托管进程的 process_model 优先，
    其次会话覆盖、项目默认模型、生效 profile 默认模型，最后回退最近回复的模型。"""
    h = mon.hosted_by_sid.get(sid)
    if h and h.alive() and getattr(h, "process_model", None):
        return h.process_model
    selected = mon.preferences.get(sid)
    if selected is not None:
        return selected
    record = _project_cc_record(mon, cwd, roots=roots)
    if record:
        model = record.get("model")
        if isinstance(model, str) and model:
            return model
    profile = _effective_profile_name(mon, sid, cwd, roots=roots)
    if profile:
        model = _profile_default_model(_profile_summary(mon, profile))
        if model:
            return model
    return fallback


def default_model_value(mon, sid, detail, cwd=UNSET, roots=None):
    """「默认」模型选择实际对应的模型，供界面在默认项括号中展示。"""
    selected = mon.preferences.get(sid)
    if cwd is UNSET:
        cwd = (detail or {}).get("cwd")
    if selected is None:
        record = _project_cc_record(mon, cwd, roots=roots)
        if record:
            model = record.get("model")
            if isinstance(model, str) and model:
                return model
        profile = _effective_profile_name(mon, sid, cwd, roots=roots)
        if profile:
            model = _profile_default_model(_profile_summary(mon, profile))
            if model:
                return model
        h = mon.hosted_by_sid.get(sid)
        if h and h.alive():
            value = getattr(h, "applied_model", None) or getattr(h, "init_model", None)
            if isinstance(value, str) and value:
                return value
    configured = default_cli_model(mon.claude_args)
    if configured:
        return configured
    if selected is None:
        return (detail or {}).get("model") or None
    return None


def default_effort_value(mon, sid, cwd=None, roots=None):
    """返回 (默认思考档位, 是否已知)；已从 CLI 得知 effort 为 null 时也算已知。"""
    selected = mon.efforts.get(sid)
    h = mon.hosted_by_sid.get(sid)
    if selected is None:
        profile = _effective_profile_name(mon, sid, cwd, roots=roots)
        if profile:
            effort = _profile_default_effort(_profile_summary(mon, profile))
            if effort:
                return effort, True
        if h and h.alive() and getattr(h, "applied_effort_known", False):
            effort = getattr(h, "applied_effort", None)
            return (effort if effort in EFFORT_LEVELS else None), True
    configured = default_cli_effort(mon.claude_args)
    if configured:
        return configured, True
    return None, False


def merge_hosted_retry(mon, sid, detail):
    """把托管进程 stdout 的 api_retry 合并进详情。

    转录里的 system/api_error 通常晚于 stdout 帧落盘；这里取两者较新的记录，
    让网页在模型服务开始重试时就能看到提示，而不是等下一行转录。
    """
    h = mon.hosted_by_sid.get(sid)
    if not (h and h.alive()):
        return
    retry = getattr(h, "last_api_retry", None)
    if not isinstance(retry, dict):
        return
    ts = retry.get("ts")
    if not isinstance(ts, (int, float)) or util.now_ts() - ts > 180:
        return
    current = detail.get("last_api_error") or {}
    if isinstance(current.get("ts"), (int, float)) and current["ts"] > ts:
        return
    # 回合已在这次重试之后结束（成功或失败）：旧重试记录只留作诊断，
    # 不再当作“正在重试”展示；失败终态会由转录里的错误记录接管。
    turn_end = detail.get("last_turn_end_at")
    if isinstance(turn_end, (int, float)) and turn_end >= ts:
        return
    data = util.api_error_fields({
        "error": retry.get("error"),
        "error_status": retry.get("error_status"),
        "attempt": retry.get("attempt"),
        "max_retries": retry.get("max_retries"),
    }, text_transform=mask_text)
    detail["last_api_error"] = {"ts": ts, **data}


def _stream_snapshot(h):
    """在同一个托管锁内取流式文本、版本及其所属 job，避免回合交接时错配。

    文本已经是打码后的安全前缀；revision 让前端按版本对账（较短/为空的新帧
    也能覆盖旧显示），不能用长度猜新旧。
    """
    if not h:
        return None, "", None
    with getattr(h, "ready", nullcontext()):
        job = getattr(h, "stream_job", None)
        return ((job.get("id") if job else None), getattr(h, "stream_text", ""),
                getattr(h, "stream_revision", None))


def _payload_bytes(value):
    """估算缓存 payload 大小；字符串取长度，避免为大图片再做一次编码/序列化。"""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_payload_bytes(v) for v in value.values())
    if isinstance(value, list):
        return sum(_payload_bytes(v) for v in value)
    return 0


def _read_message_window(path, st, before, include_sidechain):
    """持每文件锁更新消息缓存。身份变化、等长改写或已读边界不一致时换代。"""
    with open(path, "rb") as f:
        # 原子脱敏可能在路径 stat 和打开之间换文件，身份必须取自实际读取的句柄。
        stat = os.fstat(f.fileno())
        size = stat.st_size
        identity = (stat.st_dev, stat.st_ino)
        mtime = stat.st_mtime_ns
        if st and (identity != st["identity"] or size < st["off"]
                   or (size == st["off"] and mtime != st["mtime"])):
            st = None
        if st and st["tail"]:
            # 截断后重新长到旧 offset 以上，看起来也像追加。即使时间戳精度
            # 不够，同大小的小文件改写也能靠已读边界识别。
            n = len(st["tail"])
            f.seek(st["off"] - n)
            if f.read(n) != st["tail"]:
                st = None
        if st is None:
            base = _align_line_start(f, size - config.MSG_TAIL_BYTES, size)
            st = {"base": base, "off": base, "buf": b"", "msgs": [], "tools": {}, "bytes": 0,
                  "identity": identity, "mtime": mtime, "tail": b"", "generation": secrets.token_hex(12)}
        changed = size != st["off"]
        if changed:
            f.seek(st["off"])
            raw = f.read()
            msgs, st["buf"] = _parse_message_chunk(
                st["buf"] + raw, st["tools"], include_sidechain, base=st["off"] - len(st["buf"]))
            st["msgs"].extend(msgs)
            st["off"] += len(raw)
            # stat 和 read 之间刚好追加时，读出的末尾可能已经超过最初的 size。
            st["mtime"] = os.fstat(f.fileno()).st_mtime_ns if st["off"] > size else mtime
            sample = config.SCAN_TAIL_SAMPLE_BYTES
            st["tail"] = (st["tail"] + raw[-sample:])[-sample:]
        shift = 0
        if before == 0 and st["base"] > 0:
            # 向前翻页时独立结果/备注并入新加载的工具条目。shift 是吸收后的净位移。
            changed = True
            total_before = len(st["msgs"])
            for _ in range(32):
                new_base = _align_line_start(f, st["base"] - config.MSG_CHUNK_BYTES, st["base"])
                if new_base >= st["base"]:
                    break
                f.seek(new_base)
                data = f.read(st["base"] - new_base)
                chunk_tools = {}
                chunk_msgs, _ = _parse_message_chunk(data, chunk_tools, include_sidechain, base=new_base)
                if chunk_tools:
                    st["msgs"], _ = _absorb_orphan_tool_parts(st["msgs"], chunk_tools)
                st["msgs"] = chunk_msgs + st["msgs"]
                st["tools"].update(chunk_tools)
                before += len(chunk_msgs)
                st["base"] = new_base
                if chunk_msgs or new_base == 0:
                    break
            shift = len(st["msgs"]) - total_before
        if changed:
            st["bytes"] = _payload_bytes(st["msgs"]) + len(st["buf"])
    return st, before, shift


def _project_secret_scope(mon, project):
    """只采集监控已经登记的文件；不根据请求路径枚举磁盘。"""
    from .secret_report import project_contains, valid_sid

    limit = config.SECRET_SCAN_ENTRY_LIMIT
    with mon.lock:
        incomplete = mon.scan_thread is not None and not mon.first_scan_done
        rows = [(s.path, s.id, s.cwd, s.last_event_ts, s.is_subagent, s.backfilling)
                for s in itertools.islice(mon.sessions.values(), limit + 1)]
    # 与项目看板用相同归并键，但另用原生路径组件约束文件的实际范围。
    if not project_contains(project, project):
        return None
    if len(rows) > limit:
        return [], set(), {}, True
    best = {}
    copies = Counter()
    for row in rows:
        _path, sid, _cwd, ts, _agent, _filling = row
        copies[sid] += 1
        if sid not in best or ts > best[sid][3]:
            best[sid] = row
    pmap = _report_project_map(cwd for _, _, cwd, _, _, _ in rows if cwd)
    if not any(not row[4] and row[2] and pmap.get(util.project_root(row[2])) == project
               and project_contains(project, row[2]) for row in best.values()):
        return None
    paths = []
    linkable = set()
    unknown_dirs = set()
    registered_agents = {}
    for path, sid, cwd, _ts, agent, filling in rows:
        if agent:
            registered_agents.setdefault(sid, []).append(path)
            continue
        if not cwd:
            unknown_dirs.add(path.parent)
            continue
        if pmap.get(util.project_root(cwd)) != project:
            continue
        if not project_contains(project, cwd):
            incomplete = True
            continue
        if filling:
            incomplete = True
        paths.append(path)
        if copies[sid] == 1 and valid_sid(sid):
            linkable.add(sid)
    return paths, linkable, registered_agents, incomplete or any(p.parent in unknown_dirs for p in paths)


def _report_project_map(cwds):
    """同 Monitor.project_map 的归并口径；逐段找最外层，避免请求触发项目间两两比较。"""
    roots = {util.project_root(cwd) for cwd in cwds}
    normalized = {cwd: cwd.replace("\\", "/").rstrip("/").lower() for cwd in roots}
    by_path = {}
    for cwd in normalized:
        by_path.setdefault(normalized[cwd], cwd)
    result = {}
    for cwd, norm in normalized.items():
        ancestor = None
        for offset, char in enumerate(norm):
            if char == "/" and norm[:offset] in by_path:
                ancestor = by_path[norm[:offset]]
                break
        result[cwd] = ancestor if ancestor is not None else cwd
    return result


def _project_key_valid(project):
    return (isinstance(project, str) and 0 < len(project) <= 4096 and "\x00" not in project
            and Path(project).is_absolute() and Path(project).parent != Path(project))


def _scoped_session(mon, sid, project, *, keep_content):
    """报告链接失败关闭：只使用本请求已核验归属的快照。"""
    from .secret_report import (checked_transcript_identity, project_contains,
                                read_scoped_snapshot, valid_sid)

    if not valid_sid(sid) or not _project_key_valid(project) or not project_contains(project, project):
        return 400, None, None
    parent_id, sep, agent = sid.partition("::")

    def choose(allow_missing_agent):
        if len(mon.sessions) > config.SECRET_SCAN_ENTRY_LIMIT:
            return 503, None, None
        parents = [s for s in mon.sessions.values() if s.id == parent_id and not s.is_subagent]
        if len(parents) > 1:
            return 409, None, None
        if not parents:
            return 404, None, None
        parent = parents[0]
        if not parent.cwd or not project_contains(project, parent.cwd):
            return 404, None, None
        pmap = _report_project_map(s.cwd for s in mon.sessions.values() if s.cwd)
        if pmap.get(util.project_root(parent.cwd)) != project:
            return 404, None, None
        if not sep:
            return 200, parent, parent
        matches = [s for s in mon.sessions.values() if s.id == sid]
        expected = parent.path.parent / parent.id / "subagents" / f"{agent}.jsonl"
        if len(matches) > 1 or (matches and matches[0].path != expected):
            return 409, None, None
        if matches:
            child = matches[0]
            if child.cwd and not project_contains(project, child.cwd):
                return 404, None, None
            return 200, child, parent
        return (200 if allow_missing_agent else 404), None, parent

    with mon.lock:
        code, sess, parent = choose(True)
        parent_stamp = parent.file_stamp if parent else None
    if code != 200:
        return code, None, None
    if not parent_stamp:
        return 409, None, None
    try:
        target = parent.path if not sep else parent.path.parent / parent.id / "subagents" / f"{agent}.jsonl"
        if sep:
            read_scoped_snapshot(config.CLAUDE_DIR, parent.path, project, parent_stamp[:2], keep_content=False)
        identity = checked_transcript_identity(config.CLAUDE_DIR, target)
        if sess is not None and (not sess.file_stamp or identity != sess.file_stamp[:2]):
            return 409, None, None
        snapshot = read_scoped_snapshot(config.CLAUDE_DIR, target, project, identity, keep_content=keep_content)
        if sess is None:
            # 不用 ensure_subagent 的跨目录兜底。先核验子文件，才允许按确切路径懒加载。
            mon._scan_path(target, sid, parent.id, True)
        with mon.lock:
            code, current, current_parent = choose(False)
            stamp = current.file_stamp if current else None
        if code != 200:
            return code, None, None
        if (current_parent is not parent or (sess is not None and current is not sess)
                or not stamp or stamp[:2] != identity):
            return 409, None, None
    except FileNotFoundError:
        return 404, None, None
    except (OSError, ValueError, RecursionError):
        return 409, None, None
    return 200, current, snapshot


def make_handler(mon, refresh_interval):
    secret_scan_slot = threading.Lock()
    secret_replace_slot = threading.Lock()
    scoped_read_slots = threading.BoundedSemaphore(2)  # 同页详情和消息可并发，限制快照内存

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def log_request(self, code="-", size="-"):
            # GET 轮询太频繁不打印；写操作和出错请求留日志便于排查
            if self.command != "GET" or (isinstance(code, int) and code >= 400):
                # 请求行解析失败时 stdlib 只设置 command（None），没有 path，
                # 回退到 requestline（它在版本校验前就已赋值）
                path = getattr(self, "path", None) or getattr(self, "requestline", "?")
                route, _, query = path.partition("?")
                decoded = decode_url_path(route)
                if decoded in ("/projects/secret-scan", "/projects/secret-replace"):
                    path = decoded
                elif decoded.startswith("/sessions/") and "project" in parse_qs(query, keep_blank_values=True):
                    path = "/sessions/（项目限定）"
                print(f"[http] {self.command} {path} -> {code}", flush=True)

        def _json(self, obj, code=200, headers=()):
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
            self._raw(body, code, headers=headers)

        def _raw(self, body, code=200, ctype="application/json; charset=utf-8", headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _index(self):
            body = _jinja.get_template("index.html").render(
                refresh_interval=refresh_interval,
                stale_after=mon.stale_after,
            ).encode()
            self._raw(body, ctype="text/html; charset=utf-8")

        def _preview(self):
            # 预览壳不校验参数存在性（由页面 JS 调 /file 呈现错误），
            # 但内部记录目录的路径直接拒绝：不把原文件旁路带进预览页
            raw = (parse_qs(urlparse(self.path).query).get("path") or [""])[0]
            if raw:
                fp = Path(raw)
                if fp.is_absolute():
                    try:
                        resolved = fp.resolve()
                    except OSError:
                        resolved = None
                    if resolved is not None and self._internal_file_path(resolved):
                        return self._json({"ok": False,
                                           "error": "内部记录不作为普通文件预览"}, 403)
            body = _jinja.get_template("preview.html").render().encode()
            self._raw(body, ctype="text/html; charset=utf-8")

        def _get_session(self, sid):
            mon.ensure_subagent(sid)
            with mon.lock:
                return mon.by_sid(sid)

        def _scoped_get(self, path, query, projects):
            from .secret_report import SCOPED_TRANSCRIPT_MAX_BYTES

            parts = path.strip("/").split("/")
            if len(projects) != 1 or len(parts) not in (2, 3):
                return self._report_session_error(400)
            sid = parts[1]
            action = parts[2] if len(parts) == 3 else "detail"
            if action not in ("detail", "messages", "tool-result"):
                return self._report_session_error(404)
            if not scoped_read_slots.acquire(blocking=False):
                return self._report_session_error(503)
            headers = (("Cache-Control", "no-store"),)
            response = None
            try:
                project = projects[0]
                code, sess, snapshot = _scoped_session(mon, sid, project, keep_content=action != "detail")
                if not sess:
                    return self._report_session_error(code)
                raw, generation = snapshot
                if action == "detail":
                    with mon.lock:
                        data = sess.detail(mon.stale_after, project)
                    mon.with_metadata(data)
                    data.pop("recent_events", None)
                    data.update(report_readonly=True, interactions=[], subagent_session_ids=[])
                    response = (json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"),
                                "application/json; charset=utf-8")
                elif action == "tool-result":
                    ref = query.get("ref", [""])[0]
                    text = read_tool_result(sess.path, ref, include_sidechain=sess.is_subagent,
                                            source=io.BytesIO(raw))
                    if text is None:
                        return self._report_session_error(409)
                    response = (text.encode("utf-8", "replace"), "text/plain; charset=utf-8")
                    headers += (("X-Content-Type-Options", "nosniff"),)
                else:
                    limit = int(query.get("limit", ["100"])[0])
                    before = int(query["before"][0]) if "before" in query else None
                    start_at = int(query["from"][0]) if "from" in query else None
                    if (not 1 <= limit <= 500 or (before is not None and before < 0)
                            or (start_at is not None and start_at < 0)
                            or (before is not None and start_at is not None)):
                        return self._report_session_error(400)
                    reconcile = [tid for tid in query.get("reconcile", [""])[0].split(",") if tid]
                    if len(reconcile) > 100:
                        return self._report_session_error(400)
                    tools = {}
                    messages, _ = _parse_message_chunk(raw, tools, sess.is_subagent)
                    total = len(messages)
                    if before is not None:
                        start, end = max(0, before - limit), min(before, total)
                    elif start_at is not None:
                        start, end = min(start_at, total), min(start_at + limit, total)
                    else:
                        start, end = max(0, total - limit), total
                    data = {"id": sid, "project": project, "report_readonly": True,
                            "size": len(raw), "total": total, "start": start, "end": end,
                            "has_more": start > 0, "shift": 0, "generation": generation,
                            "updates": [tools[tid] for tid in dict.fromkeys(reconcile) if tid in tools],
                            "messages": messages[start:end]}
                    response = (json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"),
                                "application/json; charset=utf-8")
                    if len(response[0]) > SCOPED_TRANSCRIPT_MAX_BYTES:
                        return self._report_session_error(409)
                # 保持预算槽直到响应释放；写超时避免慢客户端长期占用快照内存。
                previous = self.connection.gettimeout()
                try:
                    self.connection.settimeout(10)
                    return self._raw(response[0], ctype=response[1], headers=headers)
                finally:
                    self.connection.settimeout(previous)
            except ValueError:
                return self._report_session_error(400)
            except OSError:
                self.close_connection = True
            finally:
                scoped_read_slots.release()

        def _report_session_error(self, code):
            return self._json({"error": "会话不在该项目中、已变更或存在同名副本"}, code,
                              headers=(("Cache-Control", "no-store"),))

        def do_GET(self):
            u = urlparse(self.path)
            u = u._replace(path=decode_url_path(u.path))
            if u.path == "/healthz":
                thread = getattr(mon, "scan_thread", None)
                alive = thread.is_alive() if thread is not None else None
                # 嵌入式调用可只运行 HTTP；已启动的扫描线程退出才算服务异常。
                return self._json({"ok": alive is not False, "sessions": len(mon.sessions),
                                   "scan_alive": alive,
                                   "last_scan_success": getattr(mon, "last_scan_success", None)},
                                  503 if alive is False else 200)
            if u.path == "/system":
                try:
                    data = system.system_snapshot()
                except system.SystemInfoUnavailable as e:
                    # 采集失败也带剩余秒数：已设定的定时仍在跑，前端错误态要能显示/取消
                    return self._json({"error": f"系统信息不可用：{e}",
                                       "sleep_timer_remaining": mon.sleep_timer_remaining()}, 503)
                except Exception as e:
                    return self._json({"error": f"系统状态采集失败：{e}",
                                       "sleep_timer_remaining": mon.sleep_timer_remaining()}, 500)
                data["sleep_timer_remaining"] = mon.sleep_timer_remaining()
                data["keep_awake"] = mon.keep_awake
                data["awake_held"] = mon.awake_held
                data["keep_awake_supported"] = system.keep_awake_supported()
                data["orphans"] = mon.orphans.list()
                return self._json(data)
            if u.path == "/usage/stats":
                # 按天、模型、项目汇总用量；days 是 1–365 的整数，不是就当没给（全部）。
                # 接口放在子路径上：/usage 本身是看板页面（直接打开、刷新要回模板），
                # 同一路径不能既是页面又是 JSON
                raw = parse_qs(u.query).get("days", [None])[0]
                try:
                    days = int(raw) if raw is not None else None
                except ValueError:
                    days = None
                if days is not None and not 1 <= days <= 365:
                    days = None
                return self._json(mon.usage_report(days))
            if u.path == "/interactions":
                sid = parse_qs(u.query).get("session", [None])[0]
                return self._json({"interactions": mon.pending_interactions(sid)}, headers=_NO_STORE)
            if u.path == "/prompt-templates":
                try:
                    return self._json({"templates": mon.prompts.list()})
                except RuntimeError as e:
                    return self._json({"error": str(e)}, 500)
            if u.path == "/projects/starred":
                starred, revision = mon.project_stars.snapshot()
                return self._json({"starred": starred, "revision": revision})
            if u.path == "/file":
                return self._file_endpoint(u)
            if u.path.startswith("/fs/"):
                return self._fs_endpoint(u)
            if u.path == "/view":
                return self._preview()
            if u.path in ("/", "/pending", "/hosted", "/usage", "/profiles") or u.path.startswith("/p/"):
                # /p/<项目>[/s/<会话>|/new] 都由前端路由裁决，服务端统一回模板
                return self._index()
            if u.path == "/sessions":
                # 默认返回概览（按项目分组所需字段齐全）；加 ?full=1 返回完整信息
                qs = parse_qs(u.query)
                full = qs.get("full", ["0"])[0] in ("1", "true")
                include_subagents = qs.get("include_subagents", ["0"])[0] in ("1", "true")
                if include_subagents:
                    # 子代理默认懒加载；显式请求时再扫描，首次可能较慢
                    mon.scan_subagents_once()
                with mon.lock:
                    pmap = mon.project_map()
                    detected = mon.secret_projects_locked(pmap)
                    sessions = mon.unique_sessions(include_subagents)
                    items = sorted(((s.detail if full else s.summary)(mon.stale_after, mon.project_of(s, pmap))
                                    for s in sessions),
                                   key=lambda x: x["last_input_at"] or x["last_event_at"],
                                   reverse=True)
                    counts = Counter(i.session_id for i in mon.interactions.values()
                                     if i.state == "pending")
                    # 没跑完的托管回合：只在这里查一次登记表（失效的记录顺手销掉），
                    # 没有记录的会话下面补 None
                    interrupted = {s.id: info for s in sessions
                                   if (info := mon.interrupted_info(s))}
                cwd_by_id = {s.id: s.cwd for s in sessions}
                roots = cc_launch.normalized_project_map(pmap)
                for it in items:
                    it["project_secret_detected"] = it["project"] in detected
                    mon.with_metadata(it)
                    cwd = cwd_by_id.get(it["id"])
                    h = mon.hosted_by_sid.get(it["id"])
                    it["hosted"] = bool(h and h.alive())
                    it["hosted_id"] = h.hid if it["hosted"] else None
                    it["hosted_rate_limit"] = (util.active_rate_limit(h.last_rate_limit)
                                               if it["hosted"] else None)
                    it["selected_model"] = mon.preferences.get(it["id"])
                    it["active_model"] = active_model(mon, it["id"], it.get("model"), cwd,
                                                      roots=roots)
                    projection = cc_projection(mon, it["id"], cwd, roots=roots)
                    it.update({key: projection[key] for key in (
                        "selected_profile", "effective_profile", "effective_profile_missing",
                        "project_profile", "project_model")})
                    it["pending_interactions"] = counts.get(it["id"], 0)
                    it["interrupted"] = interrupted.get(it["id"])
                return self._json(items, headers=_NO_STORE)
            if u.path.startswith("/sessions/"):
                query = parse_qs(u.query, keep_blank_values=True)
                if "project" in query:
                    return self._scoped_get(u.path, query, query["project"])
            parts = u.path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "jobs":
                code, payload = mon.session_jobs(parts[1])
                return self._json(payload, code, headers=_NO_STORE)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "tool-result":
                sid = parts[1]
                s = self._get_session(sid)
                if not s:
                    return self._json({"error": "会话不存在"}, 404)
                ref = parse_qs(u.query).get("ref", [""])[0]
                try:
                    text = read_tool_result(s.path, ref, include_sidechain=s.is_subagent)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except OSError:
                    return self._json({"error": "无法读取转录文件"}, 404)
                if text is None:
                    return self._json({"error": "工具结果已变更，请刷新会话后重试"}, 409)
                return self._raw(text.encode("utf-8", "replace"), ctype="text/plain; charset=utf-8",
                                 headers=(("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")))
            if u.path.startswith("/sessions/") and u.path.endswith("/messages"):
                sid = u.path.split("/")[2]
                qs = parse_qs(u.query)
                try:
                    limit = int(qs.get("limit", ["100"])[0])
                    before = int(qs["before"][0]) if "before" in qs else None
                    frm = int(qs["from"][0]) if "from" in qs else None
                except ValueError:
                    return self._json({"error": "limit/before/from 必须是整数"}, 400)
                if limit < 1 or limit > 500 or (before is not None and before < 0) \
                        or (frm is not None and frm < 0):
                    return self._json({"error": "分页参数超出范围"}, 400)
                if before is not None and frm is not None:
                    return self._json({"error": "before 与 from 不能同时使用"}, 400)
                s = self._get_session(sid)
                if not s:
                    return self._json({"error": "not found"}, 404)
                # 子代理转录每一行都带 isSidechain；查看子代理时这些正是对话本身
                include_sidechain = bool(getattr(s, "is_subagent", False))
                reconcile = [tid for tid in qs.get("reconcile", [""])[0].split(",") if tid]
                if len(reconcile) > 100:
                    return self._json({"error": "reconcile 最多指定 100 个工具 ID"}, 400)
                # 增量解析：只解析上次读过后新增的部分（自动刷新每 2-3 秒来一次，
                # 转录可达几十 MB，整文件重读既慢又占 CPU）
                cache_key = str(s.path)
                with mon.msg_locks_guard:
                    msg_lock = mon.msg_locks.setdefault(cache_key, threading.Lock())
                    mon.msg_active[cache_key] += 1
                try:
                    with msg_lock:
                        try:
                            st, before, shift = _read_message_window(
                                s.path, mon.msg_cache.get(cache_key), before, include_sidechain)
                        except OSError:
                            return self._json({"error": "file gone"}, 404)
                        with mon.msg_locks_guard:
                            mon.msg_cache[cache_key] = st
                        total = len(st["msgs"])
                        if before is not None:
                            start, end = max(0, before - limit), min(before, total)
                        elif frm is not None:
                            start, end = min(frm, total), min(frm + limit, total)
                        else:
                            start, end = max(0, total - limit), total
                        payload = {"id": sid, "size": st["off"], "total": total,
                                   "start": start, "end": end,
                                   "has_more": start > 0 or st["base"] > 0,
                                   "shift": shift, "generation": st["generation"],
                                   "updates": [st["tools"][tid] for tid in dict.fromkeys(reconcile)
                                               if tid in st["tools"]],
                                   "messages": st["msgs"][start:end]}
                        # 工具结果会原地合并：持锁完成序列化，网络写入仍在锁外。
                        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                            "utf-8", "replace")
                    return self._raw(body, headers=_NO_STORE)
                finally:
                    with mon.msg_locks_guard:
                        if mon.msg_active[cache_key] <= 1:
                            del mon.msg_active[cache_key]
                        else:
                            mon.msg_active[cache_key] -= 1
                        if cache_key in mon.msg_cache:
                            mon.msg_lru[cache_key] = None
                            mon.msg_lru.move_to_end(cache_key)
                        elif cache_key not in mon.msg_active:
                            mon.msg_locks.pop(cache_key, None)
                        # 淘汰最久未用且无活动请求的缓存；全部都在活动中时允许暂时超限。
                        # 图片让单文件缓存差异很大，因此文件数与估算字节预算同时生效。
                        total_bytes = sum(st.get("bytes", 0) for st in mon.msg_cache.values())
                        for oldest in list(mon.msg_lru):
                            if (len(mon.msg_cache) <= config.MSG_CACHE_SESSION_LIMIT
                                    and total_bytes <= config.MSG_CACHE_MAX_BYTES):
                                break
                            if oldest in mon.msg_active:
                                continue
                            mon.msg_lru.pop(oldest)
                            evicted = mon.msg_cache.pop(oldest, None)
                            if evicted:
                                total_bytes -= evicted.get("bytes", 0)
                            mon.msg_locks.pop(oldest, None)
            if u.path.startswith("/sessions/"):
                sid = u.path.split("/", 2)[2]
                s = self._get_session(sid)
                if not s:
                    return self._json({"error": "not found"}, 404)
                with mon.lock:
                    pmap = mon.project_map()
                    d = s.detail(mon.stale_after, mon.project_of(s, pmap))
                roots = cc_launch.normalized_project_map(pmap)
                mon.with_metadata(d)
                d["selected_model"] = mon.preferences.get(sid)
                projection = cc_projection(mon, sid, s.cwd, roots=roots)
                d.update(projection)
                d["default_profile"] = default_profile_name(mon, s.cwd, projection["project_profile"])
                d["active_model"] = active_model(mon, sid, d.get("model"), s.cwd, roots=roots)
                d["default_model"] = default_model_value(mon, sid, d, s.cwd, roots=roots)
                merge_hosted_retry(mon, sid, d)
                d["effort"] = mon.efforts.get(sid)
                d["default_effort"], d["default_effort_known"] = \
                    default_effort_value(mon, sid, s.cwd, roots=roots)
                d["interactions"] = mon.pending_interactions(sid)
                d["interrupted"] = mon.interrupted_info(s)
                d["subagent_session_ids"] = mon.subagent_ids(s)
                h = mon.hosted_by_sid.get(sid)
                if h and not h.alive():
                    h = None
                d["approval"] = getattr(h, "approval", None) or mon.approvals.get(sid)
                d["approval_error"] = getattr(mon.approvals, "error", None)
                d["commands"] = (list(h.commands) if h
                                 else scan_slash_commands(config.CLAUDE_DIR, s.cwd))
                d["hosted"] = bool(h)
                d["hosted_id"] = h.hid if h else None
                d["hosted_busy"] = bool(h and (h.current or h.pending or h.processing))
                d["hosted_queued"] = h.queued_count() if h else 0
                d["hosted_stream_job"], d["hosted_stream_text"], d["hosted_stream_revision"] =                     _stream_snapshot(h)
                d["hosted_streaming"] = d["hosted_stream_job"] is not None
                d["hosted_rate_limit"] = util.active_rate_limit(h.last_rate_limit) if h else None
                d["fast"] = h.fast_mode if h else None
                d["hosted_fast_mode"] = ({"state": h.fast_mode_state,
                                          "reason": h.fast_mode_reason} if h else None)
                d["hosted_conversation_reset"] = h.last_conversation_reset if h else None
                # 正在执行的命令的实时输出：SSE 断了或中途打开页面时靠轮询兜底
                d["live_outputs"] = h.live_outputs() if h else []
                # 命令行最近上报的权限模式；未托管时没有进程可问
                d["permission_mode"] = h.cli_permission_mode if h else None
                return self._json(d, headers=_NO_STORE)
            if u.path.startswith("/static/"):
                return self._static(u.path[len("/static/"):])
            if u.path == "/commands":
                # 新建会话页的 slash 提示：进程未启动前先扫命令目录
                cwd = parse_qs(u.query).get("cwd", [""])[0]
                if not mon.known_project_cwd(cwd):
                    return self._json({"error": "目标目录不属于已监控项目"}, 400)
                return self._json({"commands": scan_slash_commands(config.CLAUDE_DIR, cwd)})
            if u.path == "/cc-switch":
                qs = parse_qs(u.query, keep_blank_values=True)
                cwd = qs.get("cwd", [""])[0]
                if cwd and not mon.known_project_cwd(cwd):
                    return self._json({"error": "目标目录不属于已监控项目"}, 400,
                                      headers=_NO_STORE)
                try:
                    payload = _cc_switch_payload(mon, cwd or None)
                except SwitchError as e:
                    return self._json({"error": e.message}, e.code, headers=_NO_STORE)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400, headers=_NO_STORE)
                return self._json(payload, headers=_NO_STORE)
            if u.path in ("/cc-switch/profile", "/cc-switch/profile/edit"):
                name = parse_qs(u.query).get("name", [""])[0]
                try:
                    if u.path.endswith("/edit"):
                        payload = mon.cc_switch.profile_edit(name)
                    else:
                        payload = mon.cc_switch.profile_summary(name)
                except SwitchError as e:
                    return self._json({"error": e.message}, e.code, headers=_NO_STORE)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400, headers=_NO_STORE)
                return self._json(payload, headers=_NO_STORE)
            if u.path == "/cc-switch/base":
                try:
                    payload = mon.cc_switch.base_get()
                except SwitchError as e:
                    return self._json({"error": e.message}, e.code, headers=_NO_STORE)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400, headers=_NO_STORE)
                return self._json(payload, headers=_NO_STORE)
            if u.path == "/hosted/list":
                with mon.lock:
                    hosts = list(mon.hosted.values())
                return self._json([h.info() for h in hosts], headers=_NO_STORE)
            if u.path.startswith("/jobs/"):
                job = mon.job_snapshot(u.path.split("/", 2)[2])
                return (self._json(job, headers=_NO_STORE) if job
                        else self._json({"error": "not found"}, 404))
            if u.path == "/events":
                return self._sse(parse_qs(u.query).get("session", [None])[0])
            self._json({"error": "not found"}, 404)

        def _read_body(self, max_bytes=1_000_000):
            try:
                n = int(self.headers.get("Content-Length", 0))
                return json.loads(self.rfile.read(min(n, max_bytes)) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return None

        def _safe_write_origin(self, headers=()):
            site = self.headers.get("Sec-Fetch-Site", "").lower()
            if site == "cross-site":
                self._json({"error": "拒绝跨站请求"}, 403, headers=headers)
                return False
            origin = self.headers.get("Origin")
            if origin:
                try:
                    target = urlparse(origin).netloc.lower()
                except ValueError:
                    target = ""
                host = self.headers.get("Host", "").lower()
                if not target or target != host:
                    self._json({"error": "Origin 与当前服务不匹配"}, 403, headers=headers)
                    return False
            return True

        def _safe_json_write(self):
            if not self._safe_write_origin():
                return False
            if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
                self._json({"error": "Content-Type 必须为 application/json"}, 415)
                return False
            return True

        def _handle_hook(self, event):
            peer = self.client_address[0]
            if peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return self._json({"error": "forbidden"}, 403)
            token = self.headers.get("X-Monitor-Token", "")
            if not mon.hook_token or not hmac.compare_digest(token, mon.hook_token):
                return self._json({"error": "unauthorized"}, 401)
            payload = self._read_body()
            if not isinstance(payload, dict):
                return self._json({})
            if event != "PreToolUse" or payload.get("tool_name") != "AskUserQuestion":
                return self._json({})
            sid = payload.get("session_id")
            tool_use_id = payload.get("tool_use_id")
            tool_input = payload.get("tool_input") or {}
            questions = tool_input.get("questions") or []
            key = f"{sid}\x00{tool_use_id}"
            with mon.lock:
                hosted = mon.hosted_by_sid.get(sid)
            with mon.lock:
                inter = mon.hook_interactions.get(key)
                if inter is None or inter.state != "pending":
                    inter = Interaction("hook-" + secrets.token_hex(8), hosted,
                                        {"tool_name": "AskUserQuestion",
                                         "tool_use_id": tool_use_id,
                                         "input": tool_input},
                                        session_id=sid, kind="choice",
                                        questions=questions)
                    mon.interactions[inter.id] = inter
                    mon.hook_interactions[key] = inter
                    emit_pending = True
                else:
                    emit_pending = False
            if emit_pending:
                with mon.lock:
                    sess = mon.by_sid(sid)
                if sess:
                    mon.emit(sess, "interaction_pending", inter.public())
            # 0 表示无限等待，与 stdio 审批路径（_await_interaction）语义一致
            timeout = mon.permission_timeout if mon.permission_timeout > 0 else None
            inter.event.wait(timeout)
            if inter.state == "pending":
                inter.resolve("deny", reason="审批超时，已自动跳过", state="timed_out")
            with mon.lock:
                mon.interactions.pop(inter.id, None)
                mon.hook_interactions.pop(key, None)
                sess = mon.by_sid(sid)
            if sess:
                mon.emit(sess, "interaction_resolved", inter.public())
            if inter.behavior == "allow" and inter.answers:
                updated = dict(tool_input)
                updated["answers"] = inter.answers
                return self._json({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "allow",
                    "permissionDecisionReason": "", "updatedInput": updated}})
            return self._json({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": inter.message or "User skipped the question"}})

        def _read_secret_payload(self, invalid, invalid_size, timeout):
            headers = _NO_STORE
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                    raise ValueError
                raw = lengths[0]
                if not raw.isascii() or not raw.isdecimal() or len(raw) > 6:
                    raise ValueError
                length = int(raw)
            except ValueError:
                self.close_connection = True
                return None, (400, invalid)
            if not 0 < length <= config.SECRET_SCAN_HTTP_BODY_LIMIT:
                self.close_connection = True
                return None, (413, invalid_size)
            deadline = time.monotonic() + 5
            previous = self.connection.gettimeout()
            try:
                body = bytearray()
                while len(body) < length:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    self.connection.settimeout(remaining)
                    piece = self.rfile.read1(length - len(body))
                    if not piece:
                        raise ValueError
                    body.extend(piece)

                def unique(pairs):
                    obj = dict(pairs)
                    if len(obj) != len(pairs):
                        raise ValueError
                    return obj

                return json.loads(body, object_pairs_hook=unique), None
            except TimeoutError:
                self.close_connection = True
                return None, (408, timeout)
            except (OSError, ValueError, RecursionError):
                self.close_connection = True
                return None, (400, invalid)
            finally:
                self.connection.settimeout(previous)

        def _project_secret_scan(self):
            from .secret_report import scan_project

            headers = _NO_STORE
            payload, error = self._read_secret_payload(
                "无效的检查请求", "检查请求大小无效", "读取检查请求超时")
            if error:
                return self._json({"error": error[1]}, error[0], headers=headers)
            if (not isinstance(payload, dict) or payload.keys() != {"project"}
                    or not _project_key_valid(payload["project"])):
                return self._json({"error": "必须指定一个看板项目"}, 400, headers=headers)
            project = payload["project"]
            if not secret_scan_slot.acquire(blocking=False):
                return self._json({"error": "已有密钥检查在运行，请稍后重试"}, 429, headers=headers)
            try:
                scope = _project_secret_scope(mon, project)
                if scope is None:
                    code, data = 404, {"error": "该项目未登记在看板中"}
                else:
                    paths, linkable, registered_agents, incomplete = scope
                    data = scan_project(config.CLAUDE_DIR, project, paths, linkable,
                                        registered_agents=registered_agents, incomplete=incomplete,
                                        version_key=mon.secret_pending.mark_key)
                    code = 200
            except (OSError, ValueError, RecursionError):
                code, data = 503, {"error": "无法完成项目密钥检查"}
            finally:
                secret_scan_slot.release()
            try:
                return self._json(data, code, headers=headers)
            except OSError:
                self.close_connection = True

        def _project_secret_replace(self):
            from .secret_report import _RULE_NAMES, valid_sid

            headers = _NO_STORE
            payload, error = self._read_secret_payload(
                "无效的替换请求", "替换请求大小无效", "读取替换请求超时")
            if error:
                return self._json({"error": error[1]}, error[0], headers=headers)
            if not isinstance(payload, dict) or payload.keys() != {
                    "project", "sid", "line", "rule", "version"}:
                return self._json({"error": "无效的替换请求"}, 400, headers=headers)
            project = payload["project"]
            sid = payload["sid"]
            line = payload["line"]
            rule = payload["rule"]
            version = payload["version"]
            if (not _project_key_valid(project)
                    or not isinstance(sid, str) or not valid_sid(sid)
                    or type(line) is not int or line < 1
                    or not isinstance(rule, str) or rule not in _RULE_NAMES
                    or not isinstance(version, str) or len(version) != 64
                    or any(ch not in "0123456789abcdef" for ch in version)):
                return self._json({"error": "无效的替换请求"}, 400, headers=headers)
            if not config.SECRET_WEB_REPLACE:
                return self._json({"status": "unsupported"}, 501, headers=headers)
            if not secret_replace_slot.acquire(blocking=False):
                return self._json({"error": "已有密钥替换在运行，请稍后重试"}, 429, headers=headers)
            try:
                try:
                    scope = _project_secret_scope(mon, project)
                    if scope is None:
                        return self._json({"error": "该项目未登记在看板中"}, 404, headers=headers)
                    _paths, linkable, registered_agents, _incomplete = scope
                    parent_id, sep, _agent = sid.partition("::")
                    code, sess, _snapshot = _scoped_session(mon, sid, project, keep_content=False)
                    if sess is None:
                        if code == 400:
                            return self._json({"error": "无效的替换请求"}, 400, headers=headers)
                        if code == 503:
                            return self._json({"error": "当前无法确认会话归属"}, 503, headers=headers)
                        if code == 404:
                            return self._json({"status": "not_found"}, 404, headers=headers)
                        return self._json({"status": "stale"}, 409, headers=headers)
                    if parent_id not in linkable:
                        return self._json({"status": "stale"}, 409, headers=headers)
                    if sep:
                        registered = registered_agents.get(sid, ())
                        if registered and (len(registered) != 1
                                           or str(Path(registered[0]).absolute())
                                           != str(sess.path.absolute())):
                            return self._json({"status": "stale"}, 409, headers=headers)
                except (OSError, ValueError, RecursionError):
                    return self._json({"status": "failed"}, 500, headers=headers)
                try:
                    status, data = mon.replace_secret_finding(sess, project, line, rule, version)
                except (OSError, ValueError, RecursionError):
                    status, data = 500, {"status": "failed"}
                return self._json(data, status, headers=headers)
            finally:
                secret_replace_slot.release()

        def do_POST(self):
            u = urlparse(self.path)
            u = u._replace(path=decode_url_path(u.path))
            if u.path in ("/projects/secret-scan", "/projects/secret-replace"):
                label = "替换" if u.path.endswith("-replace") else "检查"
                if not self._safe_write_origin(headers=_NO_STORE):
                    self.close_connection = True
                    return
                if self.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
                    self.close_connection = True
                    return self._json({"error": "Content-Type 必须为 application/json"}, 415,
                                      headers=_NO_STORE)
                if u.query:
                    self.close_connection = True
                    return self._json({"error": f"{label}请求不支持查询参数"}, 400,
                                      headers=_NO_STORE)
                return (self._project_secret_replace() if label == "替换"
                        else self._project_secret_scan())
            print(f"[http] {self.command} {self.path} 收到", flush=True)   # 请求到达即记录，响应见 log_request
            if u.path.startswith("/hook/"):
                return self._handle_hook(u.path[len("/hook/"):])
            if not self._safe_write_origin():
                return
            if not self._safe_json_write():
                return
            if u.path == "/cc-switch/invalidate":
                # 供本机 cc-switch 命令模式在直接写配置后通知看板失效存活托管；仅允许回环来源。
                peer = self.client_address[0]
                if peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    return self._json({"error": "forbidden"}, 403, headers=_NO_STORE)
                body = self._read_body(config.CC_SWITCH_BODY_LIMIT)
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400, headers=_NO_STORE)
                scope = body.get("scope")
                if scope == "global":
                    affected = mon.mark_affected_hosted(all_hosted=True)
                elif scope == "profiles":
                    profiles = body.get("profiles")
                    if profiles is None:
                        affected = mon.mark_affected_hosted(None)
                    elif (isinstance(profiles, list)
                          and all(isinstance(name, str) and name for name in profiles)):
                        affected = mon.mark_affected_hosted(set(profiles))
                    else:
                        return self._json({"error": "profiles 必须是字符串数组"},
                                          400, headers=_NO_STORE)
                elif scope == "local":
                    cwd = body.get("cwd")
                    if not isinstance(cwd, str) or not cwd:
                        return self._json({"error": "缺省 cwd"}, 400, headers=_NO_STORE)
                    affected = mon.mark_hosted_for_cwd(cwd)
                else:
                    return self._json({"error": "scope 无效"}, 400, headers=_NO_STORE)
                return self._json({"affected_hosted": affected}, headers=_NO_STORE)
            if u.path == "/sessions/reload":
                code, resp = mon.request_reload()
                return self._json(resp, code)
            parts = u.path.strip("/").split("/")
            if (len(parts) == 3 and parts[0] == "sessions"
                    and parts[2] in ("resume", "dismiss-interrupted")):
                # 续跑会拉起进程：与其他执行类写接口一样要过同源与 JSON 内容类型两道校验
                body = self._read_body()
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                kwargs = {}
                if "started_at" in body:
                    stamp = body["started_at"]
                    if type(stamp) not in (int, float) or not 0 <= stamp < math.inf:
                        return self._json({"error": "started_at 必须是非负时间戳"}, 400)
                    kwargs["started_at"] = stamp
                if parts[2] == "resume":
                    code, resp = mon.resume_interrupted(parts[1], **kwargs)
                else:
                    code, resp = mon.dismiss_interrupted(parts[1], **kwargs)
                return self._json(resp, code)
            if u.path == "/prompt-templates":
                body = self._read_body()
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                tid, title, text = body.get("id"), body.get("title", ""), body.get("text")
                if tid is not None and not isinstance(tid, str):
                    return self._json({"error": '"id" 必须是字符串'}, 400)
                if not isinstance(title, str) or not isinstance(text, str):
                    return self._json({"error": '"title" 和 "text" 必须是字符串'}, 400)
                try:
                    record = (mon.prompts.update(tid, title, text) if tid
                              else mon.prompts.create(title, text))
                except KeyError:
                    return self._json({"error": "模板不存在"}, 404)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except RuntimeError as e:
                    return self._json({"error": str(e)}, 500)
                return self._json({"template": record})
            if u.path == "/system/power":
                body = self._read_body()
                action = body.get("action") if isinstance(body, dict) else None
                try:
                    system.power_command(action)   # 只为校验 action 合法性
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                try:
                    # spawn 即返回不等待命令完成；实际重启/关机/挂起发生在响应写出之后
                    system.spawn_power(action)
                except OSError as e:
                    return self._json({"error": f"电源命令执行失败：{e}"}, 500)
                return self._json({"ok": True})
            if u.path == "/system/orphans/end":
                body = self._read_body()
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                if body.get("all") is True:
                    mon.orphans.end_all()
                else:
                    pid = body.get("pid")
                    if isinstance(pid, bool) or not isinstance(pid, int):
                        return self._json({"error": "body must contain integer pid, or {\"all\": true}"}, 400)
                    mon.orphans.end(pid)
                return self._json({"orphans": mon.orphans.list()})
            if u.path == "/system/keep-awake":
                body = self._read_body()
                if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
                    return self._json({"error": "body must contain {\"enabled\": true|false}"}, 400)
                code, resp = mon.set_keep_awake(body["enabled"])
                return self._json(resp, code)
            if u.path == "/system/sleep-timer":
                body = self._read_body()
                raw = body.get("minutes") if isinstance(body, dict) else None
                # bool 是 int 子类要排除；Infinity/NaN 是 json.loads 接受的非标准字面量，
                # 不先 isfinite 拦下的话 int(raw) 会抛 OverflowError/ValueError 打崩请求线程
                valid = (not isinstance(raw, bool) and isinstance(raw, (int, float))
                         and math.isfinite(raw) and raw == int(raw) and 0 <= int(raw) <= 720)
                if not valid:
                    return self._json({"error": "minutes 必须是 0-720 之间的整数分钟（0 为取消）"}, 400)
                remaining = mon.set_sleep_timer(int(raw))
                return self._json({"ok": True, "remaining": remaining})
            if u.path in ("/cc-switch/init", "/cc-switch/sync", "/cc-switch/profiles",
                          "/cc-switch/profiles/update", "/cc-switch/base",
                          "/cc-switch/global", "/cc-switch/project"):
                body = self._read_body(config.CC_SWITCH_BODY_LIMIT)
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400, headers=_NO_STORE)
                try:
                    if u.path == "/cc-switch/init":
                        token = body.get("token")
                        if not isinstance(token, str) or not token.strip():
                            return self._json({"error": "token 必须是非空字符串"}, 400,
                                              headers=_NO_STORE)
                        base_url = body.get("base_url")
                        keep_base_url = body.get("keep_base_url") is True
                        if base_url is None or base_url == "":
                            base_url = "" if keep_base_url else "https://api.anthropic.com"
                        elif not isinstance(base_url, str):
                            return self._json({"error": "base_url 必须是字符串"}, 400,
                                              headers=_NO_STORE)
                        mon.cc_switch.init(token, base_url, body.get("confirm") is True,
                                           preserve_base_url=keep_base_url)
                        affected = mon.mark_affected_hosted(None)
                        payload = {**_cc_switch_payload(mon), "affected_hosted": affected}
                        return self._json(payload, headers=_NO_STORE)
                    if u.path == "/cc-switch/sync":
                        result = mon.cc_switch.sync()
                        affected = mon.mark_affected_hosted(set(result.get("changed") or ()))
                        payload = {**result, **_cc_switch_payload(mon),
                                   "affected_hosted": affected}
                        return self._json(payload, headers=_NO_STORE)
                    if u.path == "/cc-switch/profiles":
                        name = body.get("name")
                        mon.cc_switch.profile_save(name, body.get("content"), create=True)
                        return self._json(mon.cc_switch.profile_edit(name), 201,
                                          headers=_NO_STORE)
                    if u.path == "/cc-switch/profiles/update":
                        name = body.get("name")
                        mon.cc_switch.profile_save(name, body.get("content"), create=False,
                                                   revision=body.get("revision"))
                        affected = mon.mark_affected_hosted({name})
                        payload = {**mon.cc_switch.profile_edit(name),
                                   "affected_hosted": affected}
                        return self._json(payload, headers=_NO_STORE)
                    if u.path == "/cc-switch/base":
                        result = mon.cc_switch.base_save(body.get("content"),
                                                         body.get("revision"))
                        affected = mon.mark_affected_hosted(None)
                        saved = result if isinstance(result, dict) else {"revision": result}
                        return self._json({**saved, "affected_hosted": affected},
                                          headers=_NO_STORE)
                    if u.path == "/cc-switch/global":
                        result = mon.cc_switch.apply_global(
                            body.get("profile"), confirm=body.get("confirm") is True)
                        affected = mon.mark_affected_hosted(all_hosted=True)
                        return self._json({**result, "affected_hosted": affected},
                                          headers=_NO_STORE)
                    code, resp = mon.set_project_cc(body.get("cwd"),
                                                    profile=body.get("profile", UNSET),
                                                    model=body.get("model", UNSET))
                    return self._json(resp, code, headers=_NO_STORE)
                except SwitchError as e:
                    return self._json({"error": e.message}, e.code, headers=_NO_STORE)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400, headers=_NO_STORE)
            if u.path == "/cc-switch/local":
                body = self._read_body(config.CC_SWITCH_BODY_LIMIT)
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400, headers=_NO_STORE)
                cwd, profile = body.get("cwd"), body.get("profile")
                if not mon.known_project_cwd(cwd):
                    return self._json({"error": "目标目录不属于已监控项目"}, 400,
                                      headers=_NO_STORE)
                target = Path(cwd).expanduser().resolve()
                with mon.cc_switch.operation(cwd):
                    with mon.lock:
                        busy = (any(s.cwd and path_is_within(Path(s.cwd).expanduser().resolve(), target)
                                    and s.id in mon.busy for s in mon.sessions.values())
                                or any(path_is_within(p, target) for p in mon.new_cwd_busy))
                        hosts = list(mon.hosted.values())
                    busy = busy or any(h.cwd and path_is_within(Path(h.cwd).expanduser().resolve(), target)
                                       and (h.current or h.pending or h.processing) for h in hosts)
                    if busy:
                        return self._json({"error": "该目录有消息正在执行或排队，请完成后再切换配置"}, 409,
                                          headers=_NO_STORE)
                    try:
                        result = mon.cc_switch.apply_local(cwd, profile, body.get("revision"),
                                                           confirm=body.get("confirm") is True)
                    except SwitchError as e:
                        return self._json({"error": e.message}, e.code, headers=_NO_STORE)
                    except ValueError as e:
                        return self._json({"error": str(e)}, 400, headers=_NO_STORE)
                    mon.mark_hosted_for_cwd(cwd)
                    return self._json(result, headers=_NO_STORE)
            if u.path == "/hosted":
                body = self._read_body(config.HTTP_IMAGE_BODY_LIMIT)
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                text = body.get("text", "")
                if not isinstance(text, str):
                    return self._json({"error": '"text" 必须是字符串'}, 400)
                code, resp = mon.host_session(body.get("cwd"), body.get("resume_id"),
                                              text, bool(body.get("force")),
                                              body.get("model", UNSET), body.get("approval"),
                                              body.get("effort", UNSET), body.get("images"),
                                              profile=body.get("profile", UNSET))
                if code == 202 and isinstance(resp, dict):
                    resume_id = body.get("resume_id")
                    if isinstance(resume_id, str) and resume_id:
                        cwd = body.get("cwd")
                        if not cwd:
                            with mon.lock:
                                sess = mon.by_sid(resume_id)
                            cwd = sess.cwd if sess else None
                        projection = cc_projection(mon, resume_id, cwd)
                        resp.setdefault("selected_profile", projection["selected_profile"])
                        resp.setdefault("effective_profile", projection["effective_profile"])
                return self._json(resp, code)
            if u.path.startswith("/interactions/") and u.path.endswith("/respond"):
                iid = u.path.split("/")[2]
                code, resp = mon.respond_interaction(iid, self._read_body())
                return self._json(resp, code)
            if u.path == "/projects/starred":
                body = self._read_body()
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                try:
                    result = mon.set_project_starred(body.get("cwd"), body.get("starred"))
                except PreferenceStoreError as e:
                    # 文件损坏/磁盘写入失败是服务端状态，不是请求参数错误
                    return self._json({"error": str(e)}, 500)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                return self._json(result)
            if u.path == "/new":
                body = self._read_body(config.HTTP_IMAGE_BODY_LIMIT)
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                text = body.get("text", "")
                if not isinstance(text, str):
                    return self._json({"error": '"text" 必须是字符串'}, 400)
                code, resp = mon.new_session(body.get("cwd"), text, body.get("model", UNSET),
                                             body.get("images"),
                                             profile=body.get("profile", UNSET))
                return self._json(resp, code)
            parts = u.path.strip("/").split("/")
            if len(parts) == 5 and parts[0] == "sessions" and parts[2] == "jobs" and parts[4] == "cancel":
                if self._read_body() != {}:
                    return self._json({"error": "body must be {}"}, 400)
                code, payload = mon.cancel_job(parts[1], parts[3])
                return self._json(payload, code)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "metadata":
                try:
                    patch = validate_metadata_patch(self._read_body())
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                mon.ensure_subagent(parts[1])
                with mon.lock:
                    sess = mon.by_sid(parts[1])
                if not sess:
                    return self._json({"error": "session not found"}, 404)
                if sess.is_subagent:
                    return self._json({"error": "子代理会话只读，不能修改元数据"}, 400)
                try:
                    metadata = mon.metadata.update(parts[1], patch)
                except ValueError as e:
                    return self._json({"error": str(e)}, 500)
                mon.emit(sess, "session_metadata_changed", {"id": parts[1], **metadata})
                # 写入响应同样只回展示口径：别名是唯一自由文本字段
                reply = {"id": parts[1], **metadata}
                if isinstance(reply.get("alias"), str):
                    reply["alias"] = mask_text(reply["alias"])
                return self._json(reply)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "profile":
                body = self._read_body()
                if not isinstance(body, dict) or "profile" not in body:
                    return self._json({"error": "body must contain profile (string or null)"}, 400)
                profile = body["profile"]
                if profile is not None and not isinstance(profile, str):
                    return self._json({"error": "profile 必须是字符串或 null"}, 400)
                if "model" in body:
                    model = body["model"]
                    if model is not None and not isinstance(model, str):
                        return self._json({"error": "model 必须是字符串或 null"}, 400)
                code, resp = mon.set_session_profile(parts[1], profile,
                                                     body.get("model", UNSET))
                return self._json(resp, code)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "model":
                body = self._read_body()
                if not isinstance(body, dict) or "model" not in body:
                    return self._json({"error": "body must contain model (string or null)"}, 400)
                _, error = mon._preference_target(parts[1])
                if error:
                    code, resp = error
                    return self._json(resp, code)
                try:
                    selected = mon.preferences.set(parts[1], body.get("model"))
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                return self._json({"selected_model": selected})
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "interrupt":
                code, resp = mon.interrupt_session(parts[1])
                return self._json(resp, code)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "approval":
                body = self._read_body()
                mode = body.get("approval") if isinstance(body, dict) else None
                code, resp = mon.set_approval(parts[1], mode)
                return self._json(resp, code)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "effort":
                body = self._read_body()
                level = body.get("effort") if isinstance(body, dict) else None
                code, resp = mon.set_effort(parts[1], level)
                return self._json(resp, code)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "fast":
                body = self._read_body()
                on = body.get("fast") if isinstance(body, dict) else None
                if not isinstance(on, bool):
                    return self._json({"error": '"fast" 必须是布尔值'}, 400)
                code, resp = mon.set_fast(parts[1], on)
                return self._json(resp, code)
            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "message":
                body = self._read_body(config.HTTP_IMAGE_BODY_LIMIT)
                if not isinstance(body, dict):
                    return self._json({"error": "invalid JSON body"}, 400)
                text = body.get("text", "")
                if not isinstance(text, str):
                    return self._json({"error": '"text" 必须是字符串'}, 400)
                # 旧客户端未传时仍由服务端自动路由；显式 null 只允许一次性发送。
                kwargs = {}
                if "expected_hosted_id" in body:
                    expected = body["expected_hosted_id"]
                    if expected is not None and (not isinstance(expected, str) or not expected.strip()):
                        return self._json({"error": "expected_hosted_id 必须是非空字符串或 null"}, 400)
                    kwargs["expected_hosted_id"] = expected
                code, resp = mon.send_message(parts[1], text, bool(body.get("force")),
                                              body.get("model", UNSET), body.get("images"), **kwargs)
                return self._json(resp, code)
            self._json({"error": "not found"}, 404)

        def do_DELETE(self):
            u = urlparse(self.path)
            u = u._replace(path=decode_url_path(u.path))
            if not self._safe_write_origin():
                return
            print(f"[http] {self.command} {self.path} 收到", flush=True)
            parts = u.path.strip("/").split("/")
            if (len(parts) == 3 and parts[0] == "cc-switch"
                    and parts[1] == "profiles"):
                name = parts[2]
                try:
                    mon.cc_switch.profile_delete(name)
                    affected = mon.mark_affected_hosted({name})
                except SwitchError as e:
                    return self._json({"error": e.message}, e.code, headers=_NO_STORE)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400, headers=_NO_STORE)
                return self._json({"ok": True, "affected_hosted": affected},
                                  headers=_NO_STORE)
            if len(parts) == 2 and parts[0] == "prompt-templates":
                try:
                    removed = mon.prompts.delete(parts[1])
                except RuntimeError as e:
                    return self._json({"error": str(e)}, 500)
                return (self._json({"ok": True}) if removed
                        else self._json({"error": "模板不存在"}, 404))
            if len(parts) == 2 and parts[0] == "hosted":
                h = mon.hosted.get(parts[1])
                if not h:
                    return self._json({"error": "not found"}, 404)
                h.stop(kill=parse_qs(u.query).get("kill", ["0"])[0] in ("1", "true"))
                return self._json(h.info())
            self._json({"error": "not found"}, 404)

        def _internal_file_path(self, fp):
            """是否属于本服务的内部记录，不能走通用文件旁路。

            会话展示打码不覆盖任意文件预览：转录、扫描缓存、凭据配置、
            托管命令的实时输出根和标准 ~/.cc-switch 配置都拒绝。比较的是
            解析后的真实路径（符号链接/目录联接已展开），URL 拼写不算数。
            普通项目文件不受影响；也不保证识别已被复制到工作目录的副本。
            """
            # 配置目录与标准安装目录都可能是转录/凭据的落点，一并拒绝；
            # 自定义 CLAUDE_CONFIG_DIR 不影响默认 ~/.claude 也不被通用预览读到。
            roots = [config.CLAUDE_DIR, Path.home() / ".claude", Path.home() / ".cc-switch"]
            roots.append(Path(config.TOOL_TASKS_ROOT) if config.TOOL_TASKS_ROOT
                         else tool_tasks.tasks_root())
            for root in roots:
                try:
                    root = root.resolve()
                except OSError:
                    continue
                if path_is_within(fp, root):
                    return True
            return False

        def _open_verified(self, fp):
            """打开后核对句柄与名称仍指向同一文件：校验后换名/改指向的不能读。

            st_ino 在 FAT/部分网络盘上可能恒为 0，句柄比对会退化；内部目录仍按
            解析后的真实路径拒绝，这是平台能力的边界而不是鉴权。
            """
            f = open(fp, "rb")
            try:
                handle = os.fstat(f.fileno())
                named = os.stat(fp)
                if (handle.st_dev, handle.st_ino) != (named.st_dev, named.st_ino):
                    raise OSError("文件在打开期间被替换")
                if self._internal_file_path(Path(fp).resolve()):
                    raise OSError("内部记录不作为普通文件读取")
                return f
            except Exception:
                f.close()
                raise

        def _resolve_file_path(self, raw):
            # /file 与 /fs 共用的路径校验；失败返回 (None, (错误消息, 状态码))
            fp = Path(raw)
            if not fp.is_absolute():
                return None, ("path 必须是绝对路径", 400)
            fp = fp.resolve()
            if not fp.exists():
                return None, ("文件不存在", 404)
            if not fp.is_file():
                return None, ("path 不是普通文件", 400)
            if self._internal_file_path(fp):
                return None, ("内部记录不作为普通文件预览", 403)
            return fp, None

        def _file_endpoint(self, u):
            # /file?path=<绝对路径>[&meta=1]：预览页内容/元信息与会话链接共用。
            # query 里的 + 会被 parse_qs 当成空格，文件名可能真含 +，先保护回来
            qs = parse_qs(u.query.replace("+", "%2B"), keep_blank_values=True)
            raw = (qs.get("path") or [""])[0]
            if not raw:
                return self._json({"ok": False, "error": "缺少 path 参数"}, 400)
            fp, err = self._resolve_file_path(raw)
            if err:
                return self._json({"ok": False, "error": err[0]}, err[1])
            size = fp.stat().st_size
            if qs.get("download", ["0"])[0] in ("1", "true"):
                # 明确下载时不走类型嗅探、预览截断或文本转码。
                return self._send_stream(fp, "application/octet-stream", size, attachment=True)
            kind = fileview.classify_file(fp)
            if qs.get("meta", ["0"])[0] in ("1", "true"):
                meta = {"ok": True, "path": str(fp), "name": fp.name,
                        "size": size, "kind": kind}
                if kind == "media":
                    # 预览页据此选 <video>/<audio>；与 /fs 的应答类型同源
                    meta["mime"] = fileview.render_content_type(fp)
                return self._json(meta)
            no_store = (("Cache-Control", "no-store"),)
            if kind == "image":
                if size > config.PREVIEW_IMAGE_LIMIT:
                    return self._json({"ok": False, "error": "图片超过预览大小上限"}, 413)
                ctype = fileview.IMAGE_TYPES.get(fp.suffix.lower(), "application/octet-stream")
                try:
                    with self._open_verified(fp) as f:
                        data = f.read()
                except OSError:
                    return self._json({"ok": False, "error": "文件不可读或已被替换"}, 409)
                return self._raw(data, ctype=ctype, headers=no_store)
            if kind in ("markdown", "text"):
                # 只读头部：几十 MB 的日志也不能整读进内存
                try:
                    with self._open_verified(fp) as f:
                        data = f.read(fileview.TEXT_HEAD_BYTES)
                except OSError:
                    return self._json({"ok": False, "error": "文件不可读或已被替换"}, 409)
                text = fileview.decode_text(data)
                if len(text) > config.PREVIEW_TEXT_CHARS:
                    text = text[:config.PREVIEW_TEXT_CHARS] + \
                        f"\n\n[已截断：原文件 {size} 字节，请使用页首下载链接获取完整原文件]"
                return self._raw(text.encode("utf-8"),
                                 ctype="text/plain; charset=utf-8", headers=no_store)
            # 二进制：流式下发并作为附件下载，不整读大文件
            self._send_stream(fp, "application/octet-stream", size, attachment=True)

        def _send_stream(self, fp, ctype, size, attachment=False, headers=()):
            # 音视频拖进度条、下载工具断点续传都靠 Range：命中给 206 切片，
            # 没带或不支持（多段等）给整文件，越界回 416。Content-Range 的起止
            # 必须与请求一致——Safari 的请求总带结束位置，对不上就拒绝播放
            start, end = 0, size - 1
            # 重复的 Range 头行按 RFC 9110 等价于逗号列表（多段），同样按不支持处理
            ranges = self.headers.get_all("Range") or []
            try:
                rng = fileview.parse_range(ranges[0] if len(ranges) == 1 else None, size)
            except fileview.RangeNotSatisfiable:
                return self._json({"ok": False, "error": "Range 超出文件长度"}, 416,
                                  headers=[("Content-Range", f"bytes */{size}"),
                                           ("Accept-Ranges", "bytes")])
            if rng:
                start, end = rng
            # 先按句柄核对再发响应头：校验后被换成内部记录或别的文件时报错，
            # 而不是把内容当普通文件流出去
            try:
                f = self._open_verified(fp)
            except OSError:
                return self._json({"ok": False, "error": "文件不可读或已被替换"}, 409)
            try:
                try:
                    self.send_response(206 if rng else 200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Accept-Ranges", "bytes")
                    if rng:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    if attachment:
                        self.send_header("Content-Disposition",
                                         "attachment; filename*=UTF-8''" + quote(fp.name))
                    for name, value in headers:
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(end - start + 1))
                    self.end_headers()
                    f.seek(start)
                    remaining = end - start + 1
                    while remaining > 0:
                        chunk = f.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break    # 文件在 stat 之后被截断，连接随长度不符中断
                        remaining -= len(chunk)
                        self.wfile.write(chunk)
                except OSError:
                    # 客户端中途断开（浏览器 seek 会掐掉旧请求），响应头或正文写到一半
                    # 都落到这里：Windows 上是 ConnectionAbortedError，其他平台多为
                    # BrokenPipeError/ConnectionResetError。文件在 stat 之后被截断时
                    # 响应头已发出，只能随连接中断结束
                    pass
            finally:
                f.close()

        def _fs_endpoint(self, u):
            # /fs/<绝对路径>：浏览器直接打开原始文件时按真实类型渲染（HTML/CSS/JS/图片）。
            # 文档 URL 保留目录层级，页面里的相对资源（css/js/图片）因此能按同目录继续走
            # /fs；/file 仍返回源码文本，供预览页展示。
            # ?trusted=1 只在预览页“完整渲染”入口使用：去掉沙箱，让 ES module/fetch/
            # 字体/存储按同源工作（该页面的脚本因此能调用本服务接口，仅限可信文件）。
            trusted = parse_qs(u.query).get("trusted", ["0"])[0] in ("1", "true")
            raw = u.path[len("/fs/"):]
            if not raw:
                return self._json({"ok": False, "error": "缺少 path"}, 400)
            fp, err = self._resolve_file_path(raw)
            if err:
                return self._json({"ok": False, "error": err[0]}, err[1])
            size = fp.stat().st_size
            ctype = fileview.render_content_type(fp)
            if ctype is None:
                kind = fileview.classify_file(fp)
                ctype = ("text/plain; charset=utf-8" if kind in ("markdown", "text")
                         else "application/octet-stream")
            # 只有文本型响应走 utf-8 转码；图片/字体/svg/二进制必须原样流式，
            # 否则 decode_text 会改写字体字节，浏览器加载字体失败
            if not (ctype.startswith("text/") or ctype.startswith("application/json")):
                headers = [("X-Content-Type-Options", "nosniff")]
                if ctype == "image/svg+xml" and not trusted:
                    headers.append(("Content-Security-Policy", "sandbox"))
                return self._send_stream(fp, ctype, size, headers=headers)
            # 渲染模式不做静默截断：超限直接报错，避免半截 HTML/CSS/JS 渲染出错
            if size > fileview.TEXT_HEAD_BYTES:
                return self._json({"ok": False, "error": "文件超过渲染大小上限"}, 413)
            try:
                with self._open_verified(fp) as f:
                    data = f.read()
            except OSError:
                return self._json({"ok": False, "error": "文件不可读或已被替换"}, 409)
            body = fileview.decode_text(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if ctype.startswith("text/html") and not trusted:
                # 本地服务没有鉴权：默认沙箱渲染，脚本可用但读不到同源 API/存储，
                # 避免随手打开的 HTML 直接调用 /system/power 这类接口
                self.send_header("Content-Security-Policy",
                                 "sandbox allow-scripts allow-forms allow-modals "
                                 "allow-popups allow-downloads")
            self.end_headers()
            self.wfile.write(body)

        def _static(self, name):
            # 防目录穿越，只允许 static 目录下的普通文件
            root = config.STATIC_DIR.resolve()
            fp = (root / name).resolve()
            if not path_is_within(fp, root) or not fp.is_file():
                return self._json({"error": "not found"}, 404)
            ctype = {".js": "application/javascript", ".css": "text/css",
                     ".html": "text/html", ".map": "application/json"}.get(fp.suffix, "application/octet-stream")
            body = fp.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _snapshot(self, only):
            # seq 先于数据采集分配：采集期间发出的事件 seq 都更大，
            # 客户端按 seq 去重时不会丢掉这些增量
            seq = mon.next_seq()
            if only:
                with mon.lock:
                    s = mon.by_sid(only)
                    pmap = mon.project_map()
                    detail = (s.detail(mon.stale_after, mon.project_of(s, pmap))
                              if s else None)
                    # 没跑完的托管回合：断线重连后横幅靠这份快照对账
                    interrupted = mon.interrupted_info(s) if s else None
                mon.with_metadata(detail)
                h = mon.hosted_by_sid.get(only)
                if h and not h.alive():
                    h = None
                stream_job, stream_text, stream_revision = _stream_snapshot(h)
                if detail:
                    cwd = s.cwd if s else detail.get("cwd")
                    roots = cc_launch.normalized_project_map(pmap)
                    projection = cc_projection(mon, only, cwd, roots=roots)
                    detail.update(projection)
                    detail["default_profile"] = default_profile_name(
                        mon, cwd, projection["project_profile"])
                    detail["active_model"] = active_model(mon, only, detail.get("model"), cwd,
                                                          roots=roots)
                    detail["default_model"] = default_model_value(mon, only, detail, cwd,
                                                                  roots=roots)
                    detail["default_effort"], detail["default_effort_known"] = \
                        default_effort_value(mon, only, cwd, roots=roots)
                    merge_hosted_retry(mon, only, detail)
                    detail["interrupted"] = interrupted
                data = {
                    "session": detail,
                    "interactions": mon.pending_interactions(only),
                    "live": {
                        "session_id": only,
                        "active": bool(h and h.alive()
                                       and (h.current or h.processing)),
                        "job": stream_job,
                        "hosted": getattr(h, "hid", None) if h else None,
                        "revision": stream_revision,
                        "text": stream_text,
                    },
                    # 正在执行的命令的实时输出：tool_output 是瞬时事件，重连对账靠这份快照
                    "live_outputs": h.live_outputs() if h and h.alive() else [],
                }
            else:
                with mon.lock:
                    pmap = mon.project_map()
                    detected = mon.secret_projects_locked(pmap)
                    unique = mon.unique_sessions()
                    interrupted = {s.id: info for s in unique
                                   if (info := mon.interrupted_info(s))}
                    sessions = sorted(
                        (s.summary(mon.stale_after, mon.project_of(s, pmap))
                         for s in unique),
                        key=lambda x: x["last_input_at"] or x["last_event_at"],
                        reverse=True)
                    counts = Counter(i.session_id for i in mon.interactions.values()
                                     if i.state == "pending")
                cwd_by_id = {s.id: s.cwd for s in unique}
                roots = cc_launch.normalized_project_map(pmap)
                for item in sessions:
                    item["project_secret_detected"] = item["project"] in detected
                    mon.with_metadata(item)
                    cwd = cwd_by_id.get(item["id"])
                    item["pending_interactions"] = counts.get(item["id"], 0)
                    item["interrupted"] = interrupted.get(item["id"])
                    h = mon.hosted_by_sid.get(item["id"])
                    item["hosted"] = bool(h and h.alive())
                    item["hosted_id"] = h.hid if item["hosted"] else None
                    item["hosted_rate_limit"] = (util.active_rate_limit(h.last_rate_limit)
                                                 if item["hosted"] else None)
                    item["active_model"] = active_model(mon, item["id"], item.get("model"), cwd,
                                                         roots=roots)
                    projection = cc_projection(mon, item["id"], cwd, roots=roots)
                    item.update({key: projection[key] for key in (
                        "selected_profile", "effective_profile", "effective_profile_missing",
                        "project_profile", "project_model")})
                starred, starred_revision = mon.project_stars.snapshot()
                data = {"sessions": sessions, "interactions": mon.pending_interactions(),
                        "starred_projects": starred, "starred_revision": starred_revision}
            return {"ts": util.now_ts(), "seq": seq, "session": only,
                    "type": "snapshot", "data": data}

        def _sse(self, only):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            q = queue.Queue(maxsize=1000)
            mon.subscribers.append(q)
            try:
                self.wfile.write(b"retry: 3000\n\n")
                snap = self._snapshot(only)
                self.wfile.write(
                    f"id: {snap['seq']}\nevent: snapshot\ndata: "
                    f"{json.dumps(snap, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
                while True:
                    if getattr(q, "overflowed", False):
                        # 队列溢出说明已有事件被丢弃，继续发剩余事件会让客户端
                        # 误以为连续；断开让它重连并对账（EventSource 自动重连）
                        print("[sse] 订阅者积压溢出，断开连接强制全量对账", flush=True)
                        break
                    try:
                        ev = q.get(timeout=15)
                    except queue.Empty:
                        # 事件帧而非注释帧：前端看门狗靠它判断连接活性；
                        # 不带 id，SSE 游标保持粘性，重连对账不受影响
                        self.wfile.write(b"event: keepalive\ndata: {}\n\n")
                        self.wfile.flush()
                        continue
                    if only and ev["session"] != only:
                        continue
                    self.wfile.write(
                        f"id: {ev.get('seq', 0)}\nevent: {ev['type']}\ndata: "
                        f"{json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
            except OSError:
                # 客户端断开：Windows 上是 ConnectionAbortedError(10053)，
                # 其他平台多为 BrokenPipeError/ConnectionResetError
                pass
            finally:
                mon.subscribers.remove(q)

    return H
