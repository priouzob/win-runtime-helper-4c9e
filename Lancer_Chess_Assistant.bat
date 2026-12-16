@echo off
setlocal
cd /d "%~dp0"

set "PY_EXE="
set "PYW_EXE="

for %%P in (python.exe) do (
    if not "%%~$PATH:P"=="" set "PY_EXE=%%~$PATH:P"
)
for %%P in (pythonw.exe) do (
    if not "%%~$PATH:P"=="" set "PYW_EXE=%%~$PATH:P"
)

if "%PY_EXE%"=="" if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY_EXE=%LocalAppData%\Programs\Python\Python312\python.exe"
if "%PYW_EXE%"=="" if exist "%LocalAppData%\Programs\Python\Python312\pythonw.exe" set "PYW_EXE=%LocalAppData%\Programs\Python\Python312\pythonw.exe"
if "%PY_EXE%"=="" if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PY_EXE=%LocalAppData%\Programs\Python\Python311\python.exe"
if "%PYW_EXE%"=="" if exist "%LocalAppData%\Programs\Python\Python311\pythonw.exe" set "PYW_EXE=%LocalAppData%\Programs\Python\Python311\pythonw.exe"

if "%PY_EXE%"=="" (
    where py >nul 2>nul && set "PY_EXE=py"
)

if "%PY_EXE%"=="" (
    echo [ERREUR] Python 3 introuvable. Installe Python 3.11+ depuis https://www.python.org/downloads/
    pause
    exit /b 1
)

"%PY_EXE%" -c "import PySide6, chess, psutil, requests, websockets, win32com" >nul 2>nul
if errorlevel 1 (
    echo Installation des dependances Python en cours...
    "%PY_EXE%" -m pip install --upgrade pip
    "%PY_EXE%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [ERREUR] Echec de l'installation des dependances.
        pause
        exit /b 1
    )
)

if not "%PYW_EXE%"=="" (
    start "" "%PYW_EXE%" "%~dp0app.py" --child
) else (
    start "" "%PY_EXE%" "%~dp0app.py" --child
)
exit /b 0
