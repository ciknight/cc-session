"""已清理转录的用量归档与在线报表。

v2 沿用 v1 的 merged、projects 和总表 rows，另以 files 记录新归档的单文件贡献。
路径是逻辑转录，offset + tail_sha256 是版本；同一路径恢复后在线优先，再归档时
替换旧版（子代理变化时主转录版本可以不变）。v1 没有明细，不能猜测从总表扣多少。
历史快照只整体替换，锁序为 history_lock → mon.lock，不持有 mon.lock 读写历史文件。
"""
import json
import os
import tempfile
from pathlib import Path

from . import config, usage, util


_LEGACY_WARNING = "旧版用量历史只有汇总，转录恢复或追加后无法精确对账，已保留原汇总。"


def _path_sid(key):
    """从转录路径还原 session id；子代理路径还原为 <parent>::agent-<suffix>。"""
    path = Path(key)
    if path.parent.name == "subagents":
        stem = path.stem
        suffix = stem[6:] if stem.startswith("agent-") else stem
        return f"{path.parent.parent.name}::agent-{suffix}"
    return path.stem


def _empty():
    return {"merged": set(), "projects": set(), "rows": {}, "files": {}}


def _read_rows(items):
    if not isinstance(items, list):
        raise ValueError("缺少用量历史行")
    rows = {}
    for item in items:
        if not isinstance(item, list) or len(item) != 8 \
                or not all(isinstance(v, str) for v in item[:3]) \
                or not all(usage._is_count(v) and v >= 0 for v in item[3:]):
            raise ValueError("用量历史行损坏")
        usage.bucket_add(rows, tuple(item[:3]), item[3:7], item[7])
    return rows


def _subtract(rows, contribution):
    """只替换被扣行，不修改快照中共享的计数列表。"""
    for key, values in contribution.items():
        rest = [a - b for a, b in zip(rows.get(key, (0,) * 5), values)]
        if min(rest) < 0:
            raise ValueError("单文件用量超过历史汇总")
        if any(rest):
            rows[key] = rest
        else:
            rows.pop(key, None)


def _decode(data):
    if not isinstance(data, dict) or not usage._is_count(data.get("version")) \
            or data["version"] not in (1, 2):
        raise ValueError("用量历史版本无效")
    paths = data.get("merged")
    if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
        raise ValueError("已归档路径损坏")
    # v1 的 projects 是可选的辅助索引，沿用旧版宽松读取规则。
    projects = data.get("projects")
    if data["version"] == 2 and (not isinstance(projects, list)
                                  or not all(isinstance(p, str) and p for p in projects)):
        raise ValueError("用量历史项目索引损坏")
    known = {p for p in projects if isinstance(p, str) and p} if isinstance(projects, list) else set()
    merged, rows, files = set(paths), _read_rows(data.get("rows")), {}
    rest = rows.copy()
    if data["version"] == 2:
        if not isinstance(data.get("files"), dict):
            raise ValueError("缺少单文件用量明细")
        for path, entry in data["files"].items():
            if path not in merged or not isinstance(entry, dict) \
                    or not usage._is_count(entry.get("offset")) or entry["offset"] < 0 \
                    or not isinstance(entry.get("tail_sha256"), str):
                raise ValueError("用量历史文件标识损坏")
            part = _read_rows(entry.get("rows"))
            _subtract(rest, part)    # 明细必须能从汇总中完整扣回
            files[path] = {"offset": entry["offset"], "tail_sha256": entry["tail_sha256"], "rows": part}
    legacy = bool(rest) or any(Path(key).parent.name != "subagents" for key in merged - files.keys())
    return {"merged": merged, "projects": known, "rows": rows, "files": files, "legacy": legacy}


def _signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return path, stat.st_ino, stat.st_mtime_ns, stat.st_size


def load_usage_history(mon):
    """只将文件不存在视作空历史。读取失败不缓存，修复文件后下次请求即可恢复。"""
    with mon.history_lock:
        path = mon._usage_history_path()
        try:
            signature = _signature(path)
            if signature is None:
                mon._usage_history = None
                return _empty()
            if mon._usage_history is not None and mon._usage_history["signature"] == signature:
                return mon._usage_history
            history = _decode(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RecursionError) as exc:
            return {**_empty(), "error": str(exc)}
        history["signature"] = signature
        mon._usage_history = history
        return history


