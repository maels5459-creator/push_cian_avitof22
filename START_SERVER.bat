@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PLAYWRIGHT_BROWSERS_PATH=%~dp0ms-playwright
if not exist ".env" copy ".env.example" ".env" >nul
echo ============================================
echo  Cottage AI - сервер
echo  Панель: http://127.0.0.1:8000
echo  Это окно не закрывай. Остановить: Ctrl+C
echo ============================================
echo.
".\python\python.exe" server.py
echo.
echo === Сервер остановился. Ошибка выше. ===
pause
