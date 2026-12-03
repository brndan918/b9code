"""讀取類 API 沒有用 DEFINE 接住回傳值時，應被偵測出來，讓程式自動提醒 AI。"""
import ast
from pathlib import Path

from api import API_OVERLOADS, READ_APIS, find_unreturned_reads

ROOT = Path(__file__).resolve().parent.parent


def test_unreturned_read_is_flagged():
    body = 'API.basic.!(path="#\\\\a.txt", line1=1, line2=-1);'
    assert len(find_unreturned_reads(body)) == 1


def test_defined_read_is_not_flagged():
    body = 'DEFINE r = API.basic.!(path="#\\\\a.txt", line1=1, line2=-1);'
    assert find_unreturned_reads(body) == []


def test_write_api_is_never_flagged():
    body = 'API.basic.+(path="#\\\\a.txt", text="hi");\nAPI.basic.--(path="#\\\\a.txt");'
    assert find_unreturned_reads(body) == []


def test_mixed_block_flags_only_unreturned_reads():
    body = (
        'API.basic.?(path="#\\\\a.txt", text="x");\n'
        'DEFINE r = API.basic.??(dir="#", text="y");\n'
        'API.extra.xl.!(path="#\\\\b.xlsx", name="S", range="A1:B2");\n'
        'API.basic.+(path="#\\\\a.txt", text="z");'
    )
    flagged = find_unreturned_reads(body)
    assert len(flagged) == 2
    assert "basic.?(" in flagged[0] and "xl.!(" in flagged[1]


def test_read_list_names_exist_as_registered_apis():
    """READ_APIS 的名稱都必須是真的已註冊 API，避免拼錯導致永遠不觸發。"""
    assert READ_APIS <= set(API_OVERLOADS)


def test_read_list_matches_prompt_guidance():
    """prompt 中列出的讀取類 API 與程式的 READ_APIS 必須一致。"""
    prompt = (ROOT / "prompt.txt").read_text(encoding="utf-8")
    line = next(l for l in prompt.splitlines() if "通常都需要回傳" in l)
    names = line.split(":", 1)[1].split("。", 1)[0]          # 冒號後、第一個句號前的清單
    listed = {x.strip().replace("API.", "", 1) for x in names.split("、") if x.strip()}
    assert listed == READ_APIS


def test_warning_message_mentions_each_statement_and_question():
    """取出 main.py 的警告函式（避免匯入 fastapi 等依賴）並檢查內容。"""
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    consts = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("UNRETURNED_HEADER", "UNRETURNED_TAIL"):
            consts[node.targets[0].id] = ast.literal_eval(node.value)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_unreturned_warning")
    ns = {"UNRETURNED_HEADER": consts["UNRETURNED_HEADER"], "UNRETURNED_TAIL": consts["UNRETURNED_TAIL"]}
    exec(compile(ast.Module([fn], []), "main_fn", "exec"), ns)
    msg = ns["build_unreturned_warning"](['API.basic.!(path="#\\\\a.txt")'])
    assert 'API.basic.!(path="#\\\\a.txt")' in msg
    assert "你確定你沒有要return嗎" in msg
