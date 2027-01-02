"""Tokenizer map tests: per-family estimation strategies."""

import sys

import pytest

from aja.utils.tokenizer_map import (
    estimate_messages_tokens,
    estimate_tokens,
    tokenizer_family,
)

sys.path.insert(0, ".")


class TestFamilyResolution:
    def test_local_providers_map_llama(self):
        for prov in ("llama_cpp", "ollama"):
            assert tokenizer_family(prov, "qwen2.5-7b-instruct") == "llama"
            assert tokenizer_family(prov, "unknown-model") == "llama"

    def test_gemma_hint(self):
        assert tokenizer_family("ollama", "gemma2-9b") == "gemma"

    def test_cloud_families(self):
        assert tokenizer_family("google", "gemini-2.0-flash") == "gemini"
        assert tokenizer_family("openai", "gpt-4o") == "cl100k"
        assert tokenizer_family("copilot", "gpt-4o-mini") == "cl100k"
        assert tokenizer_family("anthropic", "claude-3-5-sonnet") == "cl100k"


class TestEstimation:
    def test_cl100k_uses_utf8_byte_heuristic(self):
        """cl100k uses pure-Python UTF-8 byte-length heuristic (3.9 bytes/tok)."""
        text = "hello world, this is a token count test"
        expected = max(1, round(len(text.encode("utf-8")) / 3.9))
        assert estimate_tokens(text, "openai", "gpt-4o") == expected

    def test_cjk_and_emoji_use_utf8_byte_length(self):
        """Multi-byte UTF-8 text (CJK/emoji) scales with byte length, not codepoint count."""
        cjk = "你好世界"  # 4 chars, 12 UTF-8 bytes -> round(12/3.9) == 3
        emoji = "🚀🔥✨"  # 3 chars, 12 UTF-8 bytes -> round(12/3.9) == 3
        assert estimate_tokens(cjk, "openai", "gpt-4o") == 3
        assert estimate_tokens(emoji, "openai", "gpt-4o") == 3
        # Same UTF-8 formula inside estimate_messages_tokens
        # 4 overhead + round(4/3.9)=1 (role) + 3 (cjk) = 8
        assert estimate_messages_tokens([{"role": "user", "content": cjk}], "openai", "gpt-4o") == 8
        # 4 overhead + round(4/3.9)=1 (role) + 3 (emoji) = 8
        assert estimate_messages_tokens([{"role": "user", "content": emoji}], "openai", "gpt-4o") == 8
        # Non-cl100k family (llama = 3.5 bytes/tok): round(12/3.5) == 3
        assert estimate_tokens(cjk * 10, "ollama", "qwen2.5-7b") == round(120 / 3.5)

    def test_heuristic_within_reasonable_band(self):
        text = "The quick brown fox jumps over the lazy dog. " * 50  # 2300 chars
        est = estimate_tokens(text, "ollama", "qwen2.5-7b")
        # llama family ~3.5 ch/tok -> expect roughly 2300/3.5 = 657 ±20%
        assert 500 < est < 800

    def test_empty_text(self):
        assert estimate_tokens("", "openai", "gpt-4o") == 0

    def test_messages_overhead_applied(self):
        msgs = [{"role": "user", "content": "x" * 350}] * 3
        total = estimate_messages_tokens(msgs, "ollama", "qwen2.5-7b")
        single = estimate_tokens("x" * 350, "ollama", "qwen2.5-7b")
        assert total >= single * 3  # overhead only adds

    def test_multimodal_blocks_stringified(self):
        msgs = [{"role": "user", "content": [{"type": "text", "text": "x" * 700}]}]
        total = estimate_messages_tokens(msgs, "ollama", "qwen2.5-7b")
        assert total > 100

    def test_multimodal_skips_image_data_url(self):
        msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe this"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 50000}},
                ],
            }
        ]
        total = estimate_messages_tokens(msgs, "openai", "gpt-4o")
        assert total < 50

    def test_tool_calls_and_function_call_counted(self):
        base = estimate_messages_tokens([{"role": "assistant", "content": ""}], "openai", "gpt-4o")
        with_tc = estimate_messages_tokens(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": '{"path": "a/b/c/file.py"}'}}
                    ],
                }
            ],
            "openai",
            "gpt-4o",
        )
        with_fc = estimate_messages_tokens(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "function_call": {"name": "run_shell_command", "arguments": '{"cmd": "git status"}'},
                }
            ],
            "openai",
            "gpt-4o",
        )
        assert with_tc > base
        assert with_fc > base

    def test_cl100k_empty_messages_and_special_tokens(self):
        assert estimate_messages_tokens([], "openai", "gpt-4o") == 0
        # Special token text counted as ordinary UTF-8 text (> 1)
        assert estimate_tokens("<|endoftext|>", "openai", "gpt-4o") > 1

    def test_cl100k_messages_exact_heuristic(self):
        msgs = [{"role": "user", "content": "x" * 390}]
        # 4 overhead + round(4/3.9)=1 (role) + round(390/3.9)=100 (content) = 105
        assert estimate_messages_tokens(msgs, "openai", "gpt-4o") == 105

    def test_lone_surrogate_falls_back_gracefully(self):
        assert estimate_tokens("hi \ud800 bye", "openai", "gpt-4o") > 0
        assert estimate_messages_tokens(
            [{"role": "user", "content": "hi \ud800 bye"}], "openai", "gpt-4o"
        ) > 4


class TestAnalyzeTrajectory:
    def test_under_threshold_no_compression(self):
        from aja.gateway.orchestrator import _analyze_trajectory

        msgs = [{"role": "user", "content": f"msg {i}"} for i in range(6)]
        res = _analyze_trajectory(msgs, limit=4000, head=2, tail=2, model_id="openai:gpt-4o")
        assert res["should_compress"] is False
        assert res["compress_start"] == 0
        assert res["compress_end"] == 0
        assert res["total_tokens"] > 0

    def test_over_threshold_too_few_messages(self):
        from aja.gateway.orchestrator import _analyze_trajectory

        msgs = [{"role": "user", "content": "hello " * 200}] * 4
        res = _analyze_trajectory(msgs, limit=50, head=2, tail=2, model_id="openai:gpt-4o")
        assert res["total_tokens"] > 50
        assert res["should_compress"] is False

    def test_over_threshold_triggers_window_and_multi_colon_model(self):
        from aja.gateway.orchestrator import _analyze_trajectory

        msgs = [{"role": "user", "content": "hello " * 100}] * 7
        res = _analyze_trajectory(msgs, limit=50, head=2, tail=2, model_id="ollama:qwen2.5:7b")
        assert res["total_tokens"] > 50
        assert res["should_compress"] is True
        assert res["compress_start"] == 2
        assert res["compress_end"] == 5
