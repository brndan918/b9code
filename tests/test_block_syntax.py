"""@[ID]"…"[ID]@ 區塊寫法：內容原樣保留、ID 自訂、與語句 / 參數切分的整合。"""
import asyncio

import pytest

import api
from api import Ctx, run_block, split_args, split_statements, read_value


@pytest.fixture
def ctx(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    c = Ctx(root=root)
    c.needs_approval = lambda n, m: False
    return c


def _run(ctx, body):
    async def go():
        async def approve(_):
            return True
        return await run_block(ctx, body, lambda *a, **k: {}, approve)
    return asyncio.run(go())


# ── 值的解析 ──
def test_inline_block_value(ctx):
    assert read_value('@[t1]"hello"[t1]@', ctx, "text") == "hello"


def test_multiline_block_strips_boundary_newlines(ctx):
    assert read_value('@[t1]"\nline1\nline2\n"[t1]@', ctx, "text") == "line1\nline2"


def test_trailing_blank_line_keeps_newline(ctx):
    assert read_value('@[t1]"\nline1\n\n"[t1]@', ctx, "text") == "line1\n"


def test_block_content_is_raw(ctx):
    raw = 'a "b" \\n @" c \\d'
    assert read_value(f'@[t1]"{raw}"[t1]@', ctx, "text") == raw


def test_block_with_separators_inside(ctx):
    v = read_value('@[t1]"x;y,z)\n//not a comment"[t1]@', ctx, "text")
    assert v == "x;y,z)\n//not a comment"


def test_mismatched_id_is_error(ctx):
    with pytest.raises(api.ApiError):
        read_value('@[t1]"abc"[t2]@', ctx, "text")


def test_unterminated_block_is_error(ctx):
    with pytest.raises(api.ApiError):
        read_value('@[t1]"abc', ctx, "text")


def test_trailing_garbage_after_block_is_error(ctx):
    with pytest.raises(api.ApiError):
        read_value('@[t1]"abc"[t1]@ extra', ctx, "text")


def test_id_may_contain_dash_and_digits(ctx):
    assert read_value('@[code-2]"ok"[code-2]@', ctx, "text") == "ok"


# ── 語句與參數切分 ──
def test_split_statements_keeps_multiline_block_together():
    body = 'API.basic.+(path="#\\\\a.txt", text=@[t1]"\nx;y\nz)\n"[t1]@)\nRETURN a'
    stmts = split_statements(body)
    assert len(stmts) == 2
    assert stmts[0].endswith('"[t1]@)')
    assert stmts[1] == "RETURN a"


def test_split_args_keeps_block_with_comma_and_newline():
    parts = split_args('path="#\\\\a.txt", text=@[t1]"a,b\nc"[t1]@, z')
    assert parts == ['path="#\\\\a.txt"', 'text=@[t1]"a,b\nc"[t1]@', "z"]


def test_list_of_blocks_as_argument(ctx):
    v = read_value('[@[t1]"one"[t1]@, @[t2]"two\n2"[t2]@]', ctx, "list:text")
    assert v == ["one", "two\n2"]


# ── 端到端 ──
def test_append_block_writes_quotes_without_escaping(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt")')
    r = _run(ctx, 'API.basic.+(path="#\\\\a.txt", text=@[t1]"\nx = "hi"\n"[t1]@)')
    assert not r.errors, r.errors
    assert (ctx.root / "a.txt").read_text(encoding="utf-8") == 'x = "hi"'


def test_replace_block_old_and_new_multiline(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt")')
    _run(ctx, 'API.basic.+(path="#\\\\a.txt", text="x = \\"hi\\"\\ny")')
    _run(ctx, 'API.basic.!(path="#\\\\a.txt", line1=1, line2=-1)')
    r = _run(ctx, 'API.basic.=(path="#\\\\a.txt", old=@[t1]"\nx = "hi"\n"[t1]@, new=@[t1]"\nx = "bye"\n"[t1]@)')
    assert not r.errors, r.errors
    assert (ctx.root / "a.txt").read_text(encoding="utf-8") == 'x = "bye"\ny'


def test_define_block_then_return(ctx):
    r = _run(ctx, 'DEFINE msg = @[t1]"line1\nline2 ; ok"[t1]@\nRETURN msg')
    assert not r.errors, r.errors
    assert r.returns == [("msg", "line1\nline2 ; ok")]


def test_old_triple_quote_form_still_works(ctx):
    _run(ctx, 'API.basic.++(dir="#", name="a.txt")')
    r = _run(ctx, 'API.basic.+(path="#\\\\a.txt", text=@"\nold style\n"@)')
    assert not r.errors, r.errors
    # 舊寫法保留原有行為：開頭換行被去掉，結尾換行保留（新的 @[ID]"…"[ID]@ 會一併去掉）
    assert (ctx.root / "a.txt").read_text(encoding="utf-8") == "old style\n"


def test_pat_block_is_literal_search(ctx):
    pat = api.read_pat('@[t1]"a.b*c"[t1]@', ctx)
    assert pat.src == "a.b*c"
    assert not pat.regex
