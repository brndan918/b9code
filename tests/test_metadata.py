"""回傳檔案或資料夾時附上的 metadata（行數、字元數、大小、資料夾內數量）。"""
import api
from api import Ctx


def _root(tmp_path):
    (tmp_path / "貪吃蛇.py").write_text("貪吃蛇\n第二行 貪吃蛇\n", encoding="utf-8")
    (tmp_path / "src" / "sub").mkdir(parents=True)
    (tmp_path / "src" / "a.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "src" / "b.txt").write_text("y\n", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00\x01")
    return Ctx(root=tmp_path)


def test_size_text():
    assert api.size_text(473) == "473b"
    assert api.size_text(1741) == "1.7kb"
    assert api.size_text(3 * 1024 * 1024) == "3.0mb"


def test_file_meta_counts_lines_and_chars(tmp_path):
    ctx = _root(tmp_path)
    meta = api.file_meta(tmp_path / "貪吃蛇.py")
    assert meta["line"] == 2
    assert meta["char"] == len("貪吃蛇\n第二行 貪吃蛇\n")
    assert meta["size"].endswith("b")


def test_binary_file_has_null_line_and_char(tmp_path):
    _root(tmp_path)
    meta = api.file_meta(tmp_path / "bin.dat")
    assert meta["line"] is None and meta["char"] is None and meta["size"]


def test_folder_meta_counts_first_level_only(tmp_path):
    _root(tmp_path)
    assert api.folder_meta(tmp_path / "src") == {"file": 2, "folder": 1}
    assert api.folder_meta(tmp_path) == {"file": 2, "folder": 1}   # 貪吃蛇.py、bin.dat；只有 src，sub 在更深層不計


def test_search_file_result_has_path_line_char_size_match(tmp_path):
    ctx = _root(tmp_path)
    out = api.API_REGISTRY["basic.?"].fn(ctx, path="#\\貪吃蛇.py",
                                        text=api.read_pat('"貪吃蛇"', ctx))
    assert len(out) == 2
    first = out[0]
    assert list(first)[:5] == ["path", "re", "line", "char", "size"]
    assert first["line"] == 2 and first["char"] == 12
    assert first["match"] == "1~1" and out[1]["match"] == "2~2"


def test_search_names_returns_folder_counts(tmp_path):
    ctx = _root(tmp_path)
    out = api.API_REGISTRY["basic.???"].fn(ctx, dir="#", text=api.read_pat('"src"', ctx))
    assert out == [{"path": "#\\src", "re": "src", "file": 2, "folder": 1}]


def test_list_dirs_items_have_folder_counts(tmp_path):
    ctx = _root(tmp_path)
    out = api.API_REGISTRY["basic.!!!"].fn(ctx, dir="#", low=1, high=-1)
    assert out["items"] == [{"dir": "#", "name": "src", "file": 2, "folder": 1}]


def test_read_header_has_file_info(tmp_path):
    ctx = _root(tmp_path)
    text = api.dump(api.API_REGISTRY["basic.!"].fn(ctx, path="#\\src\\a.txt", line1=1, line2=-1))
    assert text.split("\n")[0].startswith("[#\\src/a.txt] line:1 char:2 size:")
