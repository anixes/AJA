def test_simple():
    import os

    cwd = os.getcwd()
    assert isinstance(cwd, str) and len(cwd) > 0
    assert os.path.isdir(cwd)
