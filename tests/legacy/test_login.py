"""ds_login 測試：使用假的瀏覽器驅動，不會真的開啟 Chrome。"""
import sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ds_login
from ds_login import LoginError, clean_token, login_and_save, write_env_value

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

TOKEN = "abcdefghijklmnopqrstuvwxyz0123456789"

class FakeDriver:
    """模擬 localStorage：前 N 次讀取沒有 token，之後才出現（代表用戶完成登入）。"""
    def __init__(self, token_after=2, token=TOKEN, storage=None, closed=False):
        self.calls = []
        self.reads = 0
        self.token_after = token_after
        self.token = token
        self.storage = storage if storage is not None else {}
        self.quit_called = False
        self.closed = closed
        self.url = ""
    def get(self, url):
        self.calls.append(("get", url))
    def execute_script(self, script, *args):
        if "removeItem" in script:
            self.calls.append(("remove", args[0]))
            self.storage.pop(args[0], None)
            return None
        if "Object.keys" in script:
            return list(self.storage.keys())
        if "getItem" in script:
            if self.closed:
                raise RuntimeError("no such window")
            self.reads += 1
            if self.reads >= self.token_after and self.token:
                return self.storage.get(args[0]) or self.token_json()
            return ""
        raise AssertionError("未預期的腳本：" + script)
    def token_json(self):
        return '{"value":"%s","__version":"0"}' % self.token
    def quit(self):
        self.quit_called = True

def factory(driver):
    return lambda: driver

ENV_DIR = Path(tempfile.mkdtemp(prefix="login_env_"))

# 1. 清掉舊 token、等待登入、讀取 JSON 格式、寫入 .env
env = ENV_DIR / "a.env"
env.write_text('GROQ_X="keep"\n# comment\nDEEPSEEK_TOKEN="old"\nMAIL_USER=me\n', encoding="utf-8")
d = FakeDriver(token_after=3, storage={"userToken": "stale-old-token-value-1234567890"})
msgs = []
got = login_and_save(env, on_status=msgs.append, timeout=5, driver_factory=factory(d))
check("回傳正確 token（JSON 內的 value）", got == TOKEN, got)
check("先清掉舊的 userToken", ("remove", "userToken") in d.calls)
check("有開啟登入頁", ("get", ds_login.SIGN_IN_URL) in d.calls)
check("有顯示登入提示", msgs and "登入" in msgs[0])
check("瀏覽器一定會關閉", d.quit_called)
text = env.read_text(encoding="utf-8")
check("token 寫入 .env", f'DEEPSEEK_TOKEN="{TOKEN}"' in text)
check("保留其他設定行", 'GROQ_X="keep"' in text and "MAIL_USER=me" in text and "# comment" in text)
check("重複的舊 DEEPSEEK_TOKEN 行已移除", text.count("DEEPSEEK_TOKEN") == 1 and '"old"' not in text)

# 2. .env 不存在時自動建立
env2 = ENV_DIR / "new.env"
d2 = FakeDriver(token_after=1)
login_and_save(env2, timeout=5, driver_factory=factory(d2))
check("沒有 .env 時自動建立", env2.exists() and f'DEEPSEEK_TOKEN="{TOKEN}"' in env2.read_text(encoding="utf-8"))

# 3. 逾時
env3 = ENV_DIR / "t.env"
d3 = FakeDriver(token_after=10**9)
try:
    login_and_save(env3, timeout=0.3, driver_factory=factory(d3))
    check("逾時會丟 LoginError", False)
except LoginError as e:
    check("逾時會丟 LoginError 並提示", "逾時" in str(e), str(e))
check("逾時後 .env 不被修改", not env3.exists())
check("逾時後瀏覽器仍會關閉", d3.quit_called)

# 4. 用戶關掉瀏覽器
d4 = FakeDriver(closed=True)
try:
    login_and_save(ENV_DIR / "c.env", timeout=5, driver_factory=factory(d4))
    check("瀏覽器關閉會丟 LoginError", False)
except LoginError as e:
    check("瀏覽器關閉會丟 LoginError", "瀏覽器已關閉" in str(e))

