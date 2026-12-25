def test_native():
    from aja import aja_native

    assert aja_native is not None
    public = sorted(name for name in dir(aja_native) if not name.startswith("_"))
    assert public == ["count_tokens", "count_tokens_batch"]
    assert aja_native.count_tokens("") == 0
    assert aja_native.count_tokens("hello world") == 2
    assert aja_native.count_tokens_batch([]) == []
    assert aja_native.count_tokens_batch(["hello world", "<|endoftext|>"])[0] == 2
    # Untrusted special-token text must be counted as ordinary text, not 1 token.
    assert aja_native.count_tokens("<|endoftext|>") > 1
    # Tuple input and PEP 393 string kinds (ASCII, Latin-1, UCS2, UCS4) match single calls.
    samples = ("", "hello world", "café résumé", "你好世界", "🚀🔥✨", "<|fim_prefix|>")
    assert aja_native.count_tokens_batch(samples) == [aja_native.count_tokens(s) for s in samples]
