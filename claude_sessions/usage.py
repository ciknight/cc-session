"""token 用量去重算术：解析路径（handle_line）、旧缓存重算路径与独立子代理
转录的用量统计共用。

Claude Code 把同一条 assistant 消息按 content block 写成多行，每行带一份相同的
usage。按 message.id 只计一次：新 id 计入一条消息，重复 id 不计消息、某通道数值
变大时只补差值。<synthetic> 与 isApiErrorMessage 行不计；没有可用 id 的行各算一次。

每条可计的行还按"本地日期|模型"进一个计数桶（用量面板按天、按模型汇总用）：
主转录的桶随 Session 落盘，子代理转录的桶随 AgentUsage 落盘，与 tokens 走同一套
去重和重启恢复——各桶四通道之和恒等于 tokens（子代理转录另加未封口的那条消息）。
"""
import json
import math
import os
import time
from collections import OrderedDict

from . import config, util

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


def _is_count(value):
    """落盘的计数只收整数（bool 是 int 的子类，但不是计数）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def local_day(epoch):
    """epoch（秒）的本地日期 "YYYY-MM-DD"；缺失或超出范围时为 None。"""
    if not epoch:
        return None
    try:
        return time.strftime("%Y-%m-%d", time.localtime(epoch))
    except (OverflowError, OSError, ValueError):
        return None


def bucket_key(epoch, model):
    """桶键 "本地日期|模型"：日期取行时间戳的本地日期，模型取 message.model。

    时间戳解析不了或模型名缺失各记 ?（日期未知的行在按天数查询时不计）。
    """
    day = local_day(epoch) or "?"
    return f"{day}|{model if isinstance(model, str) and model else '?'}"


def bucket_add(mapping, key, values, messages=0):
    """把四通道数值（与消息数）累加进桶；没有键的行不进桶。"""
    if key is None:
        return
    bucket = mapping.setdefault(key, [0, 0, 0, 0, 0])
    for i in range(4):
        bucket[i] += values[i]
    bucket[4] += messages


def buckets_to_list(mapping):
    """桶的落盘形式 [[键, input, output, cache_read, cache_creation, messages], …]，按键排序。"""
    return [[key, *mapping[key]] for key in sorted(mapping or {})]


def buckets_from_list(items):
    """从落盘的列表恢复；只收键为非空字符串、后跟 5 个非负整数的条目。"""
    out = {}
    for item in (items if isinstance(items, list) else []):
        if not isinstance(item, (list, tuple)) or len(item) != 6:
            continue
        key, *vals = item
        if not isinstance(key, str) or not key:
            continue
        if not all(_is_count(v) and v >= 0 for v in vals):
            continue
        out[key] = list(vals)
    return out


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
    """最近若干个 message.id -> [input, output, cache_read, cache_creation, side, key]。

    有序字典按首次出现的顺序保留最近 limit 个 id（未指定时每次读
    config.USAGE_SEEN_LIMIT）；值是 [input, output, cache_read, cache_creation, side, key]。
    side 记 0/1：记下这条消息被计进了哪个字典，旧缓存重算据此拆分跨缓存边界的消息。
    key 是这条消息第一次登记时所在的桶键，之后补的差值仍归这个桶；旧缓存恢复的
    记录没有键（None），它们的行不进桶。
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

    def record(self, mid, values, side, key=None):
        """登记一条可计的行，返回本次应累计的四通道数值。

        key 是这条消息所在的桶键；没有可用 id 的行每次都算新消息，不登记。
        """
        values = tuple(values)
        if mid is None:
            return values
        rec = self.items.get(mid)
        if rec is None:
            self.items[mid] = [*values, 1 if side else 0, key]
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

    @staticmethod
    def key_of(rec):
        """记录里的桶键；没有键（旧缓存恢复的记录）或键不是非空字符串时为 None。"""
        if len(rec) > 5 and isinstance(rec[5], str) and rec[5]:
            return rec[5]
        return None

    def to_list(self):
        items = list(self.items.items())
        limit = self.limit
        if limit <= 0:
            return []
        out = []
        for mid, rec in items[-limit:]:
            row = [mid, *rec[:5]]
            key = self.key_of(rec)
            if key is not None:
                row.append(key)
            out.append(row)
        return out

    @classmethod
    def from_list(cls, items):
        """从落盘的列表恢复；只收长度为 6 或 7、mid 为非空字符串、数值为整数的条目。

        第 7 个元素是桶键：旧缓存只有 6 个元素，键不是字符串的条目丢掉键、留下记录。
        """
        seen = cls()
        for item in (items if isinstance(items, list) else []):
            if not isinstance(item, (list, tuple)) or len(item) not in (6, 7):
                continue
            mid, *rest = item
            if not isinstance(mid, str) or not mid:
                continue
            if not all(_is_count(v) for v in rest[:5]):
                continue
            seen.items[mid] = [*rest[:4], 1 if rest[4] else 0, cls.key_of(rest)]
        limit = max(0, seen.limit)
        while len(seen.items) > limit:
            seen.items.popitem(last=False)
        return seen

    def merge_tail(self, tail):
        """把重算得到的尾部 id 并入，返回 (carried, msgs)。

        carried 是"跨缓存边界的消息"已被轮询线程计入、要从重算之后的增量里扣掉的
        数值（按主链/子代理分开，只扣两半里较小的部分，这条消息按较大值计一次）；
        msgs 是其中主链消息的条数（sidechain 行不计 assistant_msgs，没有消息数可扣）。
        并入后保留消息首次登记的桶键（重算区域优先）；后续差值仍进同一个桶。
        """
        merged = OrderedDict()
        for item in tail:
            # 区域记录补齐到 6 个元素：[四通道, side, 桶键]
            merged[item[0]] = [*item[1:5], 1 if item[5] else 0, self.key_of(item[1:])]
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
                if merged[mid][5] is None:
                    merged[mid][5] = self.key_of(rec)
            else:
                merged[mid] = list(rec)
        limit = self.limit
        if limit > 0:
            merged = OrderedDict(list(merged.items())[-limit:])
        else:
            merged = OrderedDict()
        self.items = merged
        return {k: tuple(v) for k, v in carried.items()}, msgs


