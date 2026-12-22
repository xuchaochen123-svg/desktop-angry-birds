@echo off
chcp 65001 >nul
echo 正在启动【桌面愤怒小鸟】...

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 "Add Python to PATH"。
    pause
    exit /b 1
)

python -c "import PyQt6" >nul 2>nul
if errorlevel 1 (
    echo 首次运行，正在安装 PyQt6...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] PyQt6 安装失败，请检查网络连接。
        pause
        exit /b 1
    )
)

python main.py
if errorlevel 1 (
    echo 检测到异常退出，正在尝试恢复桌面图标显示...
    python main.py --restore
    pause
)
