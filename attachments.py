"""附件處理：只接受純文字類檔案，把內容以文字附在用戶訊息後面，一起送給 AI。

設計重點：
- 文字檔可以送給任何 Qwen 模型，因為內容就是訊息的一部分，不需要檔案上傳 API。
- 圖片、PDF、Office 文件等二進位檔需要 Qwen 的檔案上傳協定，目前尚未實作，會被明確拒絕。
- .env 含有密碼與 Token，任何情況都不允許附加。
"""
from __future__ import annotations

import codecs
from pathlib import Path

# 允許的文字類副檔名（小寫）。沒有副檔名的檔案（例如 LICENSE、Makefile）會改用內容判斷。
TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".xml",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".log",
    ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue",
    ".py", ".ipynb", ".sql", ".sh", ".bash", ".ps1", ".psm1", ".bat", ".cmd",
    ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".go", ".rs", ".rb",
    ".php", ".swift", ".r", ".lua", ".pl", ".dart", ".srt", ".vtt", ".tex", ".bib", ".adoc",
})
MAX_FILE_BYTES = 1024 * 1024          # 單一檔案原始大小上限：1 MB
MAX_FILES = 10                        # 單則訊息最多附件數
MAX_TOTAL_CHARS = 200_000             # 所有附件文字合計字元上限（避免超出模型輸入長度）
MAX_NAME_CHARS = 120
DEFAULT_PROMPT = "請閱讀以下附件內容，並依附件回答。"


class AttachmentError(ValueError):
    """附件不符合規定；訊息會原樣顯示給用戶。"""


def safe_name(raw: str) -> str:
    """只保留檔名（去掉任何路徑），並限制長度。"""
    name = Path(str(raw).replace("\\", "/")).name.strip()
    if not name:
        raise AttachmentError("附件缺少檔名")
    return name[:MAX_NAME_CHARS]


def is_env_file(name: str) -> bool:
    low = name.lower()
    return low == ".env" or low.startswith(".env.")


def decode_text(data: bytes) -> str | None:
    """嘗試以常見的繁中 / 簡中 / UTF-8 編碼解讀；含 NUL 或無法解碼時視為二進位檔，回傳 None。"""
    if b"\x00" in data:
        return None
    if data.startswith(codecs.BOM_UTF8):
        try:
            return data[len(codecs.BOM_UTF8):].decode("utf-8")
        except UnicodeDecodeError:
            return None
    for enc in ("utf-8", "cp950", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def prepare_attachments(items: list[tuple[str, bytes]]) -> list[dict]:
    """驗證並解析附件。回傳 [{name, size, text}, ...]；任何不合規的檔案都會丟出 AttachmentError。"""
    if len(items) > MAX_FILES:
        raise AttachmentError(f"最多只能附加 {MAX_FILES} 個檔案")
    out: list[dict] = []
    total = 0
    for raw_name, data in items:
        name = safe_name(raw_name)
        if is_env_file(name):
            raise AttachmentError("為保護密碼與 Token，不允許附加 .env 檔案")
        suffix = Path(name).suffix.lower()
        if suffix and suffix not in TEXT_EXTENSIONS:
            raise AttachmentError(
                f"「{name}」不是支援的文字檔類型。目前僅支援純文字檔（例如 .txt .py .csv .md .json）；"
                "圖片、PDF、Office 文件等二進位檔目前尚不支援。"
            )
        if len(data) > MAX_FILE_BYTES:
            raise AttachmentError(f"「{name}」超過 {fmt_size(MAX_FILE_BYTES)} 上限")
        text = decode_text(data)
        if text is None:
            raise AttachmentError(f"「{name}」無法當成文字讀取（可能是二進位檔），目前不支援")
        text = text.replace("\r\n", "\n")
        total += len(text)
        if total > MAX_TOTAL_CHARS:
            raise AttachmentError(f"附件內容合計超過 {MAX_TOTAL_CHARS:,} 字元，請縮小檔案或分次傳送")
        out.append({"name": name, "size": len(data), "text": text})
    return out


def build_user_content(text: str, files: list[dict]) -> str:
    """把用戶文字與附件內容組成要送給 AI 的訊息。沒有附件時原樣回傳文字。"""
    body = text.strip() or (DEFAULT_PROMPT if files else "")
    if not files:
        return body
    lines = [body, "", "以下為用戶附上的檔案內容（純文字）："]
    for f in files:
        lines += [
            "",
            f"--- 附件：{f['name']}（{fmt_size(f['size'])}）---",
            f["text"].rstrip("\n"),
            f"--- 附件結束：{f['name']} ---",
        ]
    return "\n".join(lines)
