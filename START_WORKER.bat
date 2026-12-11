@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PLAYWRIGHT_BROWSERS_PATH=%~dp0ms-playwright
set SITE=%1
if "%SITE%"=="" set /p SITE=Площадка (avito / cian / whatsapp / max): 
echo Запускаю робота: %SITE%
echo При первом запуске войди в аккаунт в открывшемся окне браузера.
".\python\python.exe" worker.py %SITE%
echo.
echo === Робот остановился. Ошибка выше (или в worker_%SITE%.log) ===
pause
