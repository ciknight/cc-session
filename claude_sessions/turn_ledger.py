"""没跑完的托管回合登记表（claude-sessions/hosted-turns.json）。

托管进程开始执行一轮时登记，从命令行拿到终态时销掉；进程退出不销——服务被硬杀
也能留下记录，下次启动时表里残留的就是"没跑完"的回合。只登记正在执行的回合，
不登记排队中的消息。

这是运行态的簿记而不是用户数据：加载宽松（坏记录丢掉、文件坏了按空表起步，
说明写进 error），读不了或写不了都不抛给调用方，内存表照常更新。
只用一把自己的锁，持有它时不拿别的锁。
"""
import json
import os
import tempfile
import threading
from pathlib import Path

from . import util


# 登记时写下的字段；落盘与对外读取只认这些
FIELDS = ("cwd", "started_at", "prompt", "approval", "effort", "model", "hosted_id")
# 提示词摘要最多保留的字数
PROMPT_LIMIT = 200


def _normalize(info):
    """整理成可落盘的记录：prompt 截到 PROMPT_LIMIT 字，可选字段不是字符串就记 None。"""
    info = info if isinstance(info, dict) else {}
    cwd = info.get("cwd")
    if isinstance(cwd, os.PathLike):
        cwd = os.fspath(cwd)
    prompt = info.get("prompt")
    rec = {"cwd": cwd if isinstance(cwd, str) else None,
           "started_at": info.get("started_at"),
           "prompt": prompt[:PROMPT_LIMIT] if isinstance(prompt, str) else "",
           "approval": info.get("approval")}
    for field in ("effort", "model", "hosted_id"):
        value = info.get(field)
        rec[field] = value if isinstance(value, str) else None
    return rec


def _valid(rec):
    """加载时的单条校验：cwd 非空字符串、started_at 是数字、prompt 与 approval 是字符串。"""
    if not isinstance(rec, dict):
        return False
    started_at = rec.get("started_at")
    return (isinstance(rec.get("cwd"), str) and bool(rec["cwd"])
            and isinstance(started_at, (int, float)) and not isinstance(started_at, bool)
            and isinstance(rec.get("prompt"), str)
            and isinstance(rec.get("approval"), str))


class TurnLedger:
    """会话 id -> 正在执行的托管回合；每次变化都原子落盘。

    `error` 是最近一次读不了或写不了时的说明，正常为 None（写成功后清空）。
    """

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.turns = {}
        self.error = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.error = f"托管回合登记表无法读取: {self.path}"
            return
        if (not isinstance(data, dict) or data.get("version") != 1
                or not isinstance(data.get("turns"), dict)):
            self.error = "托管回合登记表格式或版本不支持"
            return
        self.turns = {sid: _normalize(rec) for sid, rec in data["turns"].items()
                      if isinstance(sid, str) and _valid(rec)}

    def get(self, sid):
        """返回记录的副本；没有登记时为 None。"""
        with self.lock:
            rec = self.turns.get(sid)
        return dict(rec) if rec else None

    def all(self):
        """{会话 id: 记录副本}。"""
        with self.lock:
            return {sid: dict(rec) for sid, rec in self.turns.items()}

    def begin(self, sid, info):
        """登记（同一会话再次登记即覆盖）这一轮正在执行。"""
        rec = _normalize(info)
        with self.lock:
            self.turns[sid] = rec
            self._save()
            return dict(rec)

    def finish(self, sid, expected=None):
        """只清理当前 job 登记过的回合，不覆盖接管后的登记。"""
        return self._remove(sid, expected)

    def restore_if_absent(self, sid, info):
        """启动失败时只恢复空槽；不能覆盖后来登记的回合。"""
        with self.lock:
            if sid not in self.turns:
                self.turns[sid] = _normalize(info)
                self._save()

    def discard(self, sid, expected=None):
        """忽略或续跑时只销掉核对过的那一轮。"""
        return self._remove(sid, expected)

    def _remove(self, sid, expected=None):
        with self.lock:
            if sid not in self.turns or (expected is not None and self.turns[sid] != expected):
                return False
            del self.turns[sid]
            self._save()
            return True

    def _save(self):
        """原子落盘：同目录临时文件 + fsync + replace。调用者持有 lock。

        失败只把说明写进 error 并打印一行，内存表照常有效：登记是旁路簿记，
        磁盘满之类的故障不能拖垮托管流程。
        """
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temp = tempfile.mkstemp(prefix="hosted-turns-", suffix=".tmp",
                                        dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "turns": self.turns}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
            temp = None
            self.error = None
        except (OSError, TypeError, ValueError) as e:
            # TypeError/ValueError：记录里有落不了盘的值。无论哪种，内存表照常有效
            self.error = f"托管回合登记保存失败: {e}"
            util.safe_log(f"[hosted] 托管回合登记保存失败: {e}")
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
