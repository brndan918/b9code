"""zip 解壓縮的目的資料夾與時間戳子資料夾規則。
測試檔使用未加密的 zip（標準函式庫建立），AESZipFile 同樣可讀取。"""
import re
import tempfile
import zipfile
from pathlib import Path

import pytest

from api import ApiError, Ctx, zip_extract

STAMP = re.compile(r"^unzip-\d{4}-\d{2}-\d{2} \d{2}-\d{2}-\d{2}(?: \(\d+\))?$")


@pytest.fixture
def root(tmp_path):
    return tmp_path


def _make_zip(path: Path, entries: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in entries.items():
            zf.writestr(name, text)


def _ctx(root: Path) -> Ctx:
    return Ctx(root=root)


def test_no_dir_and_zip_folder_nonempty_creates_stamped_folder(root):
    _make_zip(root / "a.zip", {"hello.txt": "hi"})
    zip_extract(_ctx(root), path="#\\a.zip", password="x")
    subs = [p for p in root.iterdir() if p.is_dir()]
    assert len(subs) == 1 and STAMP.match(subs[0].name), subs
    assert (subs[0] / "hello.txt").read_text() == "hi"


def test_empty_dir_extracts_directly(root):
    _make_zip(root / "a.zip", {"hello.txt": "hi"})
    (root / "dest").mkdir()
    zip_extract(_ctx(root), path="#\\a.zip", password="x", dir="#\\dest")
    assert (root / "dest" / "hello.txt").read_text() == "hi"
    assert not any(STAMP.match(p.name) for p in (root / "dest").iterdir())


def test_nonempty_dir_creates_stamped_subfolder_inside_it(root):
    _make_zip(root / "a.zip", {"hello.txt": "hi"})
    dest = root / "dest"
    dest.mkdir()
    (dest / "existing.txt").write_text("keep")
    zip_extract(_ctx(root), path="#\\a.zip", password="x", dir="#\\dest")
    subs = [p for p in dest.iterdir() if p.is_dir()]
    assert len(subs) == 1 and STAMP.match(subs[0].name), subs
    assert (subs[0] / "hello.txt").read_text() == "hi"
    assert (dest / "existing.txt").read_text() == "keep"           # 原有檔案不受影響
    assert not (dest / "hello.txt").exists()                        # 沒有直接解壓進 dest


def test_same_second_collision_gets_suffix(root, monkeypatch):
    import datetime as _dt
    _make_zip(root / "a.zip", {"hello.txt": "hi"})
    dest = root / "dest"
    dest.mkdir()
    (dest / "existing.txt").write_text("keep")
    fixed = "unzip-2026-01-02 03-04-05"
    (dest / fixed).mkdir()                                          # 同一秒的資料夾已存在

    class _FixedDatetime(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5)
    monkeypatch.setattr(_dt, "datetime", _FixedDatetime)

    zip_extract(_ctx(root), path="#\\a.zip", password="x", dir="#\\dest")
    assert (dest / f"{fixed} (2)" / "hello.txt").read_text() == "hi"


def test_path_traversal_cancels_and_removes_created_folder(root):
    """壓縮檔內含 ../ 路徑時取消，並移除剛建立的時間戳資料夾。"""
    _make_zip(root / "evil.zip", {"../escape.txt": "x"})
    dest = root / "dest"
    dest.mkdir()
    (dest / "existing.txt").write_text("keep")
    with pytest.raises(ApiError):
        zip_extract(_ctx(root), path="#\\evil.zip", password="x", dir="#\\dest")
    assert not any(STAMP.match(p.name) for p in dest.iterdir())     # 失敗後不留下空資料夾
    assert not (dest / "escape.txt").exists()
    assert not (root / "escape.txt").exists()


def test_missing_dir_is_rejected(root):
    _make_zip(root / "a.zip", {"hello.txt": "hi"})
    with pytest.raises(ApiError):
        zip_extract(_ctx(root), path="#\\a.zip", password="x", dir="#\\nope")
