@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem 가상환경의 Python으로 프로그램을 실행한다.
rem   run.bat              조도계를 연결해 실행
rem   run.bat --simulate   장비 없이 가상 프레임으로 실행

if not exist ".venv\Scripts\python.exe" goto no_venv

".venv\Scripts\python.exe" -m luxmon %*
if errorlevel 1 goto failed
exit /b 0

:no_venv
echo 가상환경이 없습니다. 먼저 setup.bat을 실행하세요.
pause
exit /b 1

:failed
echo.
echo 프로그램이 오류로 끝났습니다. 위 메시지를 확인하세요.
pause
exit /b 1
