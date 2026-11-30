@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Ambiente virtual nao encontrado.
    echo Execute INSTALAR.bat primeiro.
    exit /b 1
)

echo ============================================================
echo   SNAPSHOT DIARIO - PAINEL DE PRODUCAO PROMETAL
echo ============================================================
echo.

".venv\Scripts\python.exe" snapshot_diario.py

echo.
echo Snapshot finalizado. Veja snapshot_diario.log para detalhes.
