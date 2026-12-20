@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 B站字幕提取与 AI 总结助手...
python app.py
pause
