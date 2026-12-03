"""降低 AI 出錯率的 API 改進測試：append 自動換行、改名/移動保留讀取紀錄、
可選參數、範圍字串讀取、搜尋的 KMP 回退。"""
import asyncio
from pathlib import Path

import pytest

import api
from api import Ctx, run_block


def _run(ctx, stmt):
    async def go():
        async def approve(_):
            return True
        return await run_block(ctx, stmt, lambda *a, **k: {}, approve)
    return asyncio.run(go())


@pytest.fixture
def ctx(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    c = Ctx(root=root)
    c.needs_approval = lambda n, m: False
    return c


# ── (1) basic.+ 自動補換行 ──
def test_append_adds_newline_when_missing(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="line1")')
    _run(ctx, 'API.basic.+(path="#\\\\a.txt", text="line2")')
    assert (ctx.root / "a.txt").read_text(encoding="utf-8") == "line1\nline2"


def test_append_keeps_existing_trailing_newline(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="line1\\n")')
    _run(ctx, 'API.basic.+(path="#\\\\a.txt", text="line2")')
    assert (ctx.root / "a.txt").read_text(encoding="utf-8") == "line1\nline2"


def test_append_leading_newline_not_doubled(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="line1")')
    _run(ctx, 'API.basic.+(path="#\\\\a.txt", text="\\nline2")')
    assert (ctx.root / "a.txt").read_text(encoding="utf-8") == "line1\nline2"


# ── (2) 改名 / 移動 / 複製保留讀取紀錄 ──
def test_edit_after_rename_without_reread(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="hello world")')
    _run(ctx, 'API.basic.!(path="#\\\\a.txt", line1=1, line2=-1)')
    _run(ctx, 'API.basic.==(path="#\\\\a.txt", new="b.txt")')
    r = _run(ctx, 'API.basic.=(path="#\\\\b.txt", old="hello", new="HI")')
    assert not r.errors, r.errors
    assert (ctx.root / "b.txt").read_text(encoding="utf-8") == "HI world"


def test_edit_after_move_without_reread(ctx):
    _run(ctx, 'API.basic.+++(dir="#", name="sub")')
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="abc")')
    _run(ctx, 'API.basic.!(path="#\\\\a.txt", line1=1, line2=-1)')
    _run(ctx, 'API.basic.~(path="#\\\\a.txt", dir="#\\\\sub")')
    r = _run(ctx, 'API.basic.=(path="#\\\\sub\\\\a.txt", old="abc", new="xyz")')
    assert not r.errors, r.errors


def test_edit_after_dir_rename_without_reread(ctx):
    _run(ctx, 'API.basic.+++(dir="#", name="d1")')
    _run(ctx, 'API.basic.++(dir="#\\\\d1", name="f.txt", text="old")')
    _run(ctx, 'API.basic.!(path="#\\\\d1\\\\f.txt", line1=1, line2=-1)')
    _run(ctx, 'API.basic.===(path="#\\\\d1", new="d2")')
    r = _run(ctx, 'API.basic.=(path="#\\\\d2\\\\f.txt", old="old", new="new")')
    assert not r.errors, r.errors


def test_edit_after_copy_without_reread(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="abc")')
    _run(ctx, 'API.basic.!(path="#\\\\a.txt", line1=1, line2=-1)')
    _run(ctx, 'API.basic.+++(dir="#", name="out")')
    _run(ctx, 'API.basic.%(path="#\\\\a.txt", dir="#\\\\out")')
    r = _run(ctx, 'API.basic.=(path="#\\\\out\\\\a.txt", old="abc", new="copy")')
    assert not r.errors, r.errors


def test_edit_still_requires_read_when_not_carried(ctx):
    (ctx.root / "a.txt").write_text("abc", encoding="utf-8")   # 不經過 API 建立，沒有讀取紀錄
    r = _run(ctx, 'API.basic.=(path="#\\\\a.txt", old="abc", new="x")')
    assert r.errors and "尚未讀取" in r.errors[0]


