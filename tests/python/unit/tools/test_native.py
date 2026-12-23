def test_native():
    from aja import aja_native

    assert hasattr(aja_native, "count_tokens")
    assert aja_native.count_tokens("hello world") > 0
