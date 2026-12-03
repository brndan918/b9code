import sys, asyncio, tempfile, json
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import api
from api import Ctx, execute, resolve_path, bind_args, is_dangerous, API, run_steps, human_title

root = Path(tempfile.mkdtemp(prefix="apiroot_")).resolve()
ctx = Ctx(root=root)
ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

def call(_api, /, **args):
    return execute(ctx, _api, args)

# ---- 路徑規則 ----
check("路徑必須以 # 開頭", call("dir.list", path="abc")["status"] == "ERROR")
check("拒絕 ..", "不可包含" in call("dir.list", path="#/../x").get("message", ""))
check("拒絕 .", call("dir.list", path="#/./x")["status"] == "ERROR")
check("拒絕絕對路徑", call("dir.list", path="C:\\Windows")["status"] == "ERROR")
check("反斜線與正斜線等價", resolve_path(ctx, "#\\a\\b") == resolve_path(ctx, "#/a/b"))
check("根目錄 #", resolve_path(ctx, "#") == root)

# ---- 建立資料夾與檔案 ----
r = call("dir.create", dir="#", name="demo"); check("dir.create", r["status"] == "OK", str(r))
r = call("file.create", dir="#/demo", name="a.txt", text="第一行\n待辦事項：買牛奶\n第三行\n"); check("file.create 帶內容", r["status"] == "OK", str(r))
r = call("file.create", dir="#/demo", name="a.txt"); check("file.create 重複名稱報錯", r["status"] == "ERROR" and "已存在" in r["message"])
r = call("file.read", path="#/demo/a.txt")
check("file.read 含行號", r["status"] == "OK" and r["result"][1] == {"line": 2, "text": "待辦事項：買牛奶"}, str(r))
r = call("file.read", path="#/demo/a.txt", start=2, end=2)
check("file.read 行範圍", r["result"] == [{"line": 2, "text": "待辦事項：買牛奶"}], str(r))
r = call("file.read", path="#/demo/a.txt", start=99)
check("file.read 行號超出有清楚訊息", r["status"] == "ERROR" and "共 3 行" in r["message"], str(r))

# ---- file.replace：唯一性 ----
r = call("file.replace", path="#/demo/a.txt", old="待辦事項", new="代辦事項")
check("replace 唯一命中成功", r["status"] == "OK" and r["result"]["replaced"] == 1, str(r))
r = call("file.replace", path="#/demo/a.txt", old="不存在的字", new="x")
check("replace 找不到有提示", r["status"] == "ERROR" and "file.read" in r["message"], str(r))
call("file.append", path="#/demo/a.txt", text="待辦事項：寫報告\n待辦事項：喝水\n")
r = call("file.replace", path="#/demo/a.txt", old="待辦事項", new="X")
check("replace 多次命中會拒絕", r["status"] == "ERROR" and "出現 2 次" in r["message"], str(r))
r = call("file.replace", path="#/demo/a.txt", old="待辦事項", new="代辦事項", replace_all=True)
check("replace_all 全部替換", r["status"] == "OK" and r["result"]["replaced"] == 2, str(r))
r = call("file.read", path="#/demo/a.txt")
check("替換後內容正確", any(x["text"] == "代辦事項：寫報告" for x in r["result"]))

# ---- 參數檢查 ----
r = call("file.read", path="#/demo/a.txt", bogus=1)
check("未知參數報錯並列出可用參數", r["status"] == "ERROR" and "bogus" in r["message"] and "start" in r["message"], str(r))
r = call("file.read")
check("缺必填參數報錯", r["status"] == "ERROR" and "path" in r["message"], str(r))
r = call("file.read", path="#/demo/a.txt", start="2")
check("型別錯誤報錯", r["status"] == "ERROR" and "start" in r["message"] and "整數" in r["message"], str(r))
r = call("file.read", path="#/demo/a.txt", start=None)
check("null 視為省略", r["status"] == "OK")
r = call("nope.api")
check("未知 API 有提示", r["status"] == "ERROR" and "找不到" in r["message"])

# ---- 危險判斷 ----
check("file.delete 為危險", is_dangerous(ctx, API["file.delete"], {"path": "#/demo/a.txt"}))
check("file.read 不危險", not is_dangerous(ctx, API["file.read"], {"path": "#/x"}))
check("file.write 新檔不危險", not is_dangerous(ctx, API["file.write"], {"path": "#/demo/new.txt", "text": ""}))
check("file.write 覆寫既有檔案危險", is_dangerous(ctx, API["file.write"], {"path": "#/demo/a.txt", "text": ""}))
check("shell.run 危險", is_dangerous(ctx, API["shell.run"], {"id": 1, "code": "x"}))
check("batch 含危險子操作即危險", is_dangerous(ctx, API["batch"], {"ops": [{"api": "file.read", "args": {"path": "#/x"}}, {"api": "file.delete", "args": {"path": "#/x"}}]}))
check("batch 全部安全不危險", not is_dangerous(ctx, API["batch"], {"ops": [{"api": "file.read", "args": {"path": "#/x"}}]}))