def carried_buckets(seen, tail):
    """合并重算区域和轮询增量时各桶应扣掉的量；在 merge_tail 之前调用。

    增量桶扣掉整条重复消息，超出重算值的部分以负扣减补回首次登记的桶。两半在
    同一桶时，净扣减就是每通道较小值，与 merge_tail 返回的 carried 一致。
    """
    region = {item[0]: item[1:] for item in tail}
    out = {}
    for mid, rec in seen.items.items():
        key = UsageSeen.key_of(rec)
        if mid not in region or key is None:
            continue
        row = region[mid]
        bucket_add(out, key, rec, 0 if rec[4] else 1)
        excess = [min(0, row[i] - rec[i]) for i in range(4)]
        if any(excess):
            bucket_add(out, UsageSeen.key_of(row) or key, excess)
    return out


# AgentUsage 里"没有未封口消息"的标记
_NO_OPEN = object()
# 从落盘状态恢复出来的未封口消息：真实 id 没有保存，等重读时认领
_UNKNOWN_OPEN = object()


class AgentUsage:
    """一份独立子代理转录的用量累计：与主会话同一套按 message.id 去重的算术，
    但每份只落盘几个数。

    tokens 是已"封口"消息的四通道合计；offset 是最后读到、尚未封口的那条消息
    第一行的文件位置；open_id/open 是这条消息的 id 与各通道最大值（id 不落盘）；
    pos 是已解析到的文件位置（不落盘），下次从这里接着读。

    不保存 message.id：offset 永远停在一条消息的起点，而这条消息的用量不在
    tokens 里。重启后从 offset 重读，它被原样读回未封口状态，不多算不少算；
    被落盘位置劈开的只可能是这一条消息。

    buckets 是已封口消息按"本地日期|模型"的计数桶，随状态落盘（各桶四通道之和
    恒等于 tokens）；未封口消息的桶键与数值也一并落盘（open），重启后不必重读就能
    报出它——否则每份转录最后一条消息永远进不了用量面板。has_buckets 为假的是
    上一版落盘的旧状态（只有 6 个数、没有桶），由父会话整份重读一次补出桶。
    """

    def __init__(self, offset=0, tokens=(0, 0, 0, 0), buckets=None, has_buckets=True,
                 open_row=None, file_identity=None):
        self.file_identity = file_identity
        self.offset = offset
        self.tokens = list(tokens)
        self.pos = offset
        self.open_id = _NO_OPEN
        self.open = [0, 0, 0, 0]
        self.open_key = None
        self.buckets = {key: list(vals) for key, vals in (buckets or {}).items()}
        self.has_buckets = has_buckets
        if open_row is not None:
            # 未封口消息从落盘状态恢复：数值与桶键可用，id 等重读时认领
            self.open_id = _UNKNOWN_OPEN
            self.open_key = open_row[0]
            self.open = list(open_row[1:5])

    @property
    def needs_replay(self):
        """重启恢复的未封口行仅供报表；pos 未落盘，首次跟读也要防止尾部已截短。"""
        return self.open_id is _UNKNOWN_OPEN

    def reset_open(self):
        """从最后一条消息的起点重建尾部，不能拿截短前的最大值或模型参与去重。"""
        self.pos = self.offset
        self.open_id = _NO_OPEN
        self.open = [0, 0, 0, 0]
        self.open_key = None

    def _seal(self):
        """未封口的消息计入 tokens 与所在的桶。"""
        for i in range(4):
            self.tokens[i] += self.open[i]
        bucket_add(self.buckets, self.open_key, self.open, 1)
        self.open = [0, 0, 0, 0]
        self.open_key = None

    def feed(self, line_start, line_end, mid, values, meta=None):
        """喂一行可计的 assistant 行；meta 是 (行时间戳字符串, 模型)，用来算桶键。

        同一 id 的后续行各通道取最大；出现不同 id 时上一条封口、offset 移到新消息
        第一行的起点；没有可用 id 的行自成一条消息、立即封口，offset 越过这一行。
        """
        if self.needs_replay:
            self.reset_open()              # 重读覆盖暂存值，不能把暂存值封口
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
        # 没有行时间戳与模型（meta 为空）的消息不进桶；缺失的各记 ?
        self.open_key = bucket_key(util._parse_iso(meta[0]), meta[1]) if meta else None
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

    def bucket_list(self):
        """已封口消息的桶，落盘形式。"""
        return buckets_to_list(self.buckets)

    def pending_row(self):
        """未封口消息在报表里的那一行 (桶键, [四通道, 1])；没有未封口消息、
        或它没有桶键（不是按日期分桶的）时为 None。"""
        if self.open_id is _NO_OPEN or self.open_key is None:
            return None
        return self.open_key, [*self.open, 1]

    def copy(self):
        """副本：增量读取先喂给副本、读完再整体替换，读失败时原状态不动。"""
        dup = AgentUsage(self.offset, self.tokens, self.buckets, self.has_buckets,
                         file_identity=self.file_identity)
        dup.pos, dup.open_id, dup.open, dup.open_key = \
            self.pos, self.open_id, list(self.open), self.open_key
        return dup

    @classmethod
    def to_list(cls, mapping):
        """落盘为 [[文件名, offset, 四通道, 桶列表, 未封口消息], …]，按文件名排序。

        未封口消息是 [桶键, 四通道]，没有时为 None。还没有桶的旧状态（等待整份
        重读）仍按旧的 6 个元素写：落盘后重启，它才会被再次认出来重读。
        """
        out = []
        for name in sorted(mapping):
            au = mapping[name]
            row = [name, *au.state()]
            if au.has_buckets:
                row.append(au.bucket_list())
                pending = au.pending_row()
                row.append([pending[0], *pending[1][:4]] if pending else None)
                if au.file_identity is not None:
                    row.append(list(au.file_identity))
            out.append(row)
        return out

    @classmethod
    def from_list(cls, items):
        """从落盘的列表恢复；只收 name 为非空字符串、后跟 5 个非负整数的条目。

        6 个元素是旧格式（没有桶，has_buckets=False，等待整份重读）；7 个元素带
        桶列表、没有未封口消息；8 个元素再带未封口消息 [桶键, 四通道]（None 表示没有）；
        9 个元素最后带 [st_dev, st_ino]，用于检测原子换代。
        """
        out = {}
        for item in (items if isinstance(items, list) else []):
            if not isinstance(item, (list, tuple)) or len(item) not in (6, 7, 8, 9):
                continue
            name, *rest = item
            if not isinstance(name, str) or not name:
                continue
            if not all(_is_count(v) and v >= 0 for v in rest[:5]):
                continue
            if len(item) == 6:
                out[name] = cls(rest[0], rest[1:5], has_buckets=False)
                continue
            if not isinstance(item[6], list):
                continue
            open_row = None
            if len(item) >= 8 and isinstance(item[7], (list, tuple)) and len(item[7]) == 5 \
                    and isinstance(item[7][0], str) and item[7][0] \
                    and all(_is_count(v) and v >= 0 for v in item[7][1:]):
                open_row = item[7]
            identity = item[8] if len(item) == 9 else None
            if not (isinstance(identity, (list, tuple)) and len(identity) == 2
                    and all(_is_count(v) and v >= 0 for v in identity) and identity[1]):
                identity = None
            out[name] = cls(rest[0], rest[1:5], buckets_from_list(item[6]), True, open_row,
                            tuple(identity) if identity is not None else None)
        return out


