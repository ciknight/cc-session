"""token 用量去重算术：解析路径（handle_line）、旧缓存重算路径与独立子代理
转录的用量统计共用。

Claude Code 把同一条 assistant 消息按 content block 写成多行，每行带一份相同的
usage。按 message.id 只计一次：新 id 计入一条消息，重复 id 不计消息、某通道数值
变大时只补差值。<synthetic> 与 isApiErrorMessage 行不计；没有可用 id 的行各算一次。
"""
import json
import math
from collections import OrderedDict

from . import config

CHANNELS = ("input", "output", "cache_read", "cache_creation")
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
               "cache_creation_input_tokens")

# recount 被要求中止时的返回值：调用方不得把结果并回会话
RECOUNT_ABORTED = object()


def _num(value):
    """用量数值只收非负的整数或有限浮点（取整），字符串/None/负数/NaN 一律当 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value >= 0 else 0
    if isinstance(value, float) and math.isfinite(value):
        return max(0, int(value))
    return 0


def usage_record(obj):
    """可计的 assistant 行返回 (message_id 或 None, 四通道数值, 是否 sidechain 行)，
    不是可计的行返回 None。没有 usage 的 assistant 行四通道为 0，仍可计消息数。"""
    if not isinstance(obj, dict) or obj.get("type") != "assistant" \
            or obj.get("isApiErrorMessage"):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    model = msg.get("model")
    # <synthetic> 是错误/占位消息的模型名，没有真实用量
    if isinstance(model, str) and model.startswith("<synthetic"):
        return None
    raw = msg.get("usage")
    raw = raw if isinstance(raw, dict) else {}
    values = tuple(_num(raw.get(key)) for key in _USAGE_KEYS)
    mid = msg.get("id")
    if not isinstance(mid, str) or not mid:
        mid = None
    return mid, values, bool(obj.get("isSidechain"))


class UsageSeen:
    """最近若干个 message.id -> [input, output, cache_read, cache_creation, side]。

    有序字典按首次出现的顺序保留最近 limit 个 id（未指定时每次读
    config.USAGE_SEEN_LIMIT）；值是 [input, output, cache_read, cache_creation, side]。
    side 记 0/1：记下这条消息被计进了哪个字典，旧缓存重算据此拆分跨缓存边界的消息。
    """

    def __init__(self, limit=None):
        self._limit = limit
        self.items = OrderedDict()
        # 重算已登记、尚未应用：跨缓存边界的消息要留给 merge_tail 拆分，期间不淘汰
        self.hold = False

    @property
    def limit(self):
        return self._limit if self._limit is not None else config.USAGE_SEEN_LIMIT

    def is_new(self, mid):
        """没有可用 id 的行每次都算新消息。"""
        return mid is None or mid not in self.items

    def trim(self):
        """hold 释放后裁剪回上限：淘汰最旧的。"""
        limit = max(0, self.limit)
        while len(self.items) > limit:
            self.items.popitem(last=False)

    def record(self, mid, values, side):
        """登记一条可计的行，返回本次应累计的四通道数值。"""
        values = tuple(values)
        if mid is None:
            return values
        rec = self.items.get(mid)
        if rec is None:
            self.items[mid] = [*values, 1 if side else 0]
            limit = max(0, self.limit)
            while not self.hold and len(self.items) > limit:
                self.items.popitem(last=False)
            return values
        delta = []
        for i in range(4):
            diff = values[i] - rec[i]
            delta.append(diff if diff > 0 else 0)
            if diff > 0:
                rec[i] = values[i]
        # 记录保留各通道出现过的最大值：数值变小不回退累计，之后也只与最大值比较，
        # 同一消息累计进来的正好是它最终（最大）的用量
        return tuple(delta)

    def to_list(self):
        items = list(self.items.items())
        limit = self.limit
        if limit <= 0:
            return []
        return [[mid, *rec] for mid, rec in items[-limit:]]

    @classmethod
    def from_list(cls, items):
        """从落盘的列表恢复；只收长度为 6、mid 为非空字符串、数值为整数的条目。"""
        seen = cls()
        for item in (items if isinstance(items, list) else []):
            if not isinstance(item, (list, tuple)) or len(item) != 6:
                continue
            mid, *rest = item
            if not isinstance(mid, str) or not mid:
                continue
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in rest):
                continue
            seen.items[mid] = [*rest[:4], 1 if rest[4] else 0]
        limit = max(0, seen.limit)
        while len(seen.items) > limit:
            seen.items.popitem(last=False)
        return seen

    def merge_tail(self, tail):
        """把重算得到的尾部 id 并入，返回 (carried, msgs)。

        carried 是"跨缓存边界的消息"已被轮询线程计入、要从重算之后的增量里扣掉的
        数值（按主链/子代理分开，只扣两半里较小的部分，这条消息按较大值计一次）；
        msgs 是其中主链消息的条数（sidechain 行不计 assistant_msgs，没有消息数可扣）。
        """
        merged = OrderedDict()
        for item in tail:
            merged[item[0]] = list(item[1:])
        carried = {"tokens": [0, 0, 0, 0], "subagent_tokens": [0, 0, 0, 0]}
        msgs = 0
        for mid, rec in self.items.items():
            if mid in merged:
                bucket = "subagent_tokens" if rec[4] else "tokens"
                for i in range(4):
                    # 只扣掉两半里较小的部分：这条消息最终按较大的数值计一次
                    carried[bucket][i] += min(rec[i], merged[mid][i])
                    merged[mid][i] = max(merged[mid][i], rec[i])
                if not rec[4]:
                    msgs += 1   # sidechain 行本就不计 assistant_msgs，只有主链消息有消息数可扣
            else:
                merged[mid] = list(rec)
        limit = self.limit
        if limit > 0:
            merged = OrderedDict(list(merged.items())[-limit:])
        else:
            merged = OrderedDict()
        self.items = merged
        return {k: tuple(v) for k, v in carried.items()}, msgs


# AgentUsage 里"没有未封口消息"的标记
_NO_OPEN = object()


class AgentUsage:
    """一份独立子代理转录的用量累计：与主会话同一套按 message.id 去重的算术，
    但每份只落盘 6 个数。

    tokens 是已"封口"消息的四通道合计；offset 是最后读到、尚未封口的那条消息
    第一行的文件位置；open_id/open 是这条消息的 id 与各通道最大值（不落盘）；
    pos 是已解析到的文件位置（不落盘），下次从这里接着读。

    不保存 message.id：offset 永远停在一条消息的起点，而这条消息的用量不在
    tokens 里。重启后从 offset 重读，它被原样读回未封口状态，不多算不少算；
    被落盘位置劈开的只可能是这一条消息。
    """

    def __init__(self, offset=0, tokens=(0, 0, 0, 0)):
        self.offset = offset
        self.tokens = list(tokens)
        self.pos = offset
        self.open_id = _NO_OPEN
        self.open = [0, 0, 0, 0]

    def _seal(self):
        """未封口的消息计入 tokens。"""
        for i in range(4):
            self.tokens[i] += self.open[i]
        self.open = [0, 0, 0, 0]

    def feed(self, line_start, line_end, mid, values):
        """喂一行可计的 assistant 行。

        同一 id 的后续行各通道取最大；出现不同 id 时上一条封口、offset 移到新消息
        第一行的起点；没有可用 id 的行自成一条消息、立即封口，offset 越过这一行。
        """
        if self.open_id is not _NO_OPEN and mid is not None and mid == self.open_id:
            for i in range(4):
                if values[i] > self.open[i]:
                    self.open[i] = values[i]
            return
        if self.open_id is not _NO_OPEN:
            self._seal()                 # 换了一条消息：上一条封口
        self.offset = line_start
        self.open_id = mid
        self.open = list(values)
        if mid is None:                  # 没有可用 id 的行自成一条消息，立即封口
            self._seal()
            self.offset = line_end
            self.open_id = _NO_OPEN

    def total(self):
        """对外数值：已封口 + 未封口。"""
        return [self.tokens[i] + self.open[i] for i in range(4)]

    def state(self):
        """落盘用的 5 个数：[offset, input, output, cache_read, cache_creation]。"""
        return [self.offset, *self.tokens]

    def copy(self):
        """副本：增量读取先喂给副本、读完再整体替换，读失败时原状态不动。"""
        dup = AgentUsage(self.offset, self.tokens)
        dup.pos, dup.open_id, dup.open = self.pos, self.open_id, list(self.open)
        return dup

    @classmethod
    def to_list(cls, mapping):
        """落盘为 [[文件名, offset, 四通道], …]，按文件名排序。"""
        return [[name, *mapping[name].state()] for name in sorted(mapping)]

    @classmethod
    def from_list(cls, items):
        """从落盘的列表恢复；只收 name 为非空字符串、后跟 5 个非负整数的条目。"""
        out = {}
        for item in (items if isinstance(items, list) else []):
            if not isinstance(item, (list, tuple)) or len(item) != 6:
                continue
            name, *rest = item
            if not isinstance(name, str) or not name:
                continue
            if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                       for v in rest):
                continue
            out[name] = cls(rest[0], rest[1:])
        return out


def _line_record(raw):
    if b"assistant" not in raw:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:          # 含 JSONDecodeError / UnicodeDecodeError
        return None
    return usage_record(obj)


def recount(path, limit, is_subagent=False, should_stop=None, pause=None):
    """把文件的 [0, limit) 按同一套算术重算一遍。

    返回 {"tokens", "subagent_tokens", "assistant_msgs", "tail"}；tail 是区域内
    最后 USAGE_SEEN_LIMIT 个 id 的列表。分块读取，块与块之间按换行切出完整行，
    区域末尾尚未换行的半行丢弃（它还在轮询线程的 buf 里等解析）。
    每块处理完调用一次 pause(0.01) 让出 GIL；每轮开头 should_stop() 为真即返回
    RECOUNT_ABORTED，调用方不得应用。文件打不开或读失败返回 None。
    """
    limit = max(0, int(limit))
    tokens = dict.fromkeys(CHANNELS, 0)
    subagent_tokens = dict.fromkeys(CHANNELS, 0)
    msgs = 0
    seen = UsageSeen()
    pos = 0
    carry = b""
    try:
        with open(path, "rb") as f:
            while pos < limit:
                if should_stop is not None and should_stop():
                    return RECOUNT_ABORTED
                chunk = f.read(min(config.USAGE_RECOUNT_CHUNK_BYTES, limit - pos))
                if not chunk:
                    break
                pos += len(chunk)
                data = carry + chunk
                cut = data.rfind(b"\n")
                if cut < 0:
                    carry = data
                else:
                    carry = data[cut + 1:]
                    for raw in data[:cut].split(b"\n"):
                        rec = _line_record(raw)
                        if rec is None:
                            continue
                        mid, values, chain_side = rec
                        # 子代理自身的转录每行都是 sidechain：它的用量仍记在主字典
                        side = chain_side and not is_subagent
                        new = seen.is_new(mid)
                        delta = seen.record(mid, values, side)
                        if new and not chain_side:
                            msgs += 1
                        target = subagent_tokens if side else tokens
                        for i, name in enumerate(CHANNELS):
                            target[name] += delta[i]
                if pause is not None:
                    pause(0.01)
    except OSError:
        return None
    return {"tokens": tokens, "subagent_tokens": subagent_tokens,
            "assistant_msgs": msgs, "tail": seen.to_list()}


def scan_usage_lines(path, start, feed, limit=None, should_stop=None, pause=None):
    """读文件的 [start, limit)（limit 为 None 时读到文件末尾），把可计的 assistant
    行逐行交给 feed(行起点, 行终点, message_id, 四通道)。后台首读与轮询增量共用。

    区域末尾尚未换行的半行不交，返回它的起点作为下次的 start（读完即文件末尾）。
    分块读取，块与块之间调用 pause(0.01) 让出 GIL；每块开头 should_stop() 为真返回
    RECOUNT_ABORTED。文件打不开或读失败返回 None。
    """
    start = max(0, int(start))
    if limit is not None:
        limit = max(start, int(limit))
    base = start          # carry 在文件里的位置；区域末尾若有半行，它就是半行的起点
    read = start          # 已读到的文件位置
    carry = b""
    try:
        with open(path, "rb") as f:
            f.seek(start)
            while limit is None or read < limit:
                if should_stop is not None and should_stop():
                    return RECOUNT_ABORTED
                size = config.USAGE_RECOUNT_CHUNK_BYTES if limit is None \
                    else min(config.USAGE_RECOUNT_CHUNK_BYTES, limit - read)
                chunk = f.read(size)
                if not chunk:
                    break
                read += len(chunk)
                data = carry + chunk
                cut = data.rfind(b"\n")
                if cut < 0:
                    carry = data
                else:
                    for raw in data[:cut].split(b"\n"):
                        end = base + len(raw) + 1
                        rec = _line_record(raw)
                        if rec is not None:
                            feed(base, end, rec[0], rec[1])
                        base = end
                    carry = data[cut + 1:]
                # 只在后面还有数据要读时让出 GIL：最后一块之后循环即结束，
                # 不带着打开的文件句柄睡 10ms（Windows 上会挡住并发的删除/改名）
                if pause is not None and len(chunk) == size \
                        and (limit is None or read < limit):
                    pause(0.01)
    except OSError:
        return None
    return base