# ── (6) basic.++ 可選 text ──
def test_new_file_with_text(ctx):
    r = _run(ctx, 'API.basic.++(dir="#", name="n.txt", text="內容")')
    assert not r.errors
    assert (ctx.root / "n.txt").read_text(encoding="utf-8") == "內容"
    # 寫入內容後可直接修改（已視為已讀取）
    r = _run(ctx, 'API.basic.=(path="#\\\\n.txt", old="內容", new="新")')
    assert not r.errors, r.errors


def test_new_file_without_text_still_empty(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="e.txt")')
    assert (ctx.root / "e.txt").read_text(encoding="utf-8") == ""


# ── (7) basic.% 可選 name ──
def test_copy_with_new_name(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="x")')
    _run(ctx, 'API.basic.+++(dir="#", name="out")')
    r = _run(ctx, 'API.basic.%(path="#\\\\a.txt", dir="#\\\\out", name="b.txt")')
    assert not r.errors, r.errors
    assert (ctx.root / "out" / "b.txt").read_text(encoding="utf-8") == "x"


def test_copy_default_keeps_name(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="x")')
    _run(ctx, 'API.basic.+++(dir="#", name="out")')
    _run(ctx, 'API.basic.%(path="#\\\\a.txt", dir="#\\\\out")')
    assert (ctx.root / "out" / "a.txt").exists()


