"""RESPONSE 區塊的反引號轉義：兩個反引號 `` 還原為一個 `，例如 ``` 寫成六個反引號。
區塊結束的 ``` 必須獨占一行。"""
from api import parse_ai_output, response_text

T = "`" * 3          # 三個反引號（程式碼區塊標記）
E = "`" * 6          # 在 RESPONSE 內代表一個 ```


def _wrap(*blocks: str, end: str = "等待回傳結果") -> str:
    return "請求已被接受\n" + "".join(blocks) + end + "\n"


def test_escaped_fence_inside_response_is_kept_as_text():
    raw = _wrap(
        f"{T}\n// RESPONSE\n這是程式碼:\n{E}python\nprint(\"hi\")\n{E}\n{T}\n"
    )
    parsed = parse_ai_output(raw)
    assert parsed is not None
    kind, body = parsed.items[0]
    assert kind == "response"
    assert body == "這是程式碼:\n" + T + "python\nprint(\"hi\")\n" + T


def test_double_backtick_becomes_single():
    assert response_text("行內 ``x`` 變成 `x`") == "行內 `x` 變成 `x`"
    assert response_text("單一反引號 `x` 保留") == "單一反引號 `x` 保留"
    assert response_text("沒有反引號的文字") == "沒有反引號的文字"


def test_unescaped_fence_line_breaks_parsing():
    """未轉義、獨占一行的 ``` 會被視為格式錯誤（回傳 None），而不是悄悄截斷回應。"""
    raw = _wrap(f"{T}\n// RESPONSE\n{T}python\nx\n{T}\n{T}\n", end="任務已完成")
    assert parse_ai_output(raw) is None


def test_inline_fence_mid_line_does_not_close_block():
    """行中間出現的 ``` 不應結束區塊（只有獨占一行的 ``` 才會結束）。
    注意：這種寫法本身不是正確用法，AI 應使用 `` 轉義；這裡只確認區塊不會被提早結束。"""
    raw = _wrap(f"{T}\n// RESPONSE\n內容 {T} 中間\n{T}\n")
    parsed = parse_ai_output(raw)
    assert parsed is not None
    assert len(parsed.items) == 1
    assert "中間" in parsed.items[0][1]


def test_api_block_after_escaped_response_still_parses():
    raw = _wrap(
        f"{T}\n// RESPONSE\n示範:\n{E}text\nhi\n{E}\n{T}\n"
        f"{T}\n// API\nAPI.basic.+++(dir=\"#\", name=\"d\");\n{T}\n"
    )
    parsed = parse_ai_output(raw)
    assert parsed is not None
    assert [k for k, _ in parsed.items] == ["response", "api"]
    assert "basic.+++" in parsed.items[1][1]


def test_api_block_is_not_unescaped():
    raw = _wrap(f"{T}\n// API\nAPI.basic.+(path=\"#\\\\a.txt\", text=\"``\");\n{T}\n")
    parsed = parse_ai_output(raw)
    assert parsed is not None
    assert "``" in parsed.items[0][1]
