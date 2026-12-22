@echo off
chcp 65001 >nul
echo 正在恢复显示 Windows 真实桌面图标...
python main.py --restore
pause
