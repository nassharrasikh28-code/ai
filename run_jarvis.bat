@echo off
setlocal EnableExtensions
chcp 65001 >nul

REM ============================================================================
REM A.R.S.Y. (Arsyadiano Responsive System) - Windows Portable SSD Launcher
REM Deteksi path SSD dinamis menggunakan %~dp0 agar tetap jalan meski huruf
REM drive SSD berubah (misal D:\ -> E:\ -> F:\).
REM ============================================================================

set "APP_ROOT=%~dp0"
set "OLLAMA_MODELS=%~dp0models"
set "PYTHONUTF8=1"

pushd "%APP_ROOT%" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Gagal masuk ke direktori portable: "%APP_ROOT%"
    pause
    exit /b 1
)

echo ============================================================================
echo  A.R.S.Y. - Arsyadiano Responsive System (Phase 1 Portable SSD)
echo ============================================================================
echo  Root SSD      : %APP_ROOT%
echo  OLLAMA_MODELS : %OLLAMA_MODELS%
echo ============================================================================

REM Pastikan folder runtime lokal ada
if not exist "%APP_ROOT%models" mkdir "%APP_ROOT%models"
if not exist "%APP_ROOT%memory" mkdir "%APP_ROOT%memory"
if not exist "%APP_ROOT%memory\backups" mkdir "%APP_ROOT%memory\backups"
if not exist "%APP_ROOT%logs" mkdir "%APP_ROOT%logs"

REM 1. Deteksi Python (prioritaskan .venv portable di SSD, lalu python, lalu py -3)
set "PYTHON_CMD="
if exist "%APP_ROOT%.venv\Scripts\python.exe" (
    set "PYTHON_CMD="%APP_ROOT%.venv\Scripts\python.exe""
) else (
    where python >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON_CMD=python"
    ) else (
        where py >nul 2>&1
        if not errorlevel 1 (
            set "PYTHON_CMD=py -3"
        )
    )
)

if not defined PYTHON_CMD (
    echo [ERROR] Python 3 tidak ditemukan di .venv maupun PATH sistem.
    echo         Instal Python 3.10+ atau buat virtual environment:
    echo         python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    popd
    pause
    exit /b 1
)

echo [OK] Python terdeteksi: %PYTHON_CMD%

REM 2. Cek ketersediaan Ollama (tidak memblokir dry-run jika belum terpasang/aktif)
where ollama >nul 2>&1
if errorlevel 1 (
    echo [PERINGATAN] Ollama tidak ditemukan di PATH.
    echo              A.R.S.Y. tetap akan berjalan dalam mode OFFLINE / DRY-RUN.
    echo              Instal Ollama dari https://ollama.com untuk mengaktifkan inferensi lokal.
) else (
    echo [OK] Ollama terdeteksi di sistem.
    echo [INFO] Pastikan server Ollama aktif menggunakan folder model SSD ini:
    echo        set OLLAMA_MODELS=%OLLAMA_MODELS% ^&^& ollama serve
)

echo.
echo Menjalankan A.R.S.Y. CLI...
echo.

%PYTHON_CMD% "%APP_ROOT%app\main.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

popd
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [INFO] A.R.S.Y. berhenti dengan kode keluar: %EXIT_CODE%
    pause
)
exit /b %EXIT_CODE%
