def test_numpy():
    import numpy

    arr = numpy.array([1, 2, 3], dtype=numpy.float32)
    assert arr.shape == (3,)
    assert float(arr.sum()) == 6.0
