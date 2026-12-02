"""第一階段：換行正規化、編碼偵測、讀取分頁、行號前綴去除、讀取守門、編輯後預覽與語法檢查。"""
import asyncio
import os

import pytest

import api
from api import Ctx


R = api.API_REGISTRY


def _ctx(root):
    return Ctx(root=root)


def _read(ctx, path="#\\f.txt", line1=1, line2=-1):
    return api.dump(R["basic.!"].fn(ctx, path=path, line1=line1, line2=line2))


def _replace(ctx, old, new, path="#\\f.txt"):
    return R["basic.="].fn(ctx, path=path, old=old, new=new)


# ── 換行正規化 ─────────────────────────────────────────────
def test_crlf_file_matches_lf_old_and_keeps_crlf(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes(b"def a():\r\n    x = 1\r\n    return x\r\n")
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "    x = 1\n    return x", "    x = 2\n    return x")
    assert f.read_bytes() == b"def a():\r\n    x = 2\r\n    return x\r\n"


def test_lf_file_stays_lf(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes(b"a\nb\n")
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "b", "c")
    assert f.read_bytes() == b"a\nc\n"


# ── 編碼偵測 ───────────────────────────────────────────────
def test_big5_file_can_be_read_and_edited_keeping_big5(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes("貪吃蛇\n第二行\n".encode("cp950"))
    ctx = _ctx(tmp_path)
    out = _read(ctx)
    assert "1 | 貪吃蛇" in out
    _replace(ctx, "第二行", "第三行")
    assert f.read_bytes() == "貪吃蛇\n第三行\n".encode("cp950")


def test_utf8_bom_is_preserved(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes(b"\xef\xbb\xbfhello\n")
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "hello", "world")
    assert f.read_bytes() == b"\xef\xbb\xbfworld\n"


def test_unencodable_char_is_rejected_and_file_unchanged(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes("貪吃蛇\n".encode("cp950"))
    ctx = _ctx(tmp_path)
    _read(ctx)
    with pytest.raises(api.ApiError):
        _replace(ctx, "貪吃蛇", "🐍")
    assert f.read_bytes() == "貪吃蛇\n".encode("cp950")


def test_binary_file_rejected(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"\x00\x01\x02")
    ctx = _ctx(tmp_path)
    with pytest.raises(api.ApiError):
        _read(ctx)


# ── 讀取分頁 ───────────────────────────────────────────────
def test_long_file_is_paged_and_end_token_stays_last(tmp_path):
    (tmp_path / "f.txt").write_text("\n".join(f"第{i}行 " + "字" * 30 for i in range(1, 1200)), encoding="utf-8")
    ctx = _ctx(tmp_path)
    out = _read(ctx)
    lines = out.split("\n")
    token = lines[0].split('END:"')[1].rstrip('"')
    assert lines[-1] == token                                  # 結束亂碼一定在最後
    hint = [l for l in lines if "尚未顯示完" in l]
    assert len(hint) == 1
    nxt = int(hint[0].split("line1=")[1].split(",")[0].split(")")[0])
    assert 1 < nxt < 1199
    # 從下一段起點接著讀，應該可以讀到檔尾
    rest = _read(ctx, line1=nxt, line2=-1)
    assert f"{nxt} | " in rest and rest.rstrip().endswith(rest.split("END:\"")[1].split('"')[0])


def test_short_file_has_no_paging_hint(tmp_path):
    (tmp_path / "f.txt").write_text("a\nb\n", encoding="utf-8")
    out = _read(_ctx(tmp_path))
    assert "尚未顯示完" not in out


# ── 行號前綴去除 ───────────────────────────────────────────
def test_numbered_old_is_stripped_and_matched(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("alpha\nbeta\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "1 | alpha\n2 | beta", "gamma")
    assert f.read_text(encoding="utf-8") == "gamma\n"


def test_literal_number_text_still_matches_first(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("1 | x\n", encoding="utf-8")       # 檔案本身就含 "1 | "，先原樣比對
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "1 | x", "y")
    assert f.read_text(encoding="utf-8") == "y\n"


# ── 讀取守門 ───────────────────────────────────────────────
def test_edit_without_read_is_rejected(tmp_path):
    (tmp_path / "f.txt").write_text("a\n", encoding="utf-8")
    with pytest.raises(api.ApiError) as ei:
        _replace(_ctx(tmp_path), "a", "b")
    assert "尚未讀取" in ei.value.message


def test_external_change_after_read_is_rejected(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("a\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx)
    f.write_text("a changed outside\n", encoding="utf-8")       # 外部修改
    with pytest.raises(api.ApiError) as ei:
        _replace(ctx, "a", "b")
    assert "已被修改" in ei.value.message


def test_consecutive_edits_after_own_write_are_allowed(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("a\nb\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "a", "A")
    _replace(ctx, "b", "B")                                      # 自己寫入後不需要重讀
    assert f.read_text(encoding="utf-8") == "A\nB\n"


def test_new_file_counts_as_read(tmp_path):
    ctx = _ctx(tmp_path)
    R["basic.++"].fn(ctx, dir="#", name="new.txt")
    R["basic.+"].fn(ctx, path="#\\new.txt", text="hello\n")
    _replace(ctx, "hello", "hi", path="#\\new.txt")
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "hi\n"


# ── 編輯後預覽與語法檢查 ───────────────────────────────────
def test_result_contains_preview_with_line_numbers(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("l1\nl2\nl3\nl4\nl5\nl6\nl7\nl8\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx)
    res = _replace(ctx, "l4", "NEW4")
    assert res["status"] == "OK"
    assert "第 4~4 行" in res["message"]
    assert "4 | NEW4" in res["preview"]
    assert "1 | l1" in res["preview"] and "7 | l7" in res["preview"]


def test_python_syntax_error_is_reported_but_written(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx, path="#\\a.py")
    res = _replace(ctx, "x = 1", "x = (", path="#\\a.py")
    assert "警告" in res["message"] and "語法錯誤" in res["message"]
    assert f.read_text(encoding="utf-8") == "x = (\n"


def test_valid_python_has_no_warning(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx, path="#\\a.py")
    res = _replace(ctx, "x = 1", "x = 2", path="#\\a.py")
    assert "警告" not in res["message"]


# ── 原子寫入與 RawText 不截斷 ──────────────────────────────
def test_atomic_write_leaves_no_temp_file(tmp_path):
    (tmp_path / "f.txt").write_text("a\n", encoding="utf-8")
    ctx = _ctx(tmp_path)
    _read(ctx)
    _replace(ctx, "a", "b")
    assert sorted(os.listdir(tmp_path)) == ["f.txt"]


def test_raw_text_is_not_truncated_by_dump():
    big = api.RawText("x" * (api.MAX_OUTPUT_CHARS + 500))
    assert api.dump(big) == "x" * (api.MAX_OUTPUT_CHARS + 500)
