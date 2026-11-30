@echo off
setlocal
cd /d "%~dp0"

echo ============================================================
echo   PAINEL WEB DE PRODUCAO - PROMETAL V2
echo ============================================================
echo.

where py >nul 2>nul
if errorlevel 1 (
    echo ERRO: Python nao foi encontrado.
    echo Instale Python 3.11 ou superior e marque "Add Python to PATH".
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Criando ambiente virtual...
    py -m venv .venv
    if errorlevel 1 (
        echo ERRO ao criar o ambiente virtual.
        pause
        exit /b 1
    )
)

echo Verificando Python...
".venv\Scripts\python.exe" --version

echo.
echo Nenhum pacote externo e necessario.
echo.
echo IMPORTANTE:
echo Se voce ja possui um config.json funcionando da V1,
echo NAO substitua o seu config.json pelos caminhos de exemplo.
echo Mantenha o seu config.json com os caminhos reais do PCP.
echo.
echo Instalacao concluida.
pause
