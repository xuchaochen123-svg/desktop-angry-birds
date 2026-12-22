@echo off
chcp 65001 >nul
echo 正在将【桌面愤怒小鸟】打包为单文件 EXE...

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+。
    pause
    exit /b 1
)

python -m pip install PyQt6 pyinstaller
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络连接。
    pause
    exit /b 1
)

python -m PyInstaller --noconfirm --onefile --windowed --name DesktopAngryBirds desktop_bird.py
if errorlevel 1 (
    echo [错误] 打包失败。
    pause
    exit /b 1
)

echo.
echo ✅ 打包完成！可执行文件位于 dist\DesktopAngryBirds.exe
pause
