@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
call "%~dp0_python.bat" || (pause & exit /b 1)
echo [deploy] Arenda GPU na Clore.ai i razvertyvanie modeli.
echo Bez flagov stavitsya preset po umolchaniyu iz UI (ui.bat, vkladka "Model"), inache MODEL_REPO iz .env
echo Flagi: --model owner/name  --ctx 65536  --max-price 0.5 (USD/chas)  --order-type spot  --dry-run  --force  --no-preset
%PY% deploy.py %*
echo.
echo Exit code: %ERRORLEVEL%
pause
