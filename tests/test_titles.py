"""basic.= 的 UI 標題只顯示實際變動的行數；路徑顯示不出現重複斜線。"""
import api


def test_title_counts_only_changed_lines():
    t = api.human_title("basic.=", {"path": "#\\貪吃蛇.py", "old": "abc\n123", "new": "abc\n234"})
    assert t == "替換 工作資料夾/貪吃蛇.py 中的 1 行代碼"


def test_title_counts_deleted_middle_line():
    t = api.human_title("basic.=", {"path": "#\\a.py", "old": "x\ny\nz", "new": "x\nz"})
    assert t.endswith("中的 1 行代碼")


def test_title_does_not_repeat_old_text():
    t = api.human_title("basic.=", {"path": "#\\a.py", "old": "secret_code_here", "new": "other"})
    assert "secret_code_here" not in t


def test_path_has_no_double_slash():
    t = api.human_title("basic.=", {"path": "#\\\\貪吃蛇.py", "old": "a", "new": "b"})
    assert "//" not in t
