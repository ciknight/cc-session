import json
import os
from concurrent.futures import ThreadPoolExecutor
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import session_preferences as prefs


class PreferenceTests(unittest.TestCase):
    def test_model_validation(self):
        for model in (None, "opus", "custom/model-v2", "供应商模型"):
            self.assertEqual(prefs.validate_model(model), model)
        for model in ("", " opus", "opus ", "--dangerous", "x\ny", "a\x7fb", 1, [], {}, "x" * 257):
            with self.subTest(model=model), self.assertRaises(ValueError):
                prefs.validate_model(model)

    def test_arguments_keep_default_and_override_only_model(self):
        args = ["--model", "sonnet", "--verbose", "--model=haiku"]
        self.assertEqual(prefs.model_args(args, None), args)
        self.assertEqual(prefs.model_args(args, "custom"), ["--verbose", "--model=custom"])
        self.assertEqual(args[1], "sonnet")
        self.assertEqual(prefs.default_model(args), "haiku")

    def test_default_effort_reads_last_valid_effort_argument(self):
        self.assertIsNone(prefs.default_effort([]))
        self.assertEqual(prefs.default_effort(["--effort", "ultra", "--effort=max"]), "max")
        self.assertEqual(prefs.default_effort(["--verbose", "--effort", "high"]), "high")
        self.assertEqual(prefs.default_effort(["--effort=low", "--effort=max"]), "max")
        self.assertIsNone(prefs.default_effort(["--effort=ultra"]))
        self.assertIsNone(prefs.default_effort(["--effort=max", "--effort", "ultra"]))

    def test_persist_and_clear_by_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private" / "preferences.json"
            store = prefs.ModelPreferences(path)
            store.set("a", "opus")
            store.set("b", "sonnet")
            loaded = prefs.ModelPreferences(path)
            self.assertEqual(loaded.get("a"), "opus")
            loaded.set("a", None)
            self.assertIsNone(loaded.get("a"))
            self.assertEqual(loaded.get("b"), "sonnet")
            self.assertEqual(json.loads(path.read_text("utf-8"))["version"], 1)

    def test_write_failure_does_not_change_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = prefs.ModelPreferences(Path(tmp) / "preferences.json")
            store.set("a", "opus")
            with patch("session_preferences.os.replace", side_effect=OSError("fail")):
                with self.assertRaises(ValueError):
                    store.set("a", "sonnet")
            self.assertEqual(store.get("a"), "opus")

    def test_cleanup_failure_does_not_mask_save_error(self):
        # 主写入失败后临时文件清理也失败时，对外仍应是保存失败的
        # ValueError 文案，而不是清理动作的 OSError
        with tempfile.TemporaryDirectory() as tmp:
            store = prefs.ModelPreferences(Path(tmp) / "preferences.json")
            store.set("a", "opus")
            with patch("session_preferences.os.replace", side_effect=OSError("disk")), \
                    patch("session_preferences.os.unlink", side_effect=OSError("locked")):
                with self.assertRaises(ValueError) as ctx:
                    store.set("a", "sonnet")
            self.assertIn("模型偏好保存失败", str(ctx.exception))
            self.assertEqual(store.get("a"), "opus")

    def test_corrupt_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "preferences.json"
            path.write_text("broken", encoding="utf-8")
            store = prefs.ModelPreferences(path)
            self.assertIsNone(store.get("a"))
            self.assertTrue(store.error)
            with self.assertRaises(ValueError):
                store.set("a", "opus")
            self.assertEqual(path.read_text("utf-8"), "broken")

    def test_new_session_binding_does_not_replace_later_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = prefs.ModelPreferences(Path(tmp) / "preferences.json")
            store.set("a", "sonnet")
            store.bind("a", "opus")
            self.assertEqual(store.get("a"), "sonnet")
            store.bind("b", "opus")
            self.assertEqual(store.get("b"), "opus")


class ApprovalPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "approvals.json"
        self.addCleanup(self.tmp.cleanup)

    def test_default_full_and_persist(self):
        store = prefs.ApprovalPreferences(self.path)
        self.assertEqual(store.get("sid-1"), "full")
        store.set("sid-1", "ask")
        self.assertEqual(prefs.ApprovalPreferences(self.path).get("sid-1"), "ask")

    def test_invalid_mode_rejected(self):
        store = prefs.ApprovalPreferences(self.path)
        with self.assertRaises(ValueError):
            store.set("sid-1", "bypass")

    def test_plan_and_accept_edits_are_valid_modes(self):
        store = prefs.ApprovalPreferences(self.path)
        self.assertEqual(prefs.APPROVAL_MODES, ("ask", "auto", "full", "plan", "acceptEdits"))
        for mode in ("plan", "acceptEdits"):
            store.set("sid-1", mode)
            self.assertEqual(prefs.ApprovalPreferences(self.path).get("sid-1"), mode)
        with self.assertRaises(ValueError) as caught:
            store.set("sid-1", "bypassPermissions")
        self.assertIn("plan / acceptEdits", str(caught.exception))

    def test_corrupt_file_does_not_overwrite(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{broken", encoding="utf-8")
        store = prefs.ApprovalPreferences(self.path)
        self.assertTrue(store.error)
        with self.assertRaises(ValueError):
            store.set("sid-1", "auto")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{broken")


class MetadataValidationTests(unittest.TestCase):
    def test_alias_normalization_and_length_boundary(self):
        for value, expected in ((None, None), ("", None), ("   ", None),
                                ("  会话名称  ", "会话名称"),
                                (" " + "名" * 120 + " ", "名" * 120)):
            with self.subTest(value=value):
                self.assertEqual(prefs.validate_metadata_patch({"alias": value}),
                                 {"alias": expected})
        for value in ("名" * 121, 1, False, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                prefs.validate_metadata_patch({"alias": value})

    def test_controls_rejected_before_trimming(self):
        for value in ("\nname", "name\t", "\r", "\t", "a\x00b", "a\x7fb",
                      "a\x85b", "a​b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                prefs.validate_metadata_patch({"alias": value})

    def test_boolean_fields_require_actual_bool(self):
        for field in ("pinned", "archived"):
            for value in (True, False):
                self.assertEqual(prefs.validate_metadata_patch({field: value}), {field: value})
            for value in (0, 1, None, "true", [], {}):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    prefs.validate_metadata_patch({field: value})

    def test_empty_unknown_and_non_dict_rejected(self):
        for value in ({}, None, [], "alias", {"metadata_revision": 1}, {"revision": 1},
                      {"alias": "ok", "unknown": True}, {1: True}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                prefs.validate_metadata_patch(value)

    def test_normalization_returns_independent_partial_copy(self):
        original = {"alias": "  名称  ", "pinned": True}
        result = prefs.validate_metadata_patch(original)
        self.assertEqual(result, {"alias": "名称", "pinned": True})
        self.assertEqual(original, {"alias": "  名称  ", "pinned": True})
        result["pinned"] = False
        self.assertTrue(original["pinned"])


class SessionMetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "private" / "session-metadata.json"
        self.addCleanup(self.tmp.cleanup)

    def defaults(self, revision=0):
        return {"alias": None, "pinned": False, "archived": False,
                "metadata_revision": revision}

    def test_default_does_not_create_file(self):
        store = prefs.SessionMetadata(self.path)
        self.assertEqual(store.get("a"), self.defaults())
        self.assertFalse(self.path.exists())

    def test_partial_update_clear_and_session_isolation(self):
        store = prefs.SessionMetadata(self.path)
        self.assertEqual(store.update("a", {"alias": "  名称  "}),
                         dict(self.defaults(1), alias="名称"))
        store.update("a", {"pinned": True})
        self.assertEqual(store.update("a", {"archived": True}),
                         {"alias": "名称", "pinned": True, "archived": True,
                          "metadata_revision": 3})
        self.assertEqual(store.get("b"), self.defaults())
        store.update("b", {"alias": "另一会话"})
        store.update("a", {"alias": "   ", "pinned": False, "archived": False})
        self.assertEqual(store.get("a"), self.defaults(4))
        self.assertEqual(store.get("b"), dict(self.defaults(1), alias="另一会话"))
        data = json.loads(self.path.read_text("utf-8"))
        self.assertEqual(data, {"version": 1, "sessions": {
            "a": {"alias": None, "pinned": False, "archived": False, "revision": 4},
            "b": {"alias": "另一会话", "pinned": False, "archived": False, "revision": 1}}})

    def test_pin_and_archive_remain_independent(self):
        store = prefs.SessionMetadata(self.path)
        store.update("a", {"pinned": True})
        store.update("a", {"archived": True})
        self.assertEqual(store.update("a", {"archived": False}),
                         dict(self.defaults(3), pinned=True))
        store.update("a", {"archived": True})
        self.assertEqual(store.update("a", {"pinned": False}),
                         dict(self.defaults(5), archived=True))

    def test_revision_persists_across_restart_and_default_reset(self):
        store = prefs.SessionMetadata(self.path)
        store.update("a", {"alias": "名称"})
        store.update("a", {"alias": None})
        loaded = prefs.SessionMetadata(self.path)
        self.assertEqual(loaded.get("a"), self.defaults(2))
        self.assertEqual(loaded.update("a", {"pinned": True}),
                         dict(self.defaults(3), pinned=True))
        self.assertEqual(prefs.SessionMetadata(self.path).get("a"),
                         dict(self.defaults(3), pinned=True))

    def test_get_and_update_return_copies(self):
        store = prefs.SessionMetadata(self.path)
        initial = store.get("a")
        initial["alias"] = "外部修改"
        self.assertEqual(store.get("a"), self.defaults())
        result = store.update("a", {"alias": "名称"})
        result["alias"] = "外部修改"
        result["metadata_revision"] = 99
        snapshot = store.get("a")
        snapshot["pinned"] = True
        self.assertEqual(store.get("a"), dict(self.defaults(1), alias="名称"))

    def test_invalid_update_leaves_disk_and_memory_unchanged(self):
        store = prefs.SessionMetadata(self.path)
        store.update("a", {"alias": "名称"})
        before = self.path.read_bytes()
        for value in ({}, {"pinned": 1}, {"alias": "bad\n"}, {"revision": 20}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                store.update("a", value)
        self.assertEqual(store.get("a"), dict(self.defaults(1), alias="名称"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_threaded_partial_updates_merge_without_lost_fields_or_revisions(self):
        store = prefs.SessionMetadata(self.path)
        barrier = threading.Barrier(3)

        def update_field(field, value):
            barrier.wait(timeout=10)
            for _ in range(10):
                store.update("a", {field: value})

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(update_field, field, value) for field, value in
                       (("alias", "名称"), ("pinned", True), ("archived", True))]
            for future in futures:
                future.result(timeout=30)
        expected = {"alias": "名称", "pinned": True, "archived": True,
                    "metadata_revision": 30}
        self.assertEqual(store.get("a"), expected)
        self.assertEqual(prefs.SessionMetadata(self.path).get("a"), expected)

    def test_corrupt_versions_structures_and_records_block_all_writes(self):
        valid = {"alias": None, "pinned": False, "archived": False, "revision": 1}
        bad_records = [None, [], {}, dict(valid, alias=123), dict(valid, alias="bad\n"),
                       dict(valid, pinned=1), dict(valid, archived=None),
                       dict(valid, revision=True), dict(valid, revision=-1),
                       dict(valid, revision=1.5), dict(valid, extra="unknown")]
        documents = ["broken", "[]", '{"version":2,"sessions":{}}',
                     '{"version":true,"sessions":{}}', '{"version":1}',
                     '{"version":1,"sessions":[]}']
        documents += [json.dumps({"version": 1, "sessions": {"good": valid, "bad": record}})
                      for record in bad_records]
        self.path.parent.mkdir(parents=True)
        for document in documents:
            with self.subTest(document=document):
                self.path.write_text(document, encoding="utf-8")
                store = prefs.SessionMetadata(self.path)
                self.assertEqual(store.get("good"), self.defaults())
                with self.assertRaises(ValueError):
                    store.update("new", {"pinned": True})
                self.assertEqual(self.path.read_text("utf-8"), document)

    def test_invalid_utf8_blocks_writes(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"\xff")
        store = prefs.SessionMetadata(self.path)
        self.assertEqual(store.get("a"), self.defaults())
        with self.assertRaises(ValueError):
            store.update("a", {"pinned": True})
        self.assertEqual(self.path.read_bytes(), b"\xff")

    def test_replace_failure_preserves_memory_disk_and_revision_and_cleans_temp(self):
        store = prefs.SessionMetadata(self.path)
        store.update("a", {"alias": "名称"})
        before = self.path.read_bytes()
        with patch("session_preferences.os.replace", side_effect=OSError("fail")):
            with self.assertRaises(ValueError):
                store.update("a", {"pinned": True})
        self.assertEqual(store.get("a"), dict(self.defaults(1), alias="名称"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(store.update("a", {"archived": True})["metadata_revision"], 2)

    def test_fsync_failure_does_not_commit_memory_or_replace_file(self):
        store = prefs.SessionMetadata(self.path)
        with patch("session_preferences.os.fsync", side_effect=OSError("fail")):
            with self.assertRaises(ValueError):
                store.update("a", {"pinned": True})
        self.assertEqual(store.get("a"), self.defaults())
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_atomic_write_uses_same_directory_and_commits_memory_after_replace(self):
        store = prefs.SessionMetadata(self.path)
        original_replace = prefs.os.replace

        def replace(source, target):
            self.assertEqual(Path(source).parent, self.path.parent)
            self.assertEqual(Path(target), self.path)
            self.assertEqual(store.sessions, {})
            data = json.loads(Path(source).read_text("utf-8"))
            self.assertEqual(data["sessions"]["a"]["revision"], 1)
            original_replace(source, target)

        with patch("session_preferences.os.replace", side_effect=replace), \
                patch("session_preferences.os.fsync", wraps=prefs.os.fsync) as fsync:
            store.update("a", {"pinned": True})
        fsync.assert_called_once()
        self.assertEqual(store.get("a"), dict(self.defaults(1), pinned=True))


class ProjectStarsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "private" / "project-stars.json"
        self.addCleanup(self.tmp.cleanup)

    def test_star_unstar_persist_and_keep_order(self):
        store = prefs.ProjectStars(self.path)
        self.assertEqual(store.list(), [])
        self.assertEqual(store.snapshot(), ([], 0))
        self.assertFalse(self.path.exists())
        self.assertEqual(store.set("/b/project", True),
                         ("/b/project", ["/b/project"], 1, True))
        self.assertEqual(store.set("/a/project", True)[1:], (["/b/project", "/a/project"], 2, True))
        self.assertEqual(store.snapshot(), (["/b/project", "/a/project"], 2))
        loaded = prefs.ProjectStars(self.path)
        self.assertEqual(loaded.snapshot(), (["/b/project", "/a/project"], 2))
        self.assertEqual(loaded.set("/b/project", False)[1:], (["/a/project"], 3, True))
        # 取消一个本来就没星标的路径、或重复星标已存在的路径：不写文件、不推进 revision
        before = self.path.read_bytes()
        self.assertEqual(loaded.set("/x", False), ("/x", ["/a/project"], 3, False))
        self.assertEqual(loaded.set("/a/project", True)[2:], (3, False))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(before), {
            "version": 1, "starred": ["/a/project"], "revision": 3})

    def test_legacy_file_without_revision_loads_as_zero(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 1, "starred": ["/a"]}), encoding="utf-8")
        store = prefs.ProjectStars(self.path)
        self.assertEqual(store.snapshot(), (["/a"], 0))
        self.assertEqual(store.set("/b", True)[2:], (1, True))
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["revision"], 1)

    def test_star_limit_is_enforced(self):
        with patch.object(prefs, "MAX_STARRED_PROJECTS", 2):
            store = prefs.ProjectStars(self.path)
            store.set("/a", True)
            store.set("/b", True)
            with self.assertRaises(ValueError):
                store.set("/c", True)
            self.assertEqual(store.snapshot(), (["/a", "/b"], 2))
            # 已达到上限时仍可取消星标
            self.assertEqual(store.set("/a", False)[1:], (["/b"], 3, True))

    def test_path_and_flag_validation(self):
        for cwd in ("", " /x", "/x ", "a\nb", "a\x00b", 1, None, ["/x"]):
            with self.subTest(cwd=cwd), self.assertRaises(ValueError):
                prefs.validate_project_path(cwd)
        store = prefs.ProjectStars(self.path)
        with self.assertRaises(ValueError):
            store.set("/x", 1)
        with self.assertRaises(ValueError):
            store.set("/x", "true")

    def test_corrupt_documents_block_writes_and_are_not_overwritten(self):
        documents = ["broken", "[]", '{"version":2,"starred":[]}',
                     '{"version":true,"starred":[]}', '{"version":1}',
                     '{"version":1,"starred":{}}', '{"version":1,"starred":["/a","/a"]}',
                     '{"version":1,"starred":[],"revision":-1}',
                     '{"version":1,"starred":[],"revision":true}',
                     '{"version":1,"starred":[],"revision":1.5}',
                     json.dumps({"version": 1, "starred": ["bad\n"]})]
        self.path.parent.mkdir(parents=True)
        for document in documents:
            with self.subTest(document=document):
                self.path.write_text(document, encoding="utf-8")
                store = prefs.ProjectStars(self.path)
                self.assertEqual(store.list(), [])
                self.assertTrue(store.error)
                with self.assertRaises(prefs.PreferenceStoreError):
                    store.set("/x", True)
                self.assertEqual(self.path.read_text("utf-8"), document)

    def test_replace_failure_preserves_memory_and_disk(self):
        store = prefs.ProjectStars(self.path)
        store.set("/a", True)
        before = self.path.read_bytes()
        with patch("session_preferences.os.replace", side_effect=OSError("fail")):
            with self.assertRaises(prefs.PreferenceStoreError):
                store.set("/b", True)
        self.assertEqual(store.snapshot(), (["/a"], 1))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class EffortPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "efforts.json"
        self.addCleanup(self.tmp.cleanup)

    def test_validate_effort(self):
        self.assertEqual(prefs.validate_effort("low"), "low")
        self.assertEqual(prefs.validate_effort("high"), "high")
        self.assertEqual(prefs.validate_effort("xhigh"), "xhigh")
        self.assertEqual(prefs.validate_effort("max"), "max")
        self.assertIsNone(prefs.validate_effort("default"))
        for level in ("", "default ", "high ", "ultra", None, 1, [], {}):
            with self.subTest(level=level), self.assertRaises(ValueError):
                prefs.validate_effort(level)

    def test_arguments_override_only_effort(self):
        args = ["--effort", "low", "--verbose", "--effort=high"]
        self.assertEqual(prefs.effort_args(args, None), args)
        self.assertEqual(prefs.effort_args(args, "medium"), ["--verbose", "--effort=medium"])
        self.assertEqual(args[1], "low")

    def test_persist_and_clear_by_session(self):
        store = prefs.EffortPreferences(self.path)
        self.assertIsNone(store.get("a"))
        store.set("a", "high")
        store.set("b", "low")
        self.assertEqual(prefs.EffortPreferences(self.path).get("a"), "high")
        store.set("a", None)
        self.assertIsNone(store.get("a"))
        self.assertEqual(store.get("b"), "low")
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["version"], 1)

    def test_invalid_level_rejected_and_corrupt_file(self):
        store = prefs.EffortPreferences(self.path)
        with self.assertRaises(ValueError):
            store.set("a", "ultra")
        self.assertIsNone(store.get("a"))
        self.path.write_text("broken", encoding="utf-8")
        broken = prefs.EffortPreferences(self.path)
        self.assertTrue(broken.error)
        with self.assertRaises(ValueError):
            broken.set("a", "low")
        self.assertEqual(self.path.read_text("utf-8"), "broken")

    def test_bind_does_not_replace_later_choice(self):
        store = prefs.EffortPreferences(self.path)
        store.set("a", "low")
        store.bind("a", "high")
        self.assertEqual(store.get("a"), "low")
        store.bind("b", "medium")
        self.assertEqual(store.get("b"), "medium")


class ProfilePreferenceTests(unittest.TestCase):
    def test_validate_profile_name_follows_cc_switch_rules(self):
        for name in ("glm", "my_prof.v2", "中文配置", "_a", "配置1-2.3",
                     "a" * 120, "a-b", "_a-b.c"):
            self.assertEqual(prefs.validate_profile_name(name), name)
        for name in ("", "../x", "a/b", "a\\b", ".x", "-a", "a.", "con", "prn",
                     "aux", "nul", "com1", "COM1.json", "lpt9", "lpt9.txt",
                     "con.anything", "a" * 121, "a b", "a\nb", "a:b",
                     None, 1, [], {}):
            with self.subTest(name=name), self.assertRaises(ValueError):
                prefs.validate_profile_name(name)

    def test_profile_preferences_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private" / "profile-preferences.json"
            store = prefs.ProfilePreferences(path)
            self.assertIsNone(store.get("a"))
            self.assertEqual(store.set("a", "glm"), "glm")
            self.assertEqual(store.set("b", "my_prof.v2"), "my_prof.v2")
            self.assertEqual(prefs.ProfilePreferences(path).get("a"), "glm")
            self.assertEqual(json.loads(path.read_text("utf-8")), {
                "version": 1, "profiles": {"a": "glm", "b": "my_prof.v2"}})
            store.bind("a", "kimi")
            self.assertEqual(store.get("a"), "glm")
            store.bind("c", "中文配置")
            self.assertEqual(store.get("c"), "中文配置")
            store.set("a", None)
            self.assertIsNone(store.get("a"))
            self.assertIsNone(prefs.ProfilePreferences(path).get("a"))
            self.assertEqual(store.get("b"), "my_prof.v2")
            for bad in ("../x", "con", "", 7):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    store.set("x", bad)
            path.write_text("broken", encoding="utf-8")
            broken = prefs.ProfilePreferences(path)
            self.assertEqual(broken.error,
                             "profile 偏好文件无法读取或格式损坏，请先修复或移走该文件")
            with self.assertRaises(ValueError):
                broken.set("a", "glm")
            self.assertEqual(path.read_text("utf-8"), "broken")
            # 损坏记录或非字符串值同样按损坏处理
            for document in ('{"version":1,"profiles":{"a":1}}',
                             '{"version":1,"profiles":{"a":"../x"}}',
                             '{"version":2,"profiles":{}}',
                             '{"version":1,"profiles":[]}'):
                path.write_text(document, encoding="utf-8")
                bad = prefs.ProfilePreferences(path)
                self.assertTrue(bad.error, document)
                with self.assertRaises(ValueError):
                    bad.set("a", "glm")
                self.assertEqual(path.read_text("utf-8"), document)

    def test_profile_preferences_save_failure_preserves_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile-preferences.json"
            store = prefs.ProfilePreferences(path)
            store.set("a", "glm")
            with patch("session_preferences.os.replace", side_effect=OSError("fail")):
                with self.assertRaises(ValueError) as caught:
                    store.set("a", "kimi")
            self.assertIn("profile 偏好保存失败", str(caught.exception))
            self.assertEqual(store.get("a"), "glm")


class CCSwitchProjectPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "private" / "cc-switch-projects.json"
        self.project = self.root / "ProjectDir"
        self.project.mkdir()

    def test_project_cc_preferences_partial_update_and_key_normalization(self):
        store = prefs.CCSwitchProjectPreferences(self.path)
        self.assertIsNone(store.get(str(self.project)))
        self.assertEqual(prefs.default_project_key(str(self.project)),
                         prefs.default_project_key(str(self.project).replace("\\", "/")))
        if os.name == "nt":
            self.assertEqual(prefs.default_project_key(str(self.project)),
                             prefs.default_project_key(str(self.project).upper()))
        result = store.set(str(self.project), profile="glm")
        self.assertEqual(result, {"profile": "glm", "model": None})
        # 只改 model 保留 profile
        self.assertEqual(store.set(str(self.project).replace("\\", "/"), model="glm-5.4"),
                         {"profile": "glm", "model": "glm-5.4"})
        self.assertEqual(store.get(str(self.project)),
                         {"profile": "glm", "model": "glm-5.4"})
        # profile 变化不自动清 model（清空由调用方传 model=None）
        store.set(str(self.project), profile="kimi")
        self.assertEqual(store.get(str(self.project)),
                         {"profile": "kimi", "model": "glm-5.4"})
        # UNSET 保持原值
        store.set(str(self.project), model=None)
        self.assertEqual(store.get(str(self.project)), {"profile": "kimi", "model": None})
        data = json.loads(self.path.read_text("utf-8"))
        self.assertEqual(data, {"version": 1, "projects": {
            prefs.default_project_key(str(self.project)): {"profile": "kimi", "model": None}}})
        # 值与现状相同不写文件
        with patch("session_preferences._atomic_json_dump") as dump:
            store.set(str(self.project), profile="kimi", model=None)
            store.set(str(self.project))
            dump.assert_not_called()
        # 两项 None 删除记录
        self.assertEqual(store.set(str(self.project), profile=None, model=None),
                         {"profile": None, "model": None})
        self.assertIsNone(store.get(str(self.project)))
        self.assertEqual(prefs.CCSwitchProjectPreferences(self.path).get(str(self.project)), None)
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["projects"], {})
        # 校验
        for kwargs in ({"profile": "../x"}, {"profile": "con"}, {"model": "--bad"},
                       {"model": " x"}, {"model": 3}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                store.set(str(self.project), **kwargs)
        with self.assertRaises(ValueError):
            prefs.default_project_key(" bad")
        with self.assertRaises(ValueError):
            store.get("")

    def test_project_cc_corrupt_file_refuses_write_and_errors(self):
        self.path.parent.mkdir(parents=True)
        for document in ("broken", "[]", '{"version":2,"projects":{}}',
                         '{"version":1,"projects":[]}',
                         '{"version":1,"projects":{"x":[]}}',
                         '{"version":1,"projects":{"x":{"profile":"../bad","model":null}}}',
                         '{"version":1,"projects":{"x":{"profile":"glm","model":"bad model"}}}',
                         '{"version":1,"projects":{"x":{"profile":"glm","model":null,"extra":1}}}'):
            with self.subTest(document=document):
                self.path.write_text(document, encoding="utf-8")
                store = prefs.CCSwitchProjectPreferences(self.path)
                self.assertEqual(store.error,
                                 "cc-switch 项目配置文件无法读取或格式损坏，请先修复或移走该文件")
                with self.assertRaises(ValueError):
                    store.set(str(self.project), profile="glm")
                self.assertEqual(self.path.read_text("utf-8"), document)
        # 保存失败文案
        self.path.unlink()
        store = prefs.CCSwitchProjectPreferences(self.path)
        with patch("session_preferences.os.replace", side_effect=OSError("disk")):
            with self.assertRaises(ValueError) as caught:
                store.set(str(self.project), profile="glm")
        self.assertIn("cc-switch 项目配置保存失败，请检查目录权限或磁盘空间",
                      str(caught.exception))
        self.assertIsNone(store.get(str(self.project)))


if __name__ == "__main__":
    unittest.main()
