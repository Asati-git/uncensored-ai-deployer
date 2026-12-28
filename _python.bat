@echo off
rem Ishchet rabochiy Python 3.9+ i kladet komandu v PY. Zovetsya iz ui.bat, deploy.bat, stop.bat.
rem Nalichiya "python" v PATH malo: v Windows eto mozhet byt zaglushka Microsoft Store,
rem kotoraya nichego ne zapuskaet. Poetomu kazhdogo kandidata proveryaem zapuskom.
set "PY="
for %%C in ("python" "py -3" "python3") do if not defined PY call :try %%~C
rem Python ustanovlen, no bez galochki "Add to PATH"
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*" "%SystemDrive%\Python3*") do if not defined PY if exist "%%~D\python.exe" call :try "%%~D\python.exe"
if defined PY exit /b 0
echo.
echo [!] Ne nayden Python 3.9 ili novee - bez nego programma ne zapustitsya.
echo     1. Skachayte: https://www.python.org/downloads/
echo     2. V ustanovshchike vklyuchite galochku "Add python.exe to PATH".
echo     3. Zakroyte eto okno i zapustite fayl snova.
echo.
exit /b 1

:try
%* -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>nul
if %ERRORLEVEL% equ 0 set PY=%*
exit /b 0