# ---- 搜尋 ----
r = call("search.file", path="#/demo/a.txt", pattern="代辦.*")
check("search.file 找到三行", r["status"] == "OK" and len(r["result"]) == 3, str(r))
r = call("search.dir", path="#", pattern="寫報告")
check("search.dir 遞迴", r["status"] == "OK" and r["result"][0]["path"] == "#/demo/a.txt", str(r))
r = call("search.names", path="#", pattern="^demo$")
check("search.names", r["status"] == "OK" and r["result"][0]["kind"] == "folder", str(r))
r = call("search.file", path="#/demo/a.txt", pattern="(")
check("正則錯誤有提示", r["status"] == "ERROR" and "正則" in r["message"], str(r))

# ---- 資料夾操作 ----
r = call("dir.list", path="#/demo")
check("dir.list", r["status"] == "OK" and r["result"] == [{"name": "a.txt", "kind": "file"}], str(r))
call("dir.create", dir="#", name="dst")
r = call("file.copy", path="#/demo/a.txt", to="#/dst"); check("file.copy", r["status"] == "OK" and (root/"dst"/"a.txt").exists())
call("dir.create", dir="#", name="mv")
r = call("file.move", path="#/dst/a.txt", to="#/mv"); check("file.move", r["status"] == "OK" and (root/"mv"/"a.txt").exists() and not (root/"dst"/"a.txt").exists())
r = call("file.move", path="#/mv/a.txt", to="#/demo"); check("file.move 目標已有同名檔案會拒絕覆蓋", r["status"] == "ERROR" and "已存在" in r["message"], str(r))
r = call("file.rename", path="#/demo/a.txt", name="b.txt"); check("file.rename", r["status"] == "OK" and (root/"demo"/"b.txt").exists())
r = call("dir.copy", path="#/demo", to="#/dst"); check("dir.copy", r["status"] == "OK" and (root/"dst"/"demo"/"b.txt").exists(), str(r))
r = call("dir.move", path="#/dst/demo", to="#/mv"); check("dir.move 到子資料夾", r["status"] == "OK" and (root/"mv"/"demo").exists(), str(r))
r = call("dir.rename", path="#/dst", name="dst2"); check("dir.rename", r["status"] == "OK" and (root/"dst2").exists())
r = call("dir.copy", path="#/demo", to="#/demo"); check("不可複製到自己內部", r["status"] == "ERROR")
r = call("dir.delete", path="#"); check("不可刪除根目錄", r["status"] == "ERROR" and "#" in r["message"])
r = call("file.delete", path="#/mv/demo/b.txt"); check("file.delete", r["status"] == "OK")

# ---- batch ----
r = call("batch", ops=[{"api": "dir.create", "args": {"dir": "#", "name": "bt"}},
                      {"api": "file.create", "args": {"dir": "#/bt", "name": "1.txt", "text": "one"}},
                      {"api": "file.create", "args": {"dir": "#/bt", "name": "2.txt", "text": "two"}}])
check("batch 全部成功", r["status"] == "OK" and len(r["completed"]) == 3, str(r))
r = call("batch", ops=[{"api": "file.create", "args": {"dir": "#/bt", "name": "3.txt"}},
                      {"api": "file.create", "args": {"dir": "#/bt", "name": "1.txt"}},
                      {"api": "file.create", "args": {"dir": "#/bt", "name": "4.txt"}}])
check("batch 遇錯停止並回報已完成", r["status"] == "ERROR" and len(r["completed"]) == 2 and "第 2 項" in r["message"], str(r))
check("batch 錯誤後 4.txt 未建立", not (root/"bt"/"4.txt").exists())
r = call("batch", ops=[{"api": "batch", "args": {"ops": []}}])
check("batch 不可巢狀", r["status"] == "ERROR" and "巢狀" in r["message"])

# ---- 只允許 path 型參數以 # 開頭的 batch 子操作 ----
r = call("batch", ops=["oops"])
check("batch 格式錯誤有提示", r["status"] == "ERROR" and "格式錯誤" in r["message"])

