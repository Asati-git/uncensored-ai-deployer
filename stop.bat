@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
call "%~dp0_python.bat" || (pause & exit /b 1)
echo Zakaz Clore budet otmenen: server osvoboditsya, skachannaya model udalitsya. Ctrl+C dlya otmeny.
pause
%PY% stop.py %*
pause