# ── (3) basic.!! / !!! 可省略 low/high ──
def test_list_without_range(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt")')
    _run(ctx, 'API.basic.++(dir="#", name="b.txt")')
    r = api.API_REGISTRY["basic.!!"]
    res = asyncio.run(api.run_spec(ctx, r, {"dir": ctx.root}))
    assert res["#low"] == 1 and res["#high"] == 2 and len(res["items"]) == 2


def test_list_dirs_without_range(ctx):
    _run(ctx, 'API.basic.+++(dir="#", name="d1")')
    r = api.API_REGISTRY["basic.!!!"]
    res = asyncio.run(api.run_spec(ctx, r, {"dir": ctx.root}))
    assert len(res["items"]) == 1


# ── (3) extra.xl.= 可省略 color / bold / size，並保留原樣式 ──
def test_xl_set_keeps_style_when_optional_omitted(ctx):
    pytest.importorskip("openpyxl")
    import openpyxl
    _run(ctx, 'API.extra.xl.+(path="#\\\\t.xlsx", name="S")')
    _run(ctx, 'API.extra.xl.=(path="#\\\\t.xlsx", sheet=S, pos=A1, val="x", color="#FF0000", bold=true, size=14)')
    r = _run(ctx, 'API.extra.xl.=(path="#\\\\t.xlsx", sheet=S, pos=A1, val="y")')
    assert not r.errors, r.errors
    ws = openpyxl.load_workbook(ctx.root / "t.xlsx")["S"]
    assert ws["A1"].value == "y"
    assert ws["A1"].font.bold is True and ws["A1"].font.sz == 14
    assert ws["A1"].fill.fgColor.rgb.endswith("FF0000")


# ── (3) extra.xl.! 範圍字串寫法 ──
def test_xl_read_range_string(ctx):
    pytest.importorskip("openpyxl")
    _run(ctx, 'API.extra.xl.+(path="#\\\\t.xlsx", name="S")')
    _run(ctx, 'API.extra.xl.=(path="#\\\\t.xlsx", sheet=S, pos=B2, val="v")')
    r = _run(ctx, 'API.extra.xl.!(path="#\\\\t.xlsx", name=S, range="A1:C2")')
    assert not r.errors, r.errors
    assert api.API_OVERLOADS["extra.xl.!"]  # 兩種寫法都已註冊
    res = asyncio.run(api.run_spec(ctx, api.API_OVERLOADS["extra.xl.!"][1],
                                   {"path": str(ctx.root / "t.xlsx"), "name": "S", "range": "A1:C2"}))
    assert any(c["pos"] == "B2" and c["val"] == "v" for c in res)


def test_xl_read_range_bad_format(ctx):
    pytest.importorskip("openpyxl")
    _run(ctx, 'API.extra.xl.+(path="#\\\\t.xlsx", name="S")')
    with pytest.raises(api.ApiError):
        api.xl_read_range_addr(ctx, "#\\t.xlsx", "S", "??")


# ── KMP 演算法本身 ──
def test_kmp_find_all_overlapping():
    assert api._kmp_find_all("aaaa", "aa") == [0, 1, 2]
    assert api._kmp_find_all("abcabc", "abc") == [0, 3]
    assert api._kmp_find_all("abc", "xyz") == []
    assert api._kmp_find_all("abc", "") == []


def test_kmp_matches_naive_search_randomly():
    import random
    rnd = random.Random(7)
    for _ in range(300):
        text = "".join(rnd.choice("ab") for _ in range(rnd.randint(0, 30)))
        pat = "".join(rnd.choice("ab") for _ in range(rnd.randint(1, 4)))
        naive = [i for i in range(len(text) - len(pat) + 1) if text[i:i + len(pat)] == pat]
        assert api._kmp_find_all(text, pat) == naive


def test_tolerant_hits_ignore_case_and_whitespace():
    hits = api._tolerant_hits("Hello   World\r\nfoo", "hello world", "hello world")
    assert len(hits) == 1
    assert hits[0]["match"] == "1~1"          # 匹配位於第 1 行，換行之後的 foo 不包含在內
    assert hits[0]["text"] == "Hello   World"
    assert hits[0]["mode"] == "KMP"


# ── 搜尋回退 ──
def test_search_exact_hit_has_no_note(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="s.txt", text="needle here")')
    pat = api.read_pat('"needle"', ctx)
    res = asyncio.run(api.run_spec(ctx, api.API_REGISTRY["basic.?"], {"path": ctx.root / "s.txt", "text": pat}))
    assert res and all(r.get("status") != "NOTE" for r in res)
    assert "mode" not in res[0]


def test_search_fallback_kmp_with_note(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="s.txt", text="Hello   World\\nfoo")')
    pat = api.read_pat('"hello world"', ctx)
    res = asyncio.run(api.run_spec(ctx, api.API_REGISTRY["basic.?"], {"path": ctx.root / "s.txt", "text": pat}))
    assert isinstance(res, list)
    assert res[0]["status"] == "NOTE" and "KMP" in res[0]["message"]
    assert "精確文字搜尋沒有結果" in res[0]["message"]
    assert res[1]["mode"] == "KMP" and res[1]["match"] == "1~1"


def test_search_no_match_anywhere_says_so(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="s.txt", text="abc")')
    pat = api.read_pat('"zzz"', ctx)
    res = asyncio.run(api.run_spec(ctx, api.API_REGISTRY["basic.?"], {"path": ctx.root / "s.txt", "text": pat}))
    assert len(res) == 1 and res[0]["status"] == "NOTE"
    assert "仍然沒有結果" in res[0]["message"]


def test_regex_search_has_no_fallback(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="s.txt", text="hello world")')
    pat = api.read_pat('re"hello\\s+world\\d"', ctx)
    res = asyncio.run(api.run_spec(ctx, api.API_REGISTRY["basic.?"], {"path": ctx.root / "s.txt", "text": pat}))
    assert res == []


def test_dir_search_fallback_across_files(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="nothing")')
    _run(ctx, 'API.basic.++(dir="#", name="b.txt", text="FIND  THIS")')
    pat = api.read_pat('"find this"', ctx)
    res = asyncio.run(api.run_spec(ctx, api.API_REGISTRY["basic.??"], {"dir": ctx.root, "text": pat}))
    assert res[0]["status"] == "NOTE"
    assert res[1]["path"].endswith("b.txt") and res[1]["mode"] == "KMP"


def test_dir_search_exact_hit_has_no_note(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt", text="exact match")')
    pat = api.read_pat('"exact match"', ctx)
    res = asyncio.run(api.run_spec(ctx, api.API_REGISTRY["basic.??"], {"dir": ctx.root, "text": pat}))
    assert all(r.get("status") != "NOTE" for r in res)
    assert res and "mode" not in res[0]