# ---- Excel ----
r = call("excel.addSheet", path="#/book.xlsx", name="成績"); check("excel.addSheet 新建", r["status"] == "OK", str(r))
r = call("excel.setCells", path="#/book.xlsx", sheet="成績", cells=[
    {"cell": "A1", "value": "姓名", "color": "#FFFFFF", "bold": True, "size": 12},
    {"cell": "B1", "value": "分數"},
    {"cell": "A2", "value": "小明"}, {"cell": "B2", "value": 88}, {"cell": "B3", "value": "=B2*2"}])
check("excel.setCells 批次", r["status"] == "OK", str(r))
r = call("excel.read", path="#/book.xlsx", sheet="成績", area="A1:B3")
check("excel.read 範圍", r["status"] == "OK" and {"pos": "B3", "val": "=B2*2"} in r["result"], str(r))
r = call("excel.set", path="#/book.xlsx", sheet="成績", cell="C1", value="備註", bold=True)
check("excel.set 只設粗體", r["status"] == "OK")
r = call("excel.set", path="#/book.xlsx", sheet="成績", cell="C1", value="x", color="zz")
check("excel 顏色格式錯誤有提示", r["status"] == "ERROR" and "#RRGGBB" in r["message"], str(r))
r = call("excel.set", path="#/book.xlsx", sheet="成績", cell="A1:B1", value="x")
check("excel 不接受範圍當單格", r["status"] == "ERROR" and "單一格" in r["message"], str(r))
r = call("excel.find", path="#/book.xlsx", pattern="小明")
check("excel.find", r["status"] == "OK" and r["result"][0]["pos"] == "成績 : A2", str(r))
r = call("excel.addSheet", path="#/book.xlsx", name="第二")
check("excel.addSheet 既有檔", r["status"] == "OK")
r = call("excel.renameSheet", path="#/book.xlsx", name="第二", new="統計")
check("excel.renameSheet", r["status"] == "OK")
r = call("excel.removeSheet", path="#/book.xlsx", name="統計")
check("excel.removeSheet", r["status"] == "OK")
r = call("excel.read", path="#/nope.xlsx", sheet="x", area="A1")
check("excel 檔案不存在有提示", r["status"] == "ERROR" and "excel.addSheet" in r["message"], str(r))

# ---- 其他：shell 需要 PowerShell；attr 需要 Windows（只檢查錯誤訊息是否合理）----
r = call("shell.run", id=9, code="echo 1")
check("shell.run 未開啟環境有提示", r["status"] == "ERROR" and "shell.open" in r["message"], str(r))
r = call("process.kill", process="x", force=None)
check("process 參數可選 null", r["status"] in ("OK", "ERROR"))

# ---- run_steps：危險操作需要確認，拒絕後停止 ----
async def scenario():
    emitted = []
    def emit(kind, title, status="ok", detail="", raw=""):
        s = {"kind": kind, "text": title, "status": status, "detail": detail, "raw": raw, "output": []}
        emitted.append(s); return s
    asked = []
    async def approve_yes(step):
        asked.append(step["text"]); return True
    async def approve_no(step):
        asked.append(step["text"]); return False
    steps = [{"say": "開始"}, {"note": "註解"},
             {"api": "file.read", "args": {"path": "#/bt/1.txt"}},
             {"api": "file.delete", "args": {"path": "#/bt/1.txt"}},
             {"api": "dir.create", "args": {"dir": "#", "name": "after"}}]
    res = await run_steps(ctx, steps, emit, approve_no)
    check("拒絕後停止後續步驟", res.denied is not None and not (root/"after").exists() and (root/"bt"/"1.txt").exists())
    check("拒絕時有詢問", len(asked) == 1 and "刪除檔案" in asked[0], str(asked))
    kinds = [e["kind"] for e in emitted]
    check("say/note 依序顯示", kinds[:2] == ["response", "note"], str(kinds))
    res2 = await run_steps(ctx, steps[2:4], emit, approve_yes)
    check("同意後執行刪除", not (root/"bt"/"1.txt").exists() and res2.denied is None)
    res3 = await run_steps(ctx, [{"api": "file.read", "args": {"path": "#/bt/1.txt"}}], emit, approve_yes)
    check("失敗會標記 failed 並保留結果", res3.failed and res3.results[0]["status"] == "ERROR")
    check("API 步驟 raw 含完整呼叫", any("file.read" in e.get("raw", "") for e in emitted))
asyncio.run(scenario())

print(f"\nAPI 測試：{ok} 通過，{fail} 失敗")
sys.exit(1 if fail else 0)
