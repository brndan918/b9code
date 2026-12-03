"""basic.+（只能在檔尾附加）的離線測試。"""
import api
from api import Ctx


def _append(root, path, text):
    ctx = Ctx(root=root)
    return api.API_REGISTRY["basic.+"].fn(ctx, path=path, text=text)


def _mk(tmp_path, content):
    f = tmp_path / "a.txt"
    f.write_bytes(content.encode("utf-8"))
    return f


def test_append_goes_to_end(tmp_path):
    f = _mk(tmp_path, "1\n2\n3\n")
    _append(tmp_path, "#\\a.txt", "4\n")
    assert f.read_text(encoding="utf-8") == "1\n2\n3\n4\n"


def test_append_without_trailing_newline_adds_newline(tmp_path):
    # 檔案末尾沒有換行時，追加會自動補上換行（避免接在最後一行後面）
    f = _mk(tmp_path, "1\n2")
    _append(tmp_path, "#\\a.txt", "3")
    assert f.read_text(encoding="utf-8") == "1\n2\n3"