# 5. 逾時訊息只列出含 token 字樣的鍵名（不含值）
d5 = FakeDriver(token_after=10**9, storage={"someToken": "secretvalue-should-not-appear-in-message", "theme": "dark"})
try:
    login_and_save(ENV_DIR / "k.env", timeout=0.2, driver_factory=factory(d5))
except LoginError as e:
    check("逾時訊息含 token 鍵名", "someToken" in str(e))
    check("逾時訊息不含 token 值", "secretvalue" not in str(e))

# 6. clean_token 三種格式
check("clean_token 純文字", clean_token("  abc  ") == "abc")
check("clean_token JSON", clean_token('{"value":"abc","__version":"0"}') == "abc")
check("clean_token Bearer", clean_token("Bearer abc") == "abc")

# 7. 無效 token（含空白或太短）不寫入
d7 = FakeDriver(token_after=1, token="short")
try:
    login_and_save(ENV_DIR / "s.env", timeout=0.3, driver_factory=factory(d7))
    check("太短的 token 不被接受", False)
except LoginError:
    check("太短的 token 不被接受", not (ENV_DIR / "s.env").exists())

# 7b. 含非英文字元的 token 不被接受
d7b = FakeDriver(token_after=1, token="令牌令牌令牌令牌令牌令牌令牌令牌")
try:
    login_and_save(ENV_DIR / "u.env", timeout=0.3, driver_factory=factory(d7b))
    check("非英文 token 不被接受", False)
except LoginError:
    check("非英文 token 不被接受", not (ENV_DIR / "u.env").exists())

# 8. write_env_value 單獨測試
e8 = ENV_DIR / "w.env"
write_env_value(e8, "A", "1")
write_env_value(e8, "A", "2")
check("write_env_value 更新而不重複", e8.read_text(encoding="utf-8").count("A=") == 1 and 'A="2"' in e8.read_text(encoding="utf-8"))

# 9. 防自動化偵測設定（用假的 selenium 模組，不需要真的安裝）
import types
class FakeOptions:
    def __init__(self):
        self.args, self.exp = [], {}
    def add_argument(self, a):
        self.args.append(a)
    def add_experimental_option(self, k, v):
        self.exp[k] = v
class FakeChromeDriver:
    def __init__(self, options):
        self.options, self.cdp = options, []
    def execute_cdp_cmd(self, cmd, params):
        self.cdp.append((cmd, params))
class FailingDriver:
    def __init__(self, options):
        raise RuntimeError("chromedriver not found")
fake_wd = types.SimpleNamespace(Chrome=FailingDriver, ChromeOptions=FakeOptions,
                                Edge=FakeChromeDriver, EdgeOptions=FakeOptions)
fake_selenium = types.ModuleType("selenium"); fake_selenium.webdriver = fake_wd
saved = {k: sys.modules.get(k) for k in ("selenium", "selenium.webdriver")}
sys.modules["selenium"], sys.modules["selenium.webdriver"] = fake_selenium, fake_wd
try:
    drv = ds_login._make_driver()
    opts = drv.options
    check("Chrome 失敗時改用 Edge", isinstance(drv, FakeChromeDriver))
    check("移除 enable-automation 開關", opts.exp.get("excludeSwitches") == ["enable-automation"])
    check("關閉自動化擴充功能", opts.exp.get("useAutomationExtension") is False)
    check("加上 AutomationControlled 參數", "--disable-blink-features=AutomationControlled" in opts.args)
    check("不使用 headless", not any("headless" in a for a in opts.args))
    check("套用 navigator.webdriver 隱藏", any(c == "Page.addScriptToEvaluateOnNewDocument" and "webdriver" in p["source"] for c, p in drv.cdp))
    fake_wd.Edge = FailingDriver
    try:
        ds_login._make_driver()
        check("兩種瀏覽器都失敗會丟 LoginError", False)
    except LoginError as e:
        check("兩種瀏覽器都失敗會丟 LoginError", "Chrome" in str(e) and "Edge" in str(e))
finally:
    for k, v in saved.items():
        if v is None: sys.modules.pop(k, None)
        else: sys.modules[k] = v

print(f"\n登入模組測試：{ok} 通過，{fail} 失敗")
sys.exit(1 if fail else 0)
