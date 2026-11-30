@echo off
setlocal enabledelayedexpansion

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
cd /d "%ROOT_DIR%"

set "USE_DEMO=0"
set "FORCE_FETCH=0"
set "NO_FETCH=0"
set "APP_ARGS="

:parse_args
if "%~1"=="" goto after_args
if /I "%~1"=="--demo" (
    set "USE_DEMO=1"
    shift
    goto parse_args
)
if /I "%~1"=="--fetch-models" (
    set "FORCE_FETCH=1"
    shift
    goto parse_args
)
if /I "%~1"=="--no-fetch" (
    set "NO_FETCH=1"
    shift
    goto parse_args
)
if /I "%~1"=="--help" goto show_help
if /I "%~1"=="-h" goto show_help
set "APP_ARGS=%APP_ARGS% "%~1""
shift
goto parse_args

:show_help
echo Medical Imaging Workstation (MUI) one-step launcher
echo.
echo Usage:
echo   start.bat [launcher options] [main.py options]
echo.
echo Launcher options:
echo   --demo           Generate synthetic CT phantom DICOM into .\demo_dicom if absent and load it
echo   --fetch-models   Check / download external ONNX weights from GitHub Releases before launch
echo   --no-fetch       Skip automatic download check when models\organs.onnx.data is absent
echo   -h, --help       Show this help message and exit
exit /b 0

:after_args
set "PY="
if defined MUI_PYTHON (
    "%MUI_PYTHON%" -c "import sys, PySide6, pydicom, numpy, scipy, skimage, onnxruntime, SimpleITK; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if !errorlevel! equ 0 set "PY=%MUI_PYTHON%"
)

if not defined PY (
    where python >nul 2>&1
    if !errorlevel! equ 0 (
        python -c "import sys, PySide6, pydicom, numpy, scipy, skimage, onnxruntime, SimpleITK; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if !errorlevel! equ 0 set "PY=python"
    )
)

set "VENV_PY=%ROOT_DIR%\.venv\Scripts\python.exe"
if not defined PY (
    if exist "%VENV_PY%" (
        "%VENV_PY%" -c "import sys, PySide6, pydicom, numpy, scipy, skimage, onnxruntime, SimpleITK; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if !errorlevel! equ 0 set "PY=%VENV_PY%"
    )
)

if not defined PY (
    set "BASE_PY="
    where py >nul 2>&1
    if !errorlevel! equ 0 (
        py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
        if !errorlevel! equ 0 set "BASE_PY=py -3"
    )
    if not defined BASE_PY (
        where python >nul 2>&1
        if !errorlevel! equ 0 (
            python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
            if !errorlevel! equ 0 set "BASE_PY=python"
        )
    )
    if not defined BASE_PY (
        echo [ERROR] Python ^>= 3.10 is required. Install Python 3.10+ or activate conda env 'dicom_gui'.
        exit /b 1
    )
    if not exist "%VENV_PY%" (
        echo [SETUP] Creating virtual environment in "%ROOT_DIR%\.venv" ...
        !BASE_PY! -m venv "%ROOT_DIR%\.venv"
        if !errorlevel! neq 0 exit /b 1
    )
    echo [SETUP] Installing workstation dependencies from requirements.txt ...
    "%VENV_PY%" -m pip install --upgrade pip
    "%VENV_PY%" -m pip install -r "%ROOT_DIR%\requirements.txt"
    if !errorlevel! neq 0 exit /b 1
    set "PY=%VENV_PY%"
)

if "%FORCE_FETCH%"=="1" (
    "%PY%" "%ROOT_DIR%\tools\fetch_models.py"
    if !errorlevel! neq 0 echo [WARN] Some model weights could not be downloaded; continuing with available features.
) else if "%NO_FETCH%"=="0" (
    if not exist "%ROOT_DIR%\models\organs.onnx.data" (
        echo [INFO] models\organs.onnx.data not found; attempting download from GitHub Releases ...
        "%PY%" "%ROOT_DIR%\tools\fetch_models.py" --only organs
        if !errorlevel! neq 0 echo [WARN] Could not fetch organs.onnx.data; AI organ segmentation will use classical fallback.
    )
)

if "%USE_DEMO%"=="1" (
    set "DEMO_DIR=%ROOT_DIR%\demo_dicom"
    if not exist "!DEMO_DIR!\*.dcm" (
        echo [DEMO] Generating synthetic CT DICOM phantom in "!DEMO_DIR!" ...
        "%PY%" "%ROOT_DIR%\tools\generate_demo_dicom.py" --output "!DEMO_DIR!"
        if !errorlevel! neq 0 exit /b 1
    )
    set "APP_ARGS=%APP_ARGS% --data "!DEMO_DIR!""
)

"%PY%" "%ROOT_DIR%\main.py" %APP_ARGS%
exit /b %errorlevel%
