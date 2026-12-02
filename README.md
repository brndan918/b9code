# AI Agent（DeepSeek 網頁版）

本機網頁 AI 代理：在你選定的工作根目錄中，依 AI 輸出的 API 指令讀寫檔案、操作 Excel、執行 PowerShell 等。

## 取得 DEEPSEEK_TOKEN

1. 用瀏覽器登入 https://chat.deepseek.com。
2. 按 F12 打開開發者工具，切到 Console，輸入 `localStorage.getItem("userToken")` 並按 Enter。
3. 把顯示的字串（不含外層引號）貼到 `.env` 的 `DEEPSEEK_TOKEN=` 後面。

Token 等同登入憑證，請勿分享。過期後程式會提示重新取得。

## 初始啟動

1. 雙擊 `start.bat` 搭建環境，並進行初次啟動
2. 選擇專案資料夾後，下次就直接雙擊 `AI.lnk` 直接開啟
3. 建立 `.env` 檔案在專案資料夾下，並填入 deepseek token

網頁輸入框上方有兩個開關：「🧠 思考模式」決定是否先輸出推理過程再回答；「🌐 網頁搜尋」開啟後 AI 可搜尋網頁取得最新資訊，並顯示本次搜尋了幾個網頁。執行中會顯示已生成的字元數。

## 結構

- `main.py`：網頁、對話迴圈、DeepSeek 串流呼叫
- `api.py`：AI 可用的 API 與輸出解析、執行器
- `prompt.txt`：AI 規則；`{{ROOT_PATH}}` 會由程式替換成實際的工作根目錄
- `chat/`：DeepSeek 網頁版非官方客戶端（串流、思考/回答分離、PoW）
- `tests/`：離線測試（`py -m pytest tests`）

## 注意

- DeepSeek 網頁版為非官方內部 API，端點與 PoW 規則可能變動。
- 每則訊息都需要計算 PoW。安裝 numpy 後大約需要0.5秒；未安裝時退回純 Python，會明顯變慢。
- DeepSeek 限流（提示「發送過於頻繁」）時，程式會讓 AI 休息並自動重試，休息時間逐次增加，網頁會顯示倒數。
- 新對話的第一則訊息會附上 `prompt.txt` 規則，之後的回合沿用同一個 DeepSeek 會話。

## 權限設定

網頁工具列可切換權限（儲存於 `data\settings.json`）：

- 🛡️ 所有動作詢問：每個 API 執行前都要你確認。
- ⚠️ 危險動作詢問（預設）：AI 自行標註為危險（以 @ 標記）的動作，以及刪除、PowerShell、程序啟動 / 結束、寄信 / 下載等危險動作才詢問。
- ✅ 全部允許：所有 API 直接執行，不再詢問。

你拒絕某個操作時，AI 會收到被拒絕的請求清單，以及因此未執行的語句，不會自行重試。
