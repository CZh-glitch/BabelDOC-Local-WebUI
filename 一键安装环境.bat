@echo off
setlocal
chcp 65001 >nul 2>&1
title BabelDOC Local WebUI - Environment Setup
cd /d "%~dp0"

set "PATH=%USERPROFILE%\.local\bin;%PATH%"

where uv >nul 2>nul
if errorlevel 1 (
    echo [ERROR] uv not found. Install uv first via PowerShell:
    echo   winget install -e --id astral-sh.uv
    echo Then reopen and run this script again.
    pause
    exit /b 1
)

echo [1/3] Installing BabelDOC (Python 3.12)...
uv tool install --python 3.12 BabelDOC
if errorlevel 1 (
    echo [INFO] Retrying BabelDOC installation via Tsinghua PyPI mirror...
    uv tool install --python 3.12 --default-index https://pypi.tuna.tsinghua.edu.cn/simple BabelDOC
)

echo.
echo [2/3] Installing OCRmyPDF (optional, for image-only scanned PDFs)...
uv tool install --python 3.12 ocrmypdf
if errorlevel 1 (
    echo [INFO] Retrying OCRmyPDF installation via Tsinghua PyPI mirror...
    uv tool install --python 3.12 --default-index https://pypi.tuna.tsinghua.edu.cn/simple ocrmypdf
)

echo.
echo [3/3] Checking Tesseract-OCR...
set "HAS_TESS=0"
where tesseract >nul 2>nul && set "HAS_TESS=1"
if exist "C:\Program Files\Tesseract-OCR\tesseract.exe" set "HAS_TESS=1"
if exist "%LOCALAPPDATA%\Programs\Tesseract-OCR\Library\bin\tesseract.exe" set "HAS_TESS=1"
if "%HAS_TESS%"=="1" (
    echo [OK] Tesseract-OCR detected.
) else (
    echo [NOTE] Tesseract-OCR not found.
    echo Digital PDFs and text-layer scans work right away.
    echo For pure-image scanned PDFs, install Tesseract-OCR:
    echo   winget install -e --id UB-Mannheim.TesseractOCR
)

echo.
echo Setup finished! Double-click the launcher .bat file in this folder to start.
pause
endlocal
