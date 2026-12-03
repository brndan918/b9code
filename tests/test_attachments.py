import pytest

from attachments import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_TOTAL_CHARS,
    AttachmentError,
    build_user_content,
    decode_text,
    prepare_attachments,
)


def test_plain_text_file_is_accepted_and_crlf_normalized():
    files = prepare_attachments([("notes.txt", "第一行\r\n第二行".encode("utf-8"))])
    assert files == [{"name": "notes.txt", "size": len("第一行\r\n第二行".encode("utf-8")),
                      "text": "第一行\n第二行"}]


def test_env_file_is_always_rejected():
    for name in (".env", ".ENV", ".env.local", "config/.env"):
        with pytest.raises(AttachmentError, match=".env"):
            prepare_attachments([(name, b"TOKEN=secret")])


def test_binary_extensions_are_rejected():
    for name in ("photo.png", "scan.pdf", "report.docx", "data.xlsx"):
        with pytest.raises(AttachmentError, match="不是支援的文字檔類型"):
            prepare_attachments([(name, b"abc")])


def test_text_extension_with_binary_content_is_rejected():
    with pytest.raises(AttachmentError, match="二進位"):
        prepare_attachments([("fake.txt", b"\x89PNG\r\n\x1a\n\x00\x00")])


def test_extensionless_text_file_is_accepted():
    files = prepare_attachments([("LICENSE", b"MIT License")])
    assert files[0]["text"] == "MIT License"


def test_path_components_are_stripped_from_names():
    files = prepare_attachments([("C:\\Users\\me\\todo.md", b"- [ ] item")])
    assert files[0]["name"] == "todo.md"


def test_size_and_count_limits():
    with pytest.raises(AttachmentError, match="上限"):
        prepare_attachments([("big.txt", b"a" * (MAX_FILE_BYTES + 1))])
    with pytest.raises(AttachmentError, match="最多只能附加"):
        prepare_attachments([("a.txt", b"x")] * (MAX_FILES + 1))


def test_total_text_limit():
    chunk = b"a" * (MAX_TOTAL_CHARS // 2 + 1)
    with pytest.raises(AttachmentError, match="合計超過"):
        prepare_attachments([("a.txt", chunk), ("b.txt", chunk)])


def test_decode_utf8_and_big5():
    assert decode_text("繁體中文 UTF-8".encode("utf-8")) == "繁體中文 UTF-8"
    assert decode_text("繁體中文 Big5".encode("cp950")) == "繁體中文 Big5"


def test_utf8_bom_is_stripped():
    assert decode_text(b"\xef\xbb\xbfhello") == "hello"


def test_build_content_without_files_is_plain_text():
    assert build_user_content("  hi  ", []) == "hi"


def test_build_content_with_files_appends_text_blocks():
    files = [{"name": "a.py", "size": 10, "text": "print(1)\n"}]
    content = build_user_content("幫我看這段程式", files)
    assert content.startswith("幫我看這段程式")
    assert "--- 附件：a.py（10 B）---" in content
    assert "print(1)" in content
    assert "--- 附件結束：a.py ---" in content


def test_build_content_defaults_prompt_when_text_empty():
    files = [{"name": "a.txt", "size": 1, "text": "x"}]
    assert build_user_content("", files).startswith("請閱讀以下附件內容")