def _bucket_rows(project, buckets, agents):
    """在线与历史共用，包含每个子代理尚未封口的最后一条消息。"""
    rows = {}

    def add(key, vals):
        day, _, model = key.partition("|")
        usage.bucket_add(rows, (day or "?", model, project), vals, vals[4])

    for key, vals in buckets.items():
        add(key, vals)
    for au in agents.values():
        for key, vals in au.buckets.items():
            add(key, vals)
        pending = au.pending_row()
        if pending is not None:
            add(*pending)
    return rows


def _encode_rows(rows):
    return [[*key, *vals] for key, vals in sorted(rows.items())]


def _save(path, history, signature):
    payload = {"version": 2, "merged": sorted(history["merged"]),
               "projects": sorted(history["projects"]), "rows": _encode_rows(history["rows"]),
               "files": {key: {**entry, "rows": _encode_rows(entry["rows"])}
                         for key, entry in sorted(history["files"].items())}}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix="usage-history-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        if _signature(path) != signature:
            raise OSError("归档期间历史文件已变化，保留原文件待重试")
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass


def archive_dead_usage(mon, dead):
    """失败返回 False，调用方保留扫描缓存供重试。写前必须重新验证磁盘上的历史。

    同一 SID 仍在其它路径在线（文件被移动）或同一路径已恢复时跳过，不与在线用量
    重复；同一 SID 的多份死转录只归档 last_event_ts 最新的一份。
    """
    with mon.history_lock:
        mon._usage_history = None
        history = load_usage_history(mon)
        if "error" in history:
            util.safe_log(f"[usage] 用量历史保存失败: 不能读取原文件，拒绝覆盖: {history['error']}", flush=True)
            return False
        merged, known = set(history["merged"]), set(history["projects"])
        files = history["files"].copy()
        rows = {k: list(v) for k, v in history["rows"].items()}
        # 待清理的 key 必须排除，否则死条目会把自己算成“在线”，永远不归档。
        dead_keys = set(dead)
        with mon.lock:
            online_paths = {str(s.path) for s in mon.sessions.values()
                            if not s.is_subagent and str(s.path) not in dead_keys}
            online_sids = {}
            for s in mon.sessions.values():
                if not s.is_subagent and str(s.path) not in dead_keys:
                    online_sids.setdefault(s.id, set()).add(str(s.path))
        groups = {}
        for key, entry in dead.items():
            if key in merged and key not in files:
                continue    # v1 只知道已经并过，不能再叠加一次
            if Path(key).parent.name == "subagents":
                merged.add(key)  # 子代理自己的缓存条目不并桶，已在父转录中
                continue
            if Path(key).exists() or key in online_paths:
                continue    # 同一路径已恢复：在线用量优先
            if _path_sid(key) in online_sids:
                continue    # 同一 SID 已在其它路径在线（移动场景）
            state = entry.get("session") if isinstance(entry, dict) else None
            if not isinstance(state, dict):
                return False
            groups.setdefault(_path_sid(key), []).append((key, state))
        # 同一 SID 只归档最近事件的一条；相同时间取路径字符串最大的一条，结果稳定。
        roots = {}
        for items in groups.values():
            key, state = max(items, key=lambda item: (item[1].get("last_event_ts") or 0, item[0]))
            cwd = state.get("cwd")
            root = util.project_root(cwd) if isinstance(cwd, str) and cwd else None
            if root:
                known.add(root)
            roots[key] = root
        # 整批项目根连同在线会话和历史一起归并，不能依赖缓存条目的顺序。
        with mon.lock:
            pmap = mon.project_map(known) if known else {}
        for key, root in roots.items():
            entry = dead[key]
            state = entry["session"]
            project = str(pmap.get(root) or root or Path(key).parent.name)
            part = _bucket_rows(project, usage.buckets_from_list(state.get("usage_buckets")),
                                usage.AgentUsage.from_list(state.get("agent_usage")))
            current = {"offset": entry.get("offset", 0), "tail_sha256": entry.get("tail_sha256", ""),
                       "rows": part}
            # 同一 SID 在历史里最多留一条：先扣掉其它路径的旧贡献。
            sid = _path_sid(key)
            for other in [p for p in files if p != key and _path_sid(p) == sid]:
                _subtract(rows, files[other]["rows"])
                files.pop(other)
                merged.discard(other)
            if key in files:
                if current == files[key]:
                    continue
                _subtract(rows, files[key]["rows"])
            for row, vals in part.items():
                usage.bucket_add(rows, row, vals, vals[4])
            files[key] = current
            merged.add(key)
        if merged == history["merged"] and files == history["files"] and known == history["projects"]:
            return True
        try:
            _save(mon._usage_history_path(), {"merged": merged, "projects": known,
                                              "rows": rows, "files": files}, history.get("signature"))
        except (OSError, ValueError, TypeError) as exc:
            util.safe_log(f"[usage] 用量历史保存失败: {exc}", flush=True)
            return False
        mon._usage_history = None
        return True


