# 舊版測試（已排除於 pytest 收集之外）

以下測試對應的是舊版設計，目前程式已不存在對應的名稱或行為，因此不再執行：

- `test_api.py`：舊版 JSON 風格 API（file.read、shell.run、batch 等），現行 API 為 `API.basic.*` / `API.extra.*`。
- `test_parse.py`：舊版 JSONC 輸出解析，現行為 `// API` / `// RESPONSE` 區塊格式。
- `test_login.py`：依賴 `ds_login` 模組，現行登入流程在 main.py 中。
- `test_main.py`：端到端劇本使用舊版 JSON 回覆格式（`jsonc` / `status`），現行協議為 `// API` / `// RESPONSE` 區塊；當前協議的端到端測試見 `tests/test_main_flow.py`。
- `test_project_env.py`：每個專案一份 .env 的設計；現行 .env 固定於程式目錄。

如需恢復，請依現行 API 改寫後再移回 `tests/`。
