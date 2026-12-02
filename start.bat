@echo off
chcp 65001 > nul

cd /d %~dp0

:: 1. 檢查是否存在虛擬環境資料夾 (這裡以 venv 為例)
if not exist venv (
    echo 正在建立虛擬環境...
    python -m venv venv
)

:: 2. 啟用虛擬環境
call venv\Scripts\activate.bat

:: 3. 升級 pip 並安裝 requirements.txt
echo 正在安裝依賴套件...
echo.
python -m pip install --upgrade pip
pip install -r requirements.txt

echo.
echo ========================================
echo 虛擬環境已建立並安裝完成！
echo ========================================
pause

cls
venv\Scripts\python.exe main.py
