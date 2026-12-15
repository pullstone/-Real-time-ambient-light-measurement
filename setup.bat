@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo  LX-1148SD 조도 모니터 - 설치
echo  Python 확인, 가상환경 생성, 패키지 설치를 차례로 수행합니다.
echo ============================================================
echo.

rem ---------------------------------------------------------------
rem 1. Python 3.11 이상 찾기
rem    Microsoft Store 연결용 가짜 python.exe는 아래 검사에서 걸러진다.
rem ---------------------------------------------------------------
set "PY="
call :try_python py -3.12
call :try_python "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
call :try_python py -3.13
call :try_python "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
call :try_python py -3.11
call :try_python "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
call :try_python py -3
call :try_python python
if defined PY goto have_python

echo [1/3] Python 3.11 이상을 찾지 못했습니다.
echo       winget으로 Python 3.12를 현재 사용자 범위에 설치합니다. 관리자 권한은 쓰지 않습니다.
echo.
where winget >nul 2>nul
if errorlevel 1 goto manual_install
winget install -e --id Python.Python.3.12 --scope user --source winget
call :try_python "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
call :try_python py -3.12
if not defined PY goto manual_install

:have_python
echo [1/3] Python 확인: %PY%
%PY% --version
echo.

rem ---------------------------------------------------------------
rem 2. 가상환경 (.venv) - 모든 패키지는 이 안에만 설치한다.
rem ---------------------------------------------------------------
if exist ".venv\Scripts\python.exe" goto check_venv
echo [2/3] 가상환경을 만듭니다: %CD%\.venv
%PY% -m venv .venv
if errorlevel 1 goto venv_failed
goto install_packages

:check_venv
".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 goto venv_broken
echo [2/3] 기존 가상환경을 사용합니다: %CD%\.venv

:install_packages
echo.
echo [3/3] 패키지를 설치합니다. 처음에는 몇 분 걸릴 수 있습니다.
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto pip_failed
".venv\Scripts\python.exe" -m pip install -r requirements-dev.txt
if errorlevel 1 goto pip_failed

echo.
echo ============================================================
echo  설치가 끝났습니다.
echo    장비 없이 시험 실행:  .\run.bat --simulate
echo    조도계를 연결해 실행: .\run.bat
echo ============================================================
set "RESULT=0"
goto finish

:manual_install
echo.
echo [오류] Python을 자동으로 설치하지 못했습니다. 직접 설치해 주세요.
echo   1. https://www.python.org/downloads/windows/ 에서
echo      Python 3.12 "Windows installer (64-bit)"를 받습니다.
echo   2. 설치 첫 화면에서 "Add python.exe to PATH"에 체크하고
echo      "Install Now"를 누릅니다. 관리자 권한은 필요 없습니다.
echo   3. 설치가 끝나면 이 setup.bat을 다시 실행합니다.
set "RESULT=1"
goto finish

:venv_failed
echo.
echo [오류] 가상환경을 만들지 못했습니다. 위 메시지를 확인하세요.
set "RESULT=1"
goto finish

:venv_broken
echo.
echo [오류] 기존 .venv 폴더의 Python이 실행되지 않거나 3.11보다 낮습니다.
echo        .venv 폴더를 지운 뒤 setup.bat을 다시 실행하세요.
set "RESULT=1"
goto finish

:pip_failed
echo.
echo [오류] 패키지 설치에 실패했습니다. 위 오류 내용을 확인하세요.
echo        사내망에서 인증서 또는 프록시 오류가 난 경우, 보안 검증을 끄는
echo        옵션은 쓰지 말고 전산 담당자에게 프록시 주소나 사내 인증서 설정을
echo        문의하세요. 해결한 뒤 setup.bat을 다시 실행하면 이어서 설치합니다.
set "RESULT=1"
goto finish

:finish
echo.
if /i not "%~1"=="--no-pause" pause
exit /b %RESULT%

rem ---------------------------------------------------------------
rem 인자로 받은 명령이 Python 3.11 이상이면 PY에 저장한다.
rem ---------------------------------------------------------------
:try_python
if defined PY exit /b 0
%* -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
set "PY=%*"
exit /b 0
