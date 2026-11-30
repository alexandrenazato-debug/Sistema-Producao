@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Ambiente virtual nao encontrado.
    echo Execute INSTALAR.bat primeiro.
    pause
    exit /b 1
)

echo ============================================================
echo   PAINEL WEB DE PRODUCAO - PROMETAL V2
echo ============================================================
echo.
echo Abrindo servidor na porta 8088...
echo Nao feche esta janela enquanto o painel estiver em uso.
echo.
".venv\Scripts\python.exe" app.py
echo.
echo Servidor encerrado.
pause
