"""只用合成文本验证看板展示边界。"""
import unittest
from unittest.mock import patch

from claude_sessions import secret_display
from claude_sessions.secret_display import HIDDEN_TEXT, StreamMask, mask_clip, mask_text


TOKEN_MASK = "<redacted-token>"
KEY_MASK = "<redacted-private-key>"
TOKENS = (
    "sk-ant-" + "Synth-Ab_930" * 3,
    "ghp_" + "Synth_930" * 3,
    "gho_" + "Synth_930" * 3,
    "ghu_" + "Synth_930" * 3,
    "ghs_" + "Synth_930" * 3,
    "ghr_" + "Synth_930" * 3,
    "github_pat_" + "Synth_930" * 3,
    "glpat-" + "Synth-Ab_930" * 3,
)
BEGIN = "-----BEGIN OPENSSH PRIVATE KEY-----"
END = "-----END OPENSSH PRIVATE KEY-----"
PAYLOAD = "SYNTHETICBODY0123456789"
PEM = f"{BEGIN}\r\n\r\n{PAYLOAD}\r\n{END}"


class SecretDisplayTests(unittest.TestCase):
    def test_complete_fields_mask_builtin_formats_in_text_and_link_targets(self):
        for token in TOKENS:
            value = f"[中文](https://example.test/{token}) ` {token} `"
            self.assertEqual(mask_text(value), f"[中文](https://example.test/{TOKEN_MASK}) ` {TOKEN_MASK} `")
        value = f"前缀\n{PEM}\n尾部 {TOKEN_MASK}"
        self.assertEqual(mask_text(value), f"前缀\n{KEY_MASK}\n尾部 {TOKEN_MASK}")

    def test_complete_fields_preserve_plain_words_markdown_and_public_key(self):
        value = "普通词 github、sketch、glance\n-----\n-----BEGIN PUBLIC KEY-----\nQUJD\n-----END PUBLIC KEY-----\ng"
        self.assertEqual(mask_text(value), value)

    def test_complete_fields_hide_distinctive_incomplete_suffixes(self):
        for suffix, replacement in (("github_pat", TOKEN_MASK), ("sk-ant-短", TOKEN_MASK + "短"),
                                    ("-----BEGIN OPENSSH", KEY_MASK), (f"{BEGIN}\n{PAYLOAD}", KEY_MASK)):
            with self.subTest(suffix=suffix):
                self.assertEqual(mask_text("前言：" + suffix), "前言：" + replacement)

    def test_clip_scans_beyond_cut_and_cannot_split_a_placeholder(self):
        for secret, marker in ((TOKENS[0], TOKEN_MASK), (PEM, KEY_MASK)):
            with self.subTest(marker=marker):
                self.assertEqual(mask_clip(f"甲:{secret}乙", 4), f"甲:{marker}…")
                self.assertEqual(mask_clip(f"甲:{secret}", 4), f"甲:{marker}")
        self.assertEqual(mask_clip("甲乙丙", 2), "甲乙…")
        self.assertEqual(mask_clip("甲乙丙", 0), "…")

    def test_stream_every_split_and_character_frames_are_safe_prefixes(self):
        for secret, marker in ((*((token, TOKEN_MASK) for token in TOKENS), (PEM, KEY_MASK))):
            value = f"开头：{secret}！普通尾部。"
            expected = f"开头：{marker}！普通尾部。"
            splits = [(value[:i], value[i:]) for i in range(len(value) + 1)]
            for chunks in (*splits, iter(value)):
                masker = StreamMask()
                visible = ""
                for chunk in chunks:
                    visible += masker.feed(chunk)
                    self.assertTrue(expected.startswith(visible), (marker, visible))
                self.assertEqual(visible + masker.finish(), expected)
                self.assertEqual(masker.finish(), "")

    def test_stream_delays_only_the_unresolved_prefix(self):
        masker = StreamMask()
        self.assertEqual(masker.feed("普通内容：sk-an"), "普通内容：")
        self.assertEqual(masker.feed("t"), "")
        self.assertEqual(masker.feed("-"), TOKEN_MASK)
        self.assertEqual(masker.feed("Tiny"), "")
        self.assertEqual(masker.feed(" / gi"), " / ")
        self.assertEqual(masker.feed("ant!"), "giant!")
        self.assertEqual(masker.finish(), "")

    def test_stream_finish_does_not_return_pending_candidates(self):
        for suffix, marker in (("sk-an", TOKEN_MASK), ("ghp_", TOKEN_MASK),
                               ("-----BEG", KEY_MASK), (f"{BEGIN}\n{PAYLOAD}\n{END[:-2]}", KEY_MASK)):
            with self.subTest(suffix=suffix):
                masker = StreamMask()
                self.assertEqual(masker.feed("可见！" + suffix) + masker.finish(), "可见！" + marker)

    def test_token_waits_for_a_trusted_separator_after_ambiguous_hyphen(self):
        masker = StreamMask()
        self.assertEqual(masker.feed("ghp_x"), TOKEN_MASK)
        self.assertEqual(masker.feed("-SYNTHETIC99"), "")
        self.assertEqual(masker.feed("？保留。"), "？保留。")
        self.assertEqual(masker.finish(), "")

    def test_only_matching_private_end_releases_the_stream(self):
        masker = StreamMask()
        self.assertEqual(masker.feed(BEGIN), KEY_MASK)
        for chunk in (f"\n{PAYLOAD}\n", "-----END RSA PRIVATE KEY-----\n",
                      "-----BEGIN PUBLIC KEY-----\nQUJD\n-----END PUBLIC KEY-----\n", END[:-1]):
            self.assertEqual(masker.feed(chunk), "")
        self.assertEqual(masker.feed(END[-1] + "\n保留。"), "\n保留。")

    def test_private_begin_detected_inside_a_suppressed_token_run(self):
        value = f"ghp_short-{PEM}。尾部"
        expected = TOKEN_MASK + KEY_MASK + "。尾部"
        self.assertEqual(mask_text(value), expected)
        masker = StreamMask()
        self.assertEqual("".join(masker.feed(char) for char in value) + masker.finish(), expected)

    def test_failed_pem_prefix_does_not_swallow_an_overlapping_real_begin(self):
        value = "-----BEGIN X---" + PEM + "。"
        expected = "-----BEGIN X---" + KEY_MASK + "。"
        self.assertEqual(mask_text(value), expected)
        masker = StreamMask()
        self.assertEqual("".join(masker.feed(char) for char in value) + masker.finish(), expected)

    def test_stream_quarantines_long_body_without_dropping_delimiter_or_following_text(self):
        for prefix, marker, closing in (("glpat-", TOKEN_MASK, ""), (BEGIN, KEY_MASK, END)):
            with self.subTest(marker=marker):
                masker = StreamMask()
                self.assertEqual(masker.feed(prefix), marker)
                for _ in range(100):
                    self.assertEqual(masker.feed("Synth_9" * 4096), "")
                self.assertEqual(masker.feed(closing + "！后续"), "！后续")
                self.assertEqual(masker.finish(), "")

    def test_overlong_pem_label_fails_closed(self):
        value = "-----BEGIN " + "X" * 4096 + " PRIVATE KEY-----\n" + PAYLOAD
        self.assertEqual(mask_text(value), HIDDEN_TEXT)
        masker = StreamMask()
        self.assertEqual(masker.feed(value), HIDDEN_TEXT)
        self.assertEqual(masker.feed(PAYLOAD), "")
        self.assertEqual(masker.finish(), "")

    def test_oversized_complete_field_returns_whole_failure_placeholder(self):
        value = TOKENS[0] + "Q" * (8 * 1024 * 1024)
        self.assertEqual(mask_text(value), HIDDEN_TEXT)
        self.assertEqual(mask_clip(value, 1), HIDDEN_TEXT)

    def test_internal_failure_never_uses_raw_input_or_resumes_unsafe_stream(self):
        with patch.object(secret_display, "_PEM_BEGIN", None):
            self.assertEqual(mask_text(TOKENS[0]), HIDDEN_TEXT)
            self.assertEqual(mask_clip(TOKENS[0], 2), HIDDEN_TEXT)
            masker = StreamMask()
            self.assertEqual(masker.feed(TOKENS[0]), HIDDEN_TEXT)
        self.assertEqual(masker.feed(PAYLOAD), "")
        self.assertEqual(masker.finish(), "")
