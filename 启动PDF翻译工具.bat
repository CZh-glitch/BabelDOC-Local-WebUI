@echo off
setlocal
chcp 65001 >nul 2>&1
title BabelDOC Local WebUI
cd /d "%~dp0"

set "PYTHONUTF8=1"
set "PATH=%USERPROFILE%\.local\bin;%LOCALAPPDATA%\Programs\Tesseract-OCR\Library\bin;C:\Program Files\Tesseract-OCR;%PATH%"
if exist "%LOCALAPPDATA%\Programs\Tesseract-OCR\share\tessdata\eng.traineddata" (
    set "TESSDATA_PREFIX=%LOCALAPPDATA%\Programs\Tesseract-OCR\share\tessdata"
)

set "PY_EXE="
if exist "%APPDATA%\uv\tools\babeldoc\Scripts\python.exe" (
    set "PY_EXE=%APPDATA%\uv\tools\babeldoc\Scripts\python.exe"
)
if not defined PY_EXE (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PY_EXE set "PY_EXE=%%I"
    )
)
if not defined PY_EXE (
    for /f "delims=" %%I in ('where py 2^>nul') do (
        if not defined PY_EXE set "PY_EXE=%%I"
    )
)

if not defined PY_EXE (
    echo [ERROR] Python not found. Please run setup script or install Python 3.10+ and uv.
    pause
    exit /b 1
)

echo Starting BabelDOC Local WebUI...
"%PY_EXE%" "%~dp0babeldoc_app\server.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Server exited with code %RC%.
    pause
)
endlocal
