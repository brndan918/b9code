import sys, re, base64
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from api import ps_wrap_command

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

def decode(wrapped: str) -> str:
    m = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", wrapped)
    return base64.b64decode(m.group(1)).decode("utf-8") if m else ""

samples = [
    "Write-Output '第一行 \"引號\"'",
    "$x = '貪吃蛇'\nWrite-Output $x\n'第二行'",
    "@\"\n多行 here-string\n\"@",
    "Get-ChildItem -Path 'C:\\使用者\\文件' | Out-Null",
]
for cmd in samples:
    w = ps_wrap_command(cmd)
    check("包裝後只含 ASCII", w.isascii(), repr(w[:80]))
    check("單行（不含換行）", "\n" not in w and "\r" not in w)
    check("往返還原一致", decode(w) == cmd, repr(decode(w)))

def test_ps_encoding_all_checks_pass():
    assert fail == 0, f"{fail} checks failed"


if __name__ == "__main__":
    print(f"\n{ok} passed, {fail} failed")
    sys.exit(1 if fail else 0)
