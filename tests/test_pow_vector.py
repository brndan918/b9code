from chat.pow import deepseek_hash_v1


def test_har_pow_known_vector():
    # Verified against the challenge and answer recorded in the uploaded HAR.
    message = b"1c042e950d77bfe6d5b5_1794715206861_125645"
    expected = "11a465c723fbbe18d5368298587e7b47ff829799c40e38088e354dca5e2c0cd8"
    assert deepseek_hash_v1(message).hex() == expected


def test_numpy_search_matches_pure_python():
    import pytest
    pow_mod = pytest.importorskip("chat.pow")
    if pow_mod._np is None:
        pytest.skip("未安裝 numpy")
    from chat.pow import deepseek_hash_v1
    prefix = b"abc_123_"
    for answer in (0, 9, 10, 999, 1000, 4321):
        expected = deepseek_hash_v1(prefix + str(answer).encode())
        assert pow_mod._search_numpy(prefix, expected, 10000) == answer
