@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem PyInstaller로 단일 exe를 만든다. 결과물: dist\LuxMonitor.exe

if not exist ".venv\Scripts\python.exe" goto no_venv

echo [1/2] 단위 테스트를 실행합니다.
".venv\Scripts\python.exe" -m pytest -q
if errorlevel 1 goto tests_failed

echo.
echo [2/2] exe를 빌드합니다. 몇 분 걸릴 수 있습니다.
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name LuxMonitor ^
  --exclude-module tkinter ^
  --exclude-module pytest ^
  --exclude-module PySide6.QtNetwork ^
  --exclude-module PySide6.QtQml ^
  --exclude-module PySide6.QtQuick ^
  main.py
if errorlevel 1 goto build_failed

echo.
echo 빌드가 끝났습니다: %CD%\dist\LuxMonitor.exe
echo   장비 없이 시험 실행: dist\LuxMonitor.exe --simulate
exit /b 0

:no_venv
echo 가상환경이 없습니다. 먼저 setup.bat을 실행하세요.
exit /b 1

:tests_failed
echo.
echo [오류] 단위 테스트가 실패해 빌드를 중단했습니다.
exit /b 1

:build_failed
echo.
echo [오류] exe 빌드에 실패했습니다. 위 메시지를 확인하세요.
exit /b 1
