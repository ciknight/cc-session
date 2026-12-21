import json
import os
import tempfile
import unittest
from pathlib import Path

import cc_switch
from cc_switch import (
    KEEP_SECRET, MANAGED_KEYS, SwitchError, UNSAFE_KEYS, CCSwitch,
    build_settings, deep_merge, endpoint, list_profiles, load_profile_bundle,
    managed_key, model_options_from_env, model_settings, normalize_settings_env,
    profile_summary, redact_settings_content, restore_secret_placeholders,
    safe_url, validate_private, validate_settings,
)


def write_json(path, data, bom=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False)
    if bom:
        path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
    else:
        path.write_text(text, encoding="utf-8")
    return path


class PureLogicTests(unittest.TestCase):
    def test_validate_settings_and_private_rules(self):
        secret = "secret-sentinel-value"
        self.assertEqual(validate_settings({"env": {"A": secret}}), {"env": {"A": secret}})
        self.assertEqual(validate_settings({"model": "opus", "env": {}}),
                         {"model": "opus", "env": {}})
        for bad in (None, [], "x", 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_settings(bad)
        for bad in ({"model": ""}, {"model": "   "}, {"model": 1}, {"model": None},
                    {"env": []}, {"env": None}, {"env": {"": secret}},
                    {"env": {"A=B": secret}}, {"env": {"A\x00B": secret}},
                    {"env": {"A": 1}}, {"env": {"A": True}}, {"env": {"A": None}},
                    {"env": {"A": [secret]}}, {"env": {"A": "x\x00" + secret}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                validate_settings(bad, "source-secret-name")
            self.assertNotIn(secret, str(caught.exception))
            self.assertNotIn("source-secret-name", str(caught.exception))

        priv = {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://api.test"}
        self.assertIs(validate_private(priv), priv)
        self.assertEqual(validate_private(
            {**priv, "ANTHROPIC_BASE_URL": "http://ai.test/"})["ANTHROPIC_BASE_URL"],
            "http://ai.test/")
        for bad in (None, [], {"ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "  ", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "a\nb", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "a\rb", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": "a\x00b", "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": 7, "ANTHROPIC_BASE_URL": "https://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "ftp://a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://u:p@a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://u@a.test"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://a.test/#x"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://a.test/ x"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "https://a.test/\x00"},
                    {"ANTHROPIC_AUTH_TOKEN": secret, "ANTHROPIC_BASE_URL": "not a url"},
                    {"ANTHROPIC_AUTH_TOKEN": secret}):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                validate_private(bad)
            self.assertNotIn(secret, str(caught.exception))

        self.assertEqual(endpoint("https://api.test/"), "https://api.test")
        self.assertEqual(endpoint("https://api.test/v1/"), "https://api.test/v1")
        self.assertEqual(endpoint("https://api.test/v1"), "https://api.test/v1")
        self.assertEqual(endpoint("HTTP://API.TEST:8080/x"), "HTTP://API.TEST:8080/x")
        for bad in ("", " ", "https://", "https://user@host", "https://host/#f",
                    "javascript:alert(1)", "https://host/\n", None, 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                endpoint(bad)
            self.assertNotIn("user@host", str(caught.exception))

        original = {"env": {"FLAG": True, "OFF": False, "NUM": 12, "RATIO": 1.5,
                            "ANTHROPIC_AUTH_TOKEN": True, "ANTHROPIC_BASE_URL": 3,
                            "__proto__": True, "KEEP": "x", "BAD": float("nan")}}
        normalized = normalize_settings_env(original)
        self.assertEqual({k: v for k, v in normalized["env"].items() if k != "BAD"}, {
            "FLAG": "true", "OFF": "false", "NUM": "12", "RATIO": "1.5",
            "ANTHROPIC_AUTH_TOKEN": True, "ANTHROPIC_BASE_URL": 3,
            "__proto__": True, "KEEP": "x"})
        self.assertNotEqual(normalized["env"]["BAD"], normalized["env"]["BAD"])
        self.assertIs(original["env"]["FLAG"], True)
        with self.assertRaises(ValueError):
            validate_settings(normalized)

        self.assertEqual(MANAGED_KEYS, frozenset({
            "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
            "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "API_TIMEOUT_MS",
            "CLAUDE_CODE_EFFORT_LEVEL"}))
        self.assertEqual(UNSAFE_KEYS, frozenset({"__proto__", "prototype", "constructor"}))
        for key in MANAGED_KEYS:
            self.assertTrue(managed_key(key), key)
        for key in ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL_DESCRIPTION",
                    "ANTHROPIC_DEFAULT_FABLE_MODEL_SUPPORTED_CAPABILITIES",
                    "ANTHROPIC_DEFAULT_42_MODEL"):
            self.assertTrue(managed_key(key), key)
        for key in ("ENABLE_TOOL_SEARCH", "ANTHROPIC_DEFAULT_OPUS_MODEL_X",
                    "anthropic_default_opus_model", "CLAUDE_CODE_MODEL_CAPABILITIES",
                    "", None, 1):
            self.assertFalse(managed_key(key), key)

    def test_build_settings_merges_base_profile_private_and_rejects_cross_endpoint(self):
        priv = {"ANTHROPIC_AUTH_TOKEN": "priv-token",
                "ANTHROPIC_BASE_URL": "https://private.test/"}
        base = {"env": {"ATTR": "0"}, "permissions": {"allow": []}}
        profile = {"model": "opus", "env": {"ANTHROPIC_MODEL": "opus-x"}}
        result = build_settings(base, profile, priv)
        self.assertEqual(result, {
            "env": {"ATTR": "0", "ANTHROPIC_MODEL": "opus-x",
                    "ANTHROPIC_AUTH_TOKEN": "priv-token",
                    "ANTHROPIC_BASE_URL": "https://private.test/"},
            "permissions": {"allow": []}, "model": "opus"})
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", base["env"])

        override = {"model": "custom", "env": {
            "ANTHROPIC_AUTH_TOKEN": "profile-token",
            "ANTHROPIC_BASE_URL": "https://profile.test",
            "ANTHROPIC_MODEL": "m"}}
        result = build_settings(base, override, priv)
        self.assertEqual(result["env"]["ANTHROPIC_AUTH_TOKEN"], "profile-token")
        self.assertEqual(result["env"]["ANTHROPIC_BASE_URL"], "https://profile.test")
        # auth 覆盖同层 env（base 写了不同 token 但 profile 没有改，最终仍是 base 的 token）
        base_token = {"env": {"ANTHROPIC_AUTH_TOKEN": "base-token"}}
        result = build_settings(base_token, {"env": {}}, priv)
        self.assertEqual(result["env"]["ANTHROPIC_AUTH_TOKEN"], "base-token")
        self.assertEqual(result["env"]["ANTHROPIC_BASE_URL"], "https://private.test/")

        # 同 endpoint（仅尾部斜杠不同）不需要新 token
        same = build_settings({"env": {}}, {"env": {"ANTHROPIC_BASE_URL": "https://private.test"}}, priv)
        self.assertEqual(same["env"]["ANTHROPIC_BASE_URL"], "https://private.test")
        # 只换 URL 不给 TOKEN 报错
        with self.assertRaises(ValueError) as caught:
            build_settings({"env": {}}, {"env": {"ANTHROPIC_BASE_URL": "https://other.test"}}, priv)
        self.assertIn("ANTHROPIC_AUTH_TOKEN", str(caught.exception))
        with self.assertRaises(ValueError):
            build_settings({"env": {"ANTHROPIC_BASE_URL": "https://other.test"}}, {}, priv)
        # 同层同时给 URL+TOKEN 允许
        both = build_settings({"env": {}}, {"env": {
            "ANTHROPIC_BASE_URL": "https://other.test",
            "ANTHROPIC_AUTH_TOKEN": "other-token"}}, priv)
        self.assertEqual(both["env"]["ANTHROPIC_BASE_URL"], "https://other.test")
        self.assertEqual(both["env"]["ANTHROPIC_AUTH_TOKEN"], "other-token")
        # 不安全的键
        for unsafe in ({"hooks": {"__proto__": {"x": 1}}},
                       {"env": {"__proto__": "x"}}, {"constructor": 1}):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                build_settings({"env": {}}, unsafe, priv)
        with self.assertRaises(ValueError):
            deep_merge({"a": {"__proto__": 1}}, {})
        with self.assertRaises(ValueError):
            deep_merge({"a": 1}, {"b": [{"prototype": 1}]})
        self.assertEqual(deep_merge({"a": {"x": 1}}, {"a": {"y": 2}}), {"a": {"x": 1, "y": 2}})
        self.assertEqual(deep_merge({"a": [1, 2]}, {"a": [3]}), {"a": [3]})

    def test_model_settings_keeps_managed_and_declared_keys_and_extras(self):
        priv = {"ANTHROPIC_AUTH_TOKEN": "sk-test", "ANTHROPIC_BASE_URL": "https://x.test"}
        base = {"env": {"ATTR": "0", "ANTHROPIC_SMALL_FAST_MODEL": "fast"},
                "permissions": {"allow": []}, "language": "Chinese"}
        profile = {"model": "opus", "effortLevel": "high", "_ccSwitchProfile": "spoof",
                   "_ccSwitchManaged": {"env": {}},
                   "env": {"ANTHROPIC_MODEL": "opus-x", "EXTRA": "1", "ATTR": "override"},
                   "hooks": {"Stop": [{"hooks": ["a"]}]}}
        merged = build_settings(base, profile, priv)
        patch = model_settings(merged, profile)
        self.assertEqual(patch, {
            "env": {"ANTHROPIC_SMALL_FAST_MODEL": "fast", "ANTHROPIC_MODEL": "opus-x",
                    "EXTRA": "1", "ATTR": "override",
                    "ANTHROPIC_AUTH_TOKEN": "sk-test",
                    "ANTHROPIC_BASE_URL": "https://x.test"},
            "model": "opus", "effortLevel": "high",
            "hooks": {"Stop": [{"hooks": ["a"]}]}})
        self.assertNotIn("permissions", patch)
        self.assertNotIn("language", patch)
        self.assertNotIn("_ccSwitchProfile", patch)
        # base 未声明的普通 env 不进 patch
        base_only = {"env": {"BASE_ONLY": "1", "ANTHROPIC_MODEL": "base-model"}}
        profile_only = {"env": {"ANTHROPIC_MODEL": "over"}}
        patch = model_settings(build_settings(base_only, profile_only, priv), profile_only)
        self.assertNotIn("BASE_ONLY", patch["env"])
        # 无 model 时不写 model 顶层键
        env_only = {"env": {"ANTHROPIC_MODEL": "m"}}
        patch = model_settings(build_settings({}, env_only, priv), env_only)
        self.assertNotIn("model", patch)
        self.assertEqual(patch["env"]["ANTHROPIC_MODEL"], "m")
        with self.assertRaises(ValueError):
            model_settings({"env": {}}, {"hooks": json.loads('{"__proto__":{"x":1}}')})

    def test_load_profile_bundle_rejects_symlink_invalid_json_and_missing_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cc_dir = root / ".cc-switch"
            profiles = cc_dir / "profiles"
            write_json(cc_dir / "base.json", {"env": {"ATTR": "0"}}, bom=True)
            write_json(cc_dir / "private.json", {
                "ANTHROPIC_AUTH_TOKEN": "sk-test",
                "ANTHROPIC_BASE_URL": "https://api.test"})
            write_json(profiles / "good.json", {
                "env": {"ANTHROPIC_MODEL": "m", "ENABLE_TOOL_SEARCH": True}})
            merged, patch = load_profile_bundle(cc_dir, "good")
            self.assertEqual(merged["env"]["ANTHROPIC_MODEL"], "m")
            self.assertEqual(patch["env"]["ANTHROPIC_MODEL"], "m")
            self.assertEqual(patch["env"]["ENABLE_TOOL_SEARCH"], "true")
            self.assertEqual(patch["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-test")
            self.assertEqual(list_profiles(profiles), ["good"])

            # 非普通文件
            (profiles / "dir.json").mkdir()
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "dir")
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(list_profiles(profiles), ["good"])
            # profile 不存在
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "nope")
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("不存在或不可用：nope", caught.exception.message)
            # 符号链接（平台允许时）
            target = root / "outside.json"
            write_json(target, {"model": "secret-sentinel"})
            link = profiles / "link.json"
            try:
                os.symlink(target, link)
            except (OSError, NotImplementedError):
                link = None
            if link is not None:
                with self.assertRaises(SwitchError) as caught:
                    load_profile_bundle(cc_dir, "link")
                self.assertEqual(caught.exception.code, 400)
                self.assertNotIn("secret-sentinel", caught.exception.message)
                self.assertNotIn("link", list_profiles(profiles))
                link.unlink()
            else:
                self.assertTrue(True)
            # 损坏 JSON 不回显原文
            sentinel = "sk-secret-sentinel"
            write_json(profiles / "broken.json", {})
            (profiles / "broken.json").write_text(
                '{"env":{"ANTHROPIC_AUTH_TOKEN":"' + sentinel + '"', encoding="utf-8")
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "broken")
            self.assertEqual(caught.exception.code, 500)
            self.assertEqual(caught.exception.message, "cc-switch 配置无法解析")
            self.assertNotIn(sentinel, caught.exception.message)
            (profiles / "broken.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "broken")
            self.assertEqual(caught.exception.code, 400)
            # 缺失 private
            (cc_dir / "private.json").unlink()
            with self.assertRaises(SwitchError) as caught:
                load_profile_bundle(cc_dir, "good")
            self.assertEqual(caught.exception.code, 400)
            self.assertIn("未初始化", caught.exception.message)
            self.assertNotIn(str(root), caught.exception.message)

    def test_profile_summary_and_model_options_never_expose_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            cc_dir = Path(tmp) / ".cc-switch"
            profiles = cc_dir / "profiles"
            write_json(cc_dir / "base.json", {"env": {}})
            write_json(cc_dir / "private.json", {
                "ANTHROPIC_AUTH_TOKEN": "priv-secret-token",
                "ANTHROPIC_BASE_URL": "https://secret-endpoint.test/v1"})
            write_json(profiles / "glm.json", {
                "env": {
                    "ANTHROPIC_MODEL": "glm-main",
                    "OPUS_MODEL": "explicit-opus",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "ignored-opus",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "prefixed-sonnet",
                    "HAIKU_MODEL": "--bad",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ignored-invalid-fallback",
                    "FABLE_MODEL": "",
                    "ANTHROPIC_DEFAULT_FABLE_MODEL": "prefixed-fable",
                    "CUSTOM_TOKEN": "custom-secret-token",
                    "ENABLE_TOOL_SEARCH": "true"},
                "effortLevel": "high"})
            summary = profile_summary(cc_dir, "glm")
            self.assertEqual(summary, {
                "name": "glm",
                "model_options": [
                    {"name": "Opus: explicit-opus", "model": "explicit-opus"},
                    {"name": "Sonnet: prefixed-sonnet", "model": "prefixed-sonnet"}],
                "default_model": "glm-main",
                "default_effort": "high"})
            serialized = json.dumps(summary, ensure_ascii=False)
            for secret in ("priv-secret-token", "custom-secret-token", "secret-endpoint",
                           "ENABLE_TOOL_SEARCH", "CUSTOM_TOKEN", "ANTHROPIC_AUTH_TOKEN"):
                self.assertNotIn(secret, serialized)
            write_json(profiles / "top.json", {
                "model": "opus", "env": {"ANTHROPIC_MODEL": "env-model"},
                "effortLevel": "ultra"})
            summary = profile_summary(cc_dir, "top")
            self.assertEqual(summary["default_model"], "opus")
            self.assertIsNone(summary["default_effort"])
            write_json(profiles / "invalid-model.json", {
                "model": "bad model", "env": {"ANTHROPIC_MODEL": "ok-model"}})
            self.assertEqual(profile_summary(cc_dir, "invalid-model")["default_model"], "ok-model")
            self.assertEqual(model_options_from_env({"SONNET_MODEL": "s"}), [
                {"name": "Sonnet: s", "model": "s"}])
            self.assertEqual(model_options_from_env(None), [])
            with self.assertRaises(SwitchError):
                profile_summary(cc_dir, "../bad")

    def test_redact_and_restore_secret_placeholders(self):
        original = {
            "model": "opus",
            "env": {
                "ANTHROPIC_AUTH_TOKEN": "sk-original",
                "ANTHROPIC_BASE_URL": "https://api.original.test/v1",
                "OPENAI_API_KEY": "key-original",
                "MY_SECRET": "secret-original",
                "DB_PASSWORD": "pass-original",
                "api_key": "lower-original",
                "ANTHROPIC_MODEL": "opus-x",
                "ENABLE_TOOL_SEARCH": "true"},
            "effortLevel": "high"}
        redacted = redact_settings_content(original)
        self.assertEqual(redacted["env"], {
            "ANTHROPIC_AUTH_TOKEN": KEEP_SECRET,
            "ANTHROPIC_BASE_URL": KEEP_SECRET,
            "OPENAI_API_KEY": KEEP_SECRET,
            "MY_SECRET": KEEP_SECRET,
            "DB_PASSWORD": KEEP_SECRET,
            "api_key": KEEP_SECRET,
            "ANTHROPIC_MODEL": "opus-x",
            "ENABLE_TOOL_SEARCH": "true"})
        self.assertEqual(redacted["model"], "opus")
        self.assertEqual(redacted["effortLevel"], "high")
        self.assertEqual(original["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-original")

        edited = json.loads(json.dumps(redacted))
        edited["env"]["OPENAI_API_KEY"] = "key-new"
        del edited["env"]["MY_SECRET"]
        restored = restore_secret_placeholders(edited, original)
        self.assertEqual(restored["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-original")
        self.assertEqual(restored["env"]["ANTHROPIC_BASE_URL"], "https://api.original.test/v1")
        self.assertEqual(restored["env"]["DB_PASSWORD"], "pass-original")
        self.assertEqual(restored["env"]["OPENAI_API_KEY"], "key-new")
        self.assertNotIn("MY_SECRET", restored["env"])
        self.assertEqual(edited["env"]["ANTHROPIC_AUTH_TOKEN"], KEEP_SECRET)
        self.assertEqual(original["env"]["ANTHROPIC_AUTH_TOKEN"], "sk-original")

        with self.assertRaises(SwitchError) as caught:
            restore_secret_placeholders({"env": {"NEW_TOKEN": KEEP_SECRET}}, original)
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(caught.exception.message, "占位符没有可保留的原值")

        self.assertEqual(safe_url("https://api.example.com/v1"), "https://api.example.com/…")
        self.assertEqual(safe_url("https://api.example.com/"), "https://api.example.com")
        self.assertEqual(safe_url("https://api.example.com"), "https://api.example.com")
        self.assertEqual(safe_url("http://api.example.com:8080/secret/path"),
                         "http://api.example.com:8080/…")
        # 掩码 URL 丢用户信息，只保留 scheme/host/port
        self.assertEqual(safe_url("https://u:p@host.test/x"), "https://host.test/…")
        for bad in ("not a url", "ftp://x.test/a", "", None, "https:///x",
                    "https://host.test/\n"):
            self.assertEqual(safe_url(bad), "***", bad)
        self.assertNotIn("secret", safe_url("https://api.example.com/secret/path"))


class CCSwitchConstructorTests(unittest.TestCase):
    def test_init_paths_and_operation_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            claude_dir = root / "claude-config"
            home.mkdir()
            claude_dir.mkdir()
            project = root / "proj"
            project.mkdir()
            app = CCSwitch(claude_dir, home=home)
            self.assertEqual(app.home, home.resolve())
            self.assertEqual(app.config_dir, home.resolve() / ".cc-switch")
            self.assertEqual(app.profile_dir, home.resolve() / ".cc-switch" / "profiles")
            self.assertEqual(app.settings_path, home.resolve() / ".claude" / "settings.json")
            self.assertEqual(app.claude_dir, claude_dir.resolve())
            lock1 = app.operation(str(project))
            lock2 = app.operation(str(project).replace("\\", "/"))
            self.assertIs(lock1, lock2)
            if os.name == "nt":
                self.assertIs(lock1, app.operation(str(project).upper()))
            with self.assertRaises(SwitchError):
                app.operation("")


if __name__ == "__main__":
    unittest.main()