def _line_record(raw):
    if b"assistant" not in raw:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:          # 含 JSONDecodeError / UnicodeDecodeError
        return None
    rec = usage_record(obj)
    if rec is None:
        return None
    # 末尾两个是算桶键用的 (行时间戳, 模型)，原始值即可：解析不了的各记 ?
    msg = obj.get("message")
    return (*rec, obj.get("timestamp"), msg.get("model"))


def recount(path, limit, is_subagent=False, should_stop=None, pause=None):
    """把文件的 [0, limit) 按同一套算术重算一遍。

    返回 {"tokens", "subagent_tokens", "assistant_msgs", "tail", "buckets"}；tail 是
    区域内最后 USAGE_SEEN_LIMIT 个 id 的列表（带桶键）；buckets 是各桶的列表形式，
    四通道之和等于 tokens 与 subagent_tokens 之和。分块读取，块与块之间按换行切出
    完整行，区域末尾尚未换行的半行丢弃（它还在轮询线程的 buf 里等解析）。
    每块处理完调用一次 pause(0.01) 让出 GIL；每轮开头 should_stop() 为真即返回
    RECOUNT_ABORTED，调用方不得应用。文件打不开或读失败返回 None。
    """
    limit = max(0, int(limit))
    tokens = dict.fromkeys(CHANNELS, 0)
    subagent_tokens = dict.fromkeys(CHANNELS, 0)
    msgs = 0
    buckets = {}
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
                        mid, values, chain_side, ts, model = rec
                        # 子代理自身的转录每行都是 sidechain：它的用量仍记在主字典
                        side = chain_side and not is_subagent
                        new = seen.is_new(mid)
                        # 桶键只在新消息时算：没有可用 id 的行每次都是新消息、各进各的桶
                        key = bucket_key(util._parse_iso(ts), model) if new else None
                        delta = seen.record(mid, values, side, key)
                        if not new:
                            # 重复行沿用这条消息第一次登记的桶
                            known = seen.items.get(mid)
                            key = UsageSeen.key_of(known) if known else None
                        if new and not chain_side:
                            msgs += 1
                        target = subagent_tokens if side else tokens
                        for i, name in enumerate(CHANNELS):
                            target[name] += delta[i]
                        bucket_add(buckets, key, delta, 1 if new and not chain_side else 0)
                if pause is not None:
                    pause(0.01)
    except OSError:
        return None
    return {"tokens": tokens, "subagent_tokens": subagent_tokens,
            "assistant_msgs": msgs, "tail": seen.to_list(),
            "buckets": buckets_to_list(buckets)}


def scan_usage_lines(path, start, feed, limit=None, should_stop=None, pause=None, *, identity=None):
    """读文件的 [start, limit)（limit 为 None 时读到文件末尾），把可计的 assistant
    行逐行交给 feed(行起点, 行终点, message_id, 四通道, (行时间戳, 模型))。
    后台首读与轮询增量共用。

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
            if identity is not None:
                st = os.fstat(f.fileno())
                if (st.st_dev, st.st_ino) != identity:
                    return None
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
                            feed(base, end, rec[0], rec[1], (rec[3], rec[4]))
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
