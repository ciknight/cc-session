"""离线验证用量历史的替换、写保护和旧扫描缓存迁移。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
from claude_sessions import config, usage


def line(mid, values, date="2026-10-01", model="first", side=False):
    return (json.dumps({
        "type": "assistant", "timestamp": date + "T12:00:00Z", "isSidechain": side,
        "message": {"id": mid, "model": model, "content": [], "usage": dict(zip(
            ("input_tokens", "output_tokens", "cache_read_input_tokens",
             "cache_creation_input_tokens"), values))},
    }) + "\n").encode()


class UsageRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.object(config, "CLAUDE_DIR", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = self.root / "projects" / "p" / "s.jsonl"
        self.path.parent.mkdir(parents=True)
        self.agent = self.path.parent / "s" / "subagents" / "agent-a.jsonl"
        self.agent.parent.mkdir(parents=True)
        self.history = self.root / "claude-sessions" / "usage-history.json"
        self.history.parent.mkdir(parents=True)
        self.cache = self.history.parent / "scan-cache.json"

    def scan(self):
        mon = monitor.Monitor(600)
        mon.usage_recount_inline = True
        mon.scan_once()
        mon.save_scan_cache()
        return mon

    def test_history_is_replaced_after_restore_append_and_cleanup(self):
        content = line("a", (7, 1, 8, 2))
        self.path.write_bytes(content)
        self.agent.write_bytes(line("b", (2, 3, 5, 7), model="agent", side=True))
        initial = self.scan().usage_report()
        self.path.unlink()
        self.assertEqual(self.scan().usage_report(), initial)
        self.path.write_bytes(content)
        mon = self.scan()
        self.assertEqual(mon.usage_report(), initial)
        with self.path.open("ab") as stream:
            stream.write(line("c", (4, 8, 16, 32), "2026-10-02", "new"))
        mon.scan_once()
        mon.save_scan_cache()
        updated = mon.usage_report()
        self.assertEqual(updated["projects"], [{"project": "p", "input": 13, "output": 12,
                         "cache_read": 29, "cache_creation": 41, "messages": 3}])
        content = self.path.read_bytes()
        self.path.unlink()
        self.assertEqual(self.scan().usage_report(), updated)
        # 主转录身份不变，子代理未封口消息变大也应替换。
        self.path.write_bytes(content)
        self.agent.write_bytes(line("b", (52, 3, 5, 7), model="agent", side=True))
        revised = self.scan().usage_report()
        self.assertEqual(revised["projects"][0]["input"], 63)
        self.path.unlink()
        self.assertEqual(self.scan().usage_report(), revised)
        self.assertEqual(self.scan().usage_report(), revised)

    def test_broken_history_blocks_overwrite_and_keeps_retry_snapshot(self):
        self.path.write_bytes(line("a", (1, 2, 3, 4)))
        self.scan()
        self.path.unlink()
        for raw in (b"{", b"null", b'{"version":99,"merged":[],"rows":[]}',
                    b'{"version":1,"merged":[],"rows":[[1]]}',
                    b'{"version":2,"merged":[],"rows":[],"projects":[],"files":{"x":{}}}'):
            with self.subTest(raw=raw):
                self.history.write_bytes(raw)
                mon = self.scan()
                self.assertEqual(self.history.read_bytes(), raw)
                self.assertIn(str(self.path), json.loads(self.cache.read_bytes())["files"])
                self.assertTrue(mon.usage_report()["warning"])
        self.history.write_text('{"version":1,"merged":[],"rows":[]}', encoding="utf-8")
        self.assertEqual(self.scan().usage_report()["projects"][0]["input"], 1)

    def test_read_error_after_successful_report_does_not_overwrite(self):
        self.history.write_text('{"version":1,"merged":[],"rows":[]}', encoding="utf-8")
        raw = self.history.read_bytes()
        mon = monitor.Monitor(600)
        mon.usage_report()  # 先预热读缓存；归档不能相信这时的旧快照。
        dead = {str(self.path): {"session": {"usage_buckets": [["?|m", 1, 2, 3, 4, 1]]}}}
        with patch.object(Path, "read_text", side_effect=PermissionError("busy")):
            self.assertFalse(mon._archive_dead_usage(dead))
        self.assertEqual(self.history.read_bytes(), raw)
        self.assertTrue(mon._archive_dead_usage(dead))
        self.assertEqual(mon.usage_report()["models"][0]["input"], 1)

    def test_usage_report_dedupes_same_sid_online_copies(self):
        # 先给旧路径留一份归档贡献，再让两份同 SID 同时在线：
        # 在线行只算最近活跃的一份，旧归档贡献仍要冲抵。
        mon = monitor.Monitor(600)
        first = monitor.Session("s", self.root / "projects" / "a" / "s.jsonl")
        first.cwd = str(self.root / "a")
        first.last_event_ts = 1
        first.usage_buckets = {"2026-10-01|m": [1, 0, 0, 0, 1]}
        dead = {str(first.path): {
            "session": {"cwd": first.cwd, "usage_buckets": [["2026-10-01|m", 1, 0, 0, 0, 1]]},
            "offset": 1, "tail_sha256": "a",
        }}
        self.assertTrue(mon._archive_dead_usage(dead))
        second = monitor.Session("s", self.root / "projects" / "b" / "s.jsonl")
        second.cwd = str(self.root / "b")
        second.last_event_ts = 2
        second.usage_buckets = {"2026-10-01|m": [5, 0, 0, 0, 1]}
        mon.sessions = {str(first.path): first, str(second.path): second}
        report = mon.usage_report()
        self.assertEqual(sum(row["input"] for row in report["projects"]), 5)
        self.assertEqual(report["pending"], 0)

    def test_changed_history_is_not_clobbered_while_writing(self):
        mon = monitor.Monitor(600)
        dead = {str(self.path): {"session": {"usage_buckets": [["?|m", 1, 2, 3, 4, 1]]}}}
        original = json.dump

        def another_writer(*args, **kwargs):
            original(*args, **kwargs)
            self.history.write_bytes(b'{"version":99}')

        with patch.object(json, "dump", side_effect=another_writer):
            self.assertFalse(mon._archive_dead_usage(dead))
        self.assertEqual(self.history.read_bytes(), b'{"version":99}')
        self.assertEqual(list(self.history.parent.glob("usage-history-*.tmp")), [])

    def test_restoring_one_of_two_shared_rows_keeps_the_other(self):
        other = self.path.with_name("other.jsonl")
        self.path.write_bytes(line("a", (1, 2, 3, 4)))
        other.write_bytes(line("b", (7, 11, 13, 17)))
        initial = self.scan().usage_report()
        self.path.unlink()
        other.unlink()
        self.assertEqual(self.scan().usage_report(), initial)
        self.path.write_bytes(line("a", (1, 2, 3, 4)))
        self.assertEqual(self.scan().usage_report(), initial)
        self.path.write_bytes(line("a", (4, 3, 2, 1), model="other"))
        current = self.scan().usage_report()
        self.assertEqual([(r["model"], r["input"]) for r in current["models"]],
                         [("first", 7), ("other", 4)])
        self.path.unlink()
        self.assertEqual(self.scan().usage_report(), current)

    def test_legacy_aggregate_is_never_guessed_or_discarded(self):
        old = {"version": 1, "merged": [str(self.path)], "projects": ["old"],
               "rows": [["2026-10-01", "first", "p", 17, 2, 1, 0, 2]]}
        self.history.write_text(json.dumps(old), encoding="utf-8")
        self.path.write_bytes(line("a", (2, 3, 5, 7)))
        mon = self.scan()
        self.assertIn("无法精确对账", mon.usage_report()["warning"])
        other = self.path.with_name("other.jsonl")
        other.write_bytes(line("b", (7, 11, 13, 17)))
        self.scan()
        self.path.unlink()
        other.unlink()
        archived = self.scan().usage_report()
        self.assertEqual(archived["projects"][0]["input"], 24)
        self.assertIn("无法精确对账", archived["warning"])
        saved = json.loads(self.history.read_bytes())
        self.assertIn("old", saved["projects"])
        self.assertEqual(set(saved["merged"]), {str(self.path), str(other)})

    def test_truncated_agent_rebuilds_unsealed_values_even_after_restart(self):
        self.path.write_bytes(line("a", (7, 11, 13, 17)))
        sealed = line("first", (1, 2, 3, 4), side=True)
        low = line("open", (2, 3, 5, 7), side=True)
        high = line("open", (20, 30, 50, 70), side=True)
        self.agent.write_bytes(sealed + low + high)
        mon = self.scan()
        self.agent.write_bytes(sealed + low)
        mon._scan_agent_usage(mon.by_sid("s"), self.path)
        self.assertEqual(mon.usage_report()["projects"][0]["input"], 10)
        mon.save_scan_cache()
        self.agent.write_bytes(sealed)
        mon = self.scan()
        self.assertEqual(mon.usage_report()["projects"], [{"project": "p", "input": 8,
                         "output": 13, "cache_read": 16, "cache_creation": 21, "messages": 2}])
        self.assertIsNone(mon.by_sid("s").agent_usage[self.agent.name].pending_row())

    def test_agent_replay_defers_reset_until_the_read_succeeds(self):
        self.path.write_bytes(line("main", (1, 0, 0, 0)))
        self.agent.write_bytes(line("open", (10, 0, 0, 0), side=True))
        self.scan()
        self.agent.write_bytes(line("open", (2, 0, 0, 0), side=True))
        with patch.object(config, "AGENT_USAGE_TICK_BYTES", 0):
            mon = self.scan()
        sess = mon.by_sid("s")
        self.assertEqual(sess.summary(600)["subagent_tokens"]["input"], 10)
        with patch.object(usage, "scan_usage_lines", return_value=None):
            mon._scan_agent_usage(sess, self.path)
        self.assertEqual(sess.summary(600)["subagent_tokens"]["input"], 10)
        mon._scan_agent_usage(sess, self.path)
        self.assertEqual(sess.summary(600)["subagent_tokens"]["input"], 2)

    def test_migration_matches_clean_replay_with_buffer_and_cross_day_topups(self):
        first = line("a", (5, 3, 2, 0))
        buffered = line(None, (1, 2, 3, 4), model="buffered")
        later = line("a", (8, 1, 2, 5), "2026-10-03", "later")
        self.path.write_bytes(first + buffered + later[:20])
        with patch.object(config, "SCAN_MAX_LINES_PER_TICK", 1):
            self.scan()
        cache = json.loads(self.cache.read_bytes())
        entry = cache["files"][str(self.path)]
        self.assertTrue(entry["buf"])
        entry["session"]["usage_v"] = config.USAGE_VERSION - 1
        self.cache.write_text(json.dumps(cache), encoding="utf-8")
        self.path.write_bytes(first + buffered + later)
        with patch.object(monitor.Monitor, "_start_usage_recount_thread"):
            mon = monitor.Monitor(600)
            mon.scan_once()
            job = mon.usage_recount_queue.get_nowait()
            self.assertEqual(job[2], len(first))
            self.assertTrue(mon._apply_usage_recount(job, usage.recount(self.path, job[2])))
        with self.path.open("ab") as stream:
            stream.write(line("a", (9, 2, 8, 6), "2026-10-04", "last"))
        mon.scan_once()
        self.cache.unlink()
        clean = self.scan()
        migrated, expected = mon.by_sid("s"), clean.by_sid("s")
        for attr in ("tokens", "subagent_tokens", "assistant_msgs", "usage_buckets"):
            self.assertEqual(getattr(migrated, attr), getattr(expected, attr), attr)
        self.assertEqual(migrated.usage_seen.to_list(), expected.usage_seen.to_list())
        self.assertEqual(mon.usage_report(), clean.usage_report())

    def test_dead_path_skipped_when_sid_is_online_elsewhere(self):
        # 同一 SID 已在新路径在线：旧路径不归档
        mon = monitor.Monitor(600)
        live = monitor.Session("s", self.root / "projects" / "new" / "s.jsonl")
        live.cwd = str(self.root / "workspace")
        live.last_event_ts = 20
        mon.sessions[str(live.path)] = live
        dead = {str(self.path): {
            "session": {"cwd": live.cwd, "last_event_ts": 10,
                        "usage_buckets": [["2026-10-01|m", 1, 2, 3, 4, 1]]},
            "offset": 10, "tail_sha256": "x",
        }}
        self.assertTrue(mon._archive_dead_usage(dead))
        if self.history.exists():
            history = json.loads(self.history.read_text(encoding="utf-8"))
            self.assertNotIn(str(self.path), history["merged"])
            self.assertNotIn(str(self.path), history["files"])
        self.assertEqual(mon.usage_report()["projects"], [])

    def test_only_newest_dead_copy_per_sid_is_archived(self):
        # 同一 SID 的两份死转录：只归档 last_event_ts 较新的那份
        mon = monitor.Monitor(600)
        old = str(self.path)
        newer = str(self.root / "projects" / "other" / "s.jsonl")
        dead = {
            old: {"session": {"cwd": str(self.root / "a"), "last_event_ts": 1,
                              "usage_buckets": [["2026-10-01|m", 1, 0, 0, 0, 1]]},
                  "offset": 1, "tail_sha256": "a"},
            newer: {"session": {"cwd": str(self.root / "b"), "last_event_ts": 9,
                                "usage_buckets": [["2026-10-02|m", 5, 0, 0, 0, 1]]},
                    "offset": 2, "tail_sha256": "b"},
        }
        self.assertTrue(mon._archive_dead_usage(dead))
        history = json.loads(self.history.read_text(encoding="utf-8"))
        self.assertEqual(set(history["files"]), {newer})
        self.assertEqual(mon.usage_report()["projects"][0]["input"], 5)

    def test_same_path_reappearing_is_not_archived(self):
        self.path.write_bytes(b"")            # 文件已回到原路径
        mon = monitor.Monitor(600)
        back = monitor.Session("s", self.path)
        back.cwd = str(self.root / "workspace")
        mon.sessions[str(self.path)] = back
        dead = {str(self.path): {
            "session": {"cwd": back.cwd, "usage_buckets": [["2026-10-01|m", 1, 0, 0, 0, 1]]},
            "offset": 0, "tail_sha256": "",
        }}
        self.assertTrue(mon._archive_dead_usage(dead))
        history_path = self.history
        merged = json.loads(history_path.read_text(encoding="utf-8"))["merged"] if history_path.exists() else []
        self.assertNotIn(str(self.path), merged)

    def test_reconcile_online_removes_stale_archived_sid(self):
        # 先按“文件已清理”归档旧路径，再让同一 SID 在新路径在线；
        # 重载/启动的 reconcile 必须把旧归档行扣掉。
        mon = monitor.Monitor(600)
        dead = {str(self.path): {
            "session": {"cwd": str(self.root / "old"), "last_event_ts": 1,
                        "usage_buckets": [["2026-10-01|m", 7, 2, 0, 0, 1]]},
            "offset": 1, "tail_sha256": "a",
        }}
        self.assertTrue(mon._archive_dead_usage(dead))
        live = monitor.Session("s", self.root / "projects" / "new" / "s.jsonl")
        live.cwd = str(self.root / "new")
        mon.sessions[str(live.path)] = live
        from claude_sessions import usage_history
        self.assertTrue(usage_history.reconcile_online(mon))
        history = json.loads(self.history.read_text(encoding="utf-8"))
        self.assertEqual(history["files"], {})
        self.assertNotIn(str(self.path), history["merged"])
        self.assertEqual(mon.usage_report()["projects"], [])

    def test_archiving_new_dead_copy_replaces_old_sid_entry(self):
        # 先归档旧死副本，再归档同 SID 的新死副本：历史里只保留新副本。
        mon = monitor.Monitor(600)
        old = str(self.path)
        newer = str(self.root / "projects" / "other" / "s.jsonl")
        old_dead = {old: {
            "session": {"cwd": str(self.root / "old"), "last_event_ts": 1,
                        "usage_buckets": [["2026-10-01|m", 1, 0, 0, 0, 1]]},
            "offset": 1, "tail_sha256": "a",
        }}
        new_dead = {newer: {
            "session": {"cwd": str(self.root / "new"), "last_event_ts": 9,
                        "usage_buckets": [["2026-10-02|m", 5, 0, 0, 0, 1]]},
            "offset": 2, "tail_sha256": "b",
        }}
        self.assertTrue(mon._archive_dead_usage(old_dead))
        self.assertTrue(mon._archive_dead_usage(new_dead))
        history = json.loads(self.history.read_text(encoding="utf-8"))
        self.assertEqual(set(history["files"]), {newer})
        self.assertEqual(set(history["merged"]), {newer})
        self.assertEqual(mon.usage_report()["projects"][0]["input"], 5)
