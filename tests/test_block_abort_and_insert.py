"""basic.=（唯一 old/new 替換）、basic.!（純文字讀取）與區塊遇錯即中止的離線測試。"""
import asyncio

import pytest

import api
from api import Ctx


def _mk(tmp_path, content):
    f = tmp_path / "a.txt"
    f.write_bytes(content.encode("utf-8"))
    return f


def _replace(root, old, new, path="#\\a.txt"):
    ctx = Ctx(root=root)
    api.API_REGISTRY["basic.!"].fn(ctx, path=path, line1=1, line2=-1)   # 修改前必須先讀取
    return api.API_REGISTRY["basic.="].fn(ctx, path=path, old=old, new=new)


def _read(root, line1, line2, path="#\\a.txt"):
    ctx = Ctx(root=root)
    return api.dump(api.API_REGISTRY["basic.!"].fn(ctx, path=path, line1=line1, line2=line2))


def _run(root, body):
    ctx = Ctx(root=root)

    async def approve(step):
        return True

    async def run():
        return await api.run_block(ctx, body, lambda *a, **k: {}, approve)

    return asyncio.run(run())


# ── basic.= 唯一替換 ──────────────────────────────────────
def test_unique_replace(tmp_path):
    f = _mk(tmp_path, "abc\ndef\n")
    _replace(tmp_path, "def", "xyz")
    assert f.read_text(encoding="utf-8") == "abc\nxyz\n"


def test_multiline_old_with_newline_deletes_line(tmp_path):
    f = _mk(tmp_path, "abc\ndef\nghi\n")
    _replace(tmp_path, "def\n", "")
    assert f.read_text(encoding="utf-8") == "abc\nghi\n"


def test_zero_matches_rejected_and_file_unchanged(tmp_path):
    f = _mk(tmp_path, "abc\n")
    with pytest.raises(api.ApiError):
        _replace(tmp_path, "nope", "x")
    assert f.read_text(encoding="utf-8") == "abc\n"


def test_multiple_matches_rejected_with_context(tmp_path):
    f = _mk(tmp_path, "def a():\n    x = 1\n    return x\n\ndef b():\n    x = 1\n    return x\n")
    with pytest.raises(api.ApiError) as ei:
        _replace(tmp_path, "x = 1", "x = 2")
    msg = ei.value.message
    assert "2 處" in msg
    assert "匹配 1" in msg and "匹配 2" in msg
    assert "def a():" in msg and "def b():" in msg      # 周圍程式碼有列出
    assert f.read_text(encoding="utf-8").count("x = 1") == 2   # 未修改


def test_regex_syntax_is_not_supported(tmp_path):
    f = _mk(tmp_path, "a1\nb22\n")
    with pytest.raises(api.ApiError):
        _replace(tmp_path, 're"\\d+"', "N")           # 字面文字找不到，不會當成正則
    assert f.read_text(encoding="utf-8") == "a1\nb22\n"


# ── basic.! 純文字讀取 ────────────────────────────────────
def test_read_format_has_header_numbers_and_end_token(tmp_path):
    _mk(tmp_path, "one\ntwo\nthree\n")
    out = _read(tmp_path, 2, 3)
    lines = out.split("\n")
    assert lines[0].startswith("[#\\a.txt] line:3 char:14 size:")
    assert lines[0].endswith('"') and 'END:"' in lines[0]
    token = lines[0].split('END:"')[1].rstrip('"')
    assert lines[1] == "2 | two"
    assert lines[2] == "3 | three"
    assert token.startswith("END-")
    assert lines[3] == token                           # 最後一行只有結束標記


def test_read_token_not_in_content(tmp_path):
    _mk(tmp_path, "abc\n")
    out = _read(tmp_path, 1, -1)
    token = out.split("\n")[0].split('END:"')[1].rstrip('"')
    assert token not in "abc\n"


# ── 區塊遇錯即中止 ────────────────────────────────────────
def test_block_aborts_on_error_and_lists_skipped(tmp_path):
    _mk(tmp_path, "a\n")
    body = ('API.basic.=(path="#\\\\a.txt", old="zzz", new="y");\n'        # 失敗：找不到
            'API.basic.+(path="#\\\\a.txt", text="x\\n");')              # 不應執行
    res = _run(tmp_path, body)
    assert len(res.errors) == 1
    assert len(res.skipped) == 1 and "basic.+" in res.skipped[0]
    assert res.denied == []
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"


def test_block_success_has_no_skipped(tmp_path):
    f = _mk(tmp_path, "a\n")
    body = 'API.basic.+(path="#\\\\a.txt", text="b\\n");\nAPI.basic.+(path="#\\\\a.txt", text="c\\n");'
    res = _run(tmp_path, body)
    assert res.errors == [] and res.skipped == []
    assert f.read_text(encoding="utf-8") == "a\nb\nc\n"


def test_block_aborts_on_bad_return_and_lists_skipped(tmp_path):
    _mk(tmp_path, "a\n")
    body = ('RETURN nope;\n'
            'API.basic.+(path="#\\\\a.txt", text="x\\n");')
    res = _run(tmp_path, body)
    assert res.errors and len(res.skipped) == 1
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a\n"
