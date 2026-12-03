from pathlib import Path
import sys, re
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import api
from api import parse_ai_output, FormatError, jsonc_to_json

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

def parse(s):
    return parse_ai_output(s)

# 1. 基本
r = parse('```jsonc\n{"status":"done","steps":[{"say":"hi"}]}\n```')
check("基本解析", r["status"] == "done" and r["steps"] == [{"say": "hi"}])

# 2. 註解變成 note，順序保留，且不被執行
src = '''```jsonc
{
  "status": "waiting_result",
  "steps": [
  // 第一步
  {"api": "dir.list", "args": {"path": "#"}},
  // 第二步
  {"say": "好"}
  ]
}
```'''
r = parse(src)
check("註解變成 note 並保留順序", [list(s.keys())[0] for s in r["steps"]] == ["note", "api", "note", "say"], str(r["steps"]))
check("note 內容正確", r["steps"][0] == {"note": "第一步"} and r["steps"][2] == {"note": "第二步"})

# 3. 尾隨逗號、漏寫逗號
r = parse('{"status":"done","steps":[{"say":"a"},{"say":"b"},]}')
check("尾隨逗號", len(r["steps"]) == 2)
r = parse('{"status":"done","steps":[{"say":"a"}\n{"say":"b"}]}')
check("漏寫逗號自動補上", len(r["steps"]) == 2)
r = parse('{"status":"done","steps":[{"say":"a"}\n// 中間註解\n{"say":"b"}]}')
check("漏寫逗號 + 註解", [list(s)[0] for s in r["steps"]] == ["say", "note", "say"], str(r["steps"]))

# 4. 三個雙引號多行字串，內含引號不用跳脫
src = '{"status":"done","steps":[{"api":"file.create","args":{"dir":"#","name":"a.ps1","text":"""Write-Host "Hello"\nGet-Date\\n"""}}]}'
r = parse(src)
check("""多行字串保留內容與引號""", r["steps"][0]["args"]["text"] == 'Write-Host "Hello"\nGet-Date\\n', repr(r["steps"][0]["args"]["text"]))

# 5. 非法跳脫（正規表示式 \d）自動修正
r = parse(r'{"status":"done","steps":[{"api":"search.file","args":{"path":"#/a.txt","pattern":"\d+\.\d+"}}]}')
check("非法跳脫 \\d 視為反斜線", r["steps"][0]["args"]["pattern"] == r"\d+\.\d+", r["steps"][0]["args"]["pattern"])

# 6. 合法跳脫保留
r = parse(r'{"status":"done","steps":[{"say":"換行\n引號\"反斜線\\\\"}]}')
check("合法跳脫 \\n \\\" \\\\", r["steps"][0]["say"] == '換行\n引號"反斜線' + chr(92)*2)

# 7. 字串內直接換行自動轉換
r = parse('{"status":"done","steps":[{"say":"第一行\n第二行"}]}')
check("字串內直接換行", r["steps"][0]["say"] == "第一行\n第二行")

# 8. URL 內含 // 不被當成註解
r = parse('{"status":"done","steps":[{"api":"web.download","args":{"url":"https://a.com//b","path":"#/f.zip"}}]}')
check("字串內 // 不是註解", r["steps"][0]["args"]["url"] == "https://a.com//b")

# 9. 物件內註解被丟棄
r = parse('{"status":"done",\n"steps":[{"api":"dir.list", // 不要這個註解\n"args":{"path":"#"}}]}')
check("物件內註解丟棄", r["steps"][0] == {"api": "dir.list", "args": {"path": "#"}}, str(r["steps"]))

# 10. 區塊外文字被忽略
r = parse('好的，我來處理。\n```jsonc\n{"status":"done","steps":[]}\n```\n以上。')
check("區塊外文字忽略", r["status"] == "done")

# 11. 錯誤案例（應丟 FormatError 且訊息有用）
cases = {
  "缺 status": ('{"steps":[]}', "status"),
  "status 錯誤值": ('{"status":"finished","steps":[]}', "status"),
  "steps 不是陣列": ('{"status":"done","steps":{}}', "steps"),
  "步驟缺欄位": ('{"status":"done","steps":[{}]}', "say、api"),
  "步驟兩種欄位": ('{"status":"done","steps":[{"say":"a","api":"dir.list"}]}', "只能包含"),
  "api 缺 name": ('{"status":"done","steps":[{"api":""}]}', "api"),
  "多個區塊": ('```jsonc\n{"status":"done","steps":[]}\n```\n```jsonc\n{}\n```', "多個"),
  "字串沒結束": ('{"status":"done","steps":[{"say":"abc}]}', "沒有結束"),
  "空輸出": ('   ', "空"),
  "舊格式（請求已被接受）": ('請求已被接受\n```\n// RESPONSE\nhi\n```\n任務已完成', "JSON"),
}
for name, (src, key) in cases.items():
    try:
        parse(src)
        check(f"錯誤偵測：{name}", False, "沒有丟錯")
    except FormatError as e:
        check(f"錯誤偵測：{name}", key in str(e), str(e))

# 12. prompt.txt 內的範例都能解析
prompt = open(Path(__file__).resolve().parent.parent / "prompt.txt", encoding="utf-8").read().replace("\r\n", "\n")
blocks = re.findall(r"```jsonc\n(.*?)```", prompt, re.S)
check("prompt 內有 jsonc 範例", len(blocks) >= 4, str(len(blocks)))
for i, b in enumerate(blocks, 1):
    try:
        r = parse("```jsonc\n" + b + "```")
        check(f"prompt 範例 {i} 可解析（status={r['status']}）", True)
    except FormatError as e:
        check(f"prompt 範例 {i} 可解析", False, str(e))

print(f"\n解析測試：{ok} 通過，{fail} 失敗")
sys.exit(1 if fail else 0)