def reconcile_online(mon):
    """清理历史里 SID 已在新路径在线的旧归档条目；成功（含无变化）返回 True。"""
    with mon.history_lock:
        mon._usage_history = None
        history = load_usage_history(mon)
        if "error" in history:
            util.safe_log(f"[usage] 用量历史对账失败: 不能读取原文件，拒绝覆盖: {history['error']}", flush=True)
            return False
        merged = set(history["merged"])
        files = history["files"].copy()
        rows = {k: list(v) for k, v in history["rows"].items()}
        with mon.lock:
            online_sids = {}
            for s in mon.sessions.values():
                if not s.is_subagent:
                    online_sids.setdefault(s.id, set()).add(str(s.path))
        changed = False
        for key in list(files):
            if Path(key).parent.name == "subagents":
                continue
            paths = online_sids.get(_path_sid(key))
            if not paths or key in paths:
                continue    # 未在线，或同一路径在线：由 usage_report 的在线值替换历史
            _subtract(rows, files[key]["rows"])
            files.pop(key)
            merged.discard(key)
            changed = True
        if not changed:
            return True
        try:
            _save(mon._usage_history_path(), {"merged": merged, "projects": set(history["projects"]),
                                              "rows": rows, "files": files}, history.get("signature"))
        except (OSError, ValueError, TypeError) as exc:
            util.safe_log(f"[usage] 用量历史对账失败: {exc}", flush=True)
            return False
        mon._usage_history = None
        return True


def usage_report(mon, days=None):
    """按天、模型、项目汇总；已恢复的转录只取在线用量，不再叠加历史。"""
    now = util.now_ts()
    today = usage.local_day(now)
    since = None if days is None else usage.local_day(now - (max(1, min(365, int(days))) - 1) * 86400)
    with mon.history_lock:
        history = load_usage_history(mon)
        with mon.lock:
            pmap = mon.project_map()
            online = [sess for sess in mon.sessions.values() if not sess.is_subagent]
            online_paths = [str(sess.path) for sess in online]
            # 同一 SID 可能出现在多个项目目录：在线表按 unique_sessions 的口径
            # 只取最近活跃的一份，避免复制目录后用量翻倍。
            best = {}
            for sess in online:
                cur = best.get(sess.id)
                if cur is None or sess.last_event_ts > cur.last_event_ts:
                    best[sess.id] = sess
            targets = [(sess, str(mon.project_of(sess, pmap) or util.project_root(sess.cwd)
                                  or sess.path.parent.name))
                       for sess in best.values()]
    tables = {"day": {}, "model": {}, "project": {}}
    first_day = None

    def include(rows):
        nonlocal first_day
        for (day, model, project), vals in rows.items():
            if day != "?" and (first_day is None or day < first_day):
                first_day = day
            if since is not None and (day == "?" or day < since):
                continue
            for kind, name in (("day", day), ("model", model), ("project", project)):
                usage.bucket_add(tables[kind], name, vals, vals[4])

    pending = 0
    historical = history["rows"].copy()
    # 所有在线路径的归档贡献都要冲抵；在线行本身只按去重后的 targets 计一次。
    for path in online_paths:
        archived = history["files"].get(path)
        if archived is not None:
            _subtract(historical, archived["rows"])
    for sess, project in targets:
        with sess.usage_lock:
            rows = _bucket_rows(project, sess.usage_buckets, sess.agent_usage)
            if sess.usage_v != config.USAGE_VERSION or sess.agent_pending \
                    or any(not au.has_buckets for au in sess.agent_usage.values()):
                pending += 1
        include(rows)
    include(historical)
    report = {"today": today, "first_day": first_day, "pending": pending}
    for kind, table in tables.items():
        # 日期升序，模型与项目按输入量降序、同量按名称。
        names = sorted(table) if kind == "day" else sorted(table, key=lambda k: (-table[k][0], k))
        report[kind + "s"] = [{kind: name, **dict(zip(usage.CHANNELS, table[name])),
                               "messages": table[name][4]} for name in names]
    if "error" in history:
        report["warning"] = "用量历史读取失败，仅显示在线用量，未覆盖原文件。"
    elif history.get("legacy"):
        report["warning"] = _LEGACY_WARNING
    return report
