"""
SNAPSHOT DIÁRIO DO PAINEL DE PRODUÇÃO
============================================================

Este script lê os dados de cada máquina (cada aba, de cada planilha
configurada em config.json) e salva uma cópia em CSV, do jeito que
estavam ANTES da atualização das 7h.

Não altera em nada os arquivos .xlsm originais — apenas lê e grava
uma cópia num arquivo novo.

Uso recomendado: agendar para rodar todos os dias às 06:00,
usando o Agendador de Tarefas do Windows (veja o passo a passo
no final deste arquivo ou no README.md).
"""

import csv
import time
import traceback
from datetime import datetime
from pathlib import Path

from app import CONFIG, HEADERS, parse_xlsm_sheet, production_24h

# ============================================================
# PASTA DE DESTINO DOS SNAPSHOTS
# ============================================================
# Dentro dela, o script cria uma subpasta por dia (AAAA-MM-DD),
# e dentro de cada dia, uma subpasta por grupo (Leve, Pesada, etc).

DESTINO_BASE = Path(
    r"\\192.168.0.248\dados\PUBLICO\PCP\1- PROGRAMAÇÃO GERAL FÁBRICA"
    r"\1 - ESTAMPARIA - PESADA - AUTO - LEVE\Produção"
)

BASE = Path(__file__).resolve().parent
LOG_FILE = BASE / "snapshot_diario.log"

# Quantas vezes tentar de novo se o arquivo estiver sendo usado
# no momento da leitura (ex.: alguém com o Excel aberto).
TENTATIVAS = 3
ESPERA_SEGUNDOS = 5


def log(mensagem):
    linha = f"[{datetime.now().strftime('%d/%m/%Y %H:%M:%S')}] {mensagem}"
    print(linha)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(linha + "\n")
    except Exception:
        # Se nem o log conseguir gravar, não deve derrubar o script.
        pass


def ler_com_retentativa(arquivo, aba):
    ultimo_erro = None
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            return parse_xlsm_sheet(arquivo, aba)
        except Exception as exc:
            ultimo_erro = exc
            if tentativa < TENTATIVAS:
                time.sleep(ESPERA_SEGUNDOS)
    raise ultimo_erro


def salvar_snapshot_maquina(grupo_nome, arquivo, maquina, pasta_destino):
    dados = ler_com_retentativa(arquivo, maquina)

    pasta_destino.mkdir(parents=True, exist_ok=True)
    caminho_saida = pasta_destino / f"{maquina}.csv"

    # Um snapshot nunca deve ser sobrescrito. Se o processo for executado
    # novamente no mesmo dia, preservamos a fotografia original das 06h.
    if caminho_saida.exists():
        log(f"IGNORA - {grupo_nome} / {maquina}: snapshot já existe ({caminho_saida})")
        return

    # utf-8-sig + ; como separador para o Excel em português
    # abrir corretamente, já com os acentos certos e as colunas
    # separadas (o Excel pt-BR usa vírgula como separador decimal,
    # por isso não pode usar vírgula como separador de coluna).
    with open(caminho_saida, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")

        writer.writerow([f"Grupo: {grupo_nome}"])
        writer.writerow([f"Máquina: {dados.get('machine', maquina)}"])
        writer.writerow([f"Arquivo de origem: {dados.get('source_file', '')}"])
        writer.writerow(
            [f"Última atualização na planilha: {dados.get('last_update') or 'não informado'}"]
        )
        writer.writerow(
            [f"Snapshot gerado em: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"]
        )
        writer.writerow([])

        # Guarda também a cor usada na tela de produção para que a fotografia
        # das 06h possa reproduzir exatamente a identificação visual da planilha.
        # A fotografia das 06h também guarda a Produção 24h calculada
        # com os dados daquele instante. Isso torna o valor realmente
        # independente de alterações posteriores na planilha atual.
        snapshot_headers = HEADERS + ["PRODUÇÃO 24H", "__COR"]
        writer.writerow(snapshot_headers)

        for linha in dados.get("rows", []):
            # Mesma regra usada pelo painel (app.production_24h).
            producao_24h = production_24h(linha.get("SALDO"), linha.get("HRS NEC."))
            if producao_24h is None:
                producao_24h = ""
            writer.writerow(
                [linha.get(h, "") for h in HEADERS]
                + [producao_24h, linha.get("_cor", "normal")]
            )

    log(f"OK    - {grupo_nome} / {maquina} -> {caminho_saida}")


def main():
    agora = datetime.now()
    pasta_do_dia = DESTINO_BASE / agora.strftime("%Y-%m-%d")

    log("=" * 60)
    log("Iniciando snapshot diario do painel de producao")

    total = 0
    falhas = 0

    for grupo_id, grupo_cfg in CONFIG.get("workbooks", {}).items():
        grupo_nome = grupo_cfg.get("nome", grupo_id)
        pasta_grupo = pasta_do_dia / grupo_nome

        arquivos = grupo_cfg.get("arquivos") or [grupo_cfg.get("arquivo")]
        maquinas = list(grupo_cfg.get("maquinas", []))

        # Mapeia cada máquina ao XLSM onde a aba existe.
        mapa_maquinas = {}
        for arquivo in [a for a in arquivos if a]:
            try:
                with __import__("zipfile").ZipFile(arquivo, "r") as z:
                    wb = __import__("xml.etree.ElementTree", fromlist=["ElementTree"]).fromstring(z.read("xl/workbook.xml"))
                    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    for sheet in wb.find("m:sheets", ns) or []:
                        nome = sheet.attrib.get("name", "").strip()
                        if nome.startswith(("MQPRN", "MQPON", "MQSOL", "MQGUI")):
                            mapa_maquinas.setdefault(nome, arquivo)
            except Exception as exc:
                log(f"AVISO - não foi possível descobrir máquinas em {arquivo}: {exc}")

        # Mantém a ordem definida no config e acrescenta eventuais abas descobertas.
        for maquina in mapa_maquinas:
            if maquina not in maquinas:
                maquinas.append(maquina)

        for maquina in maquinas:
            arquivo = mapa_maquinas.get(maquina)
            if not arquivo:
                # Fallback: tenta cada XLSM até encontrar a aba.
                for candidato in [a for a in arquivos if a]:
                    try:
                        parse_xlsm_sheet(candidato, maquina)
                        arquivo = candidato
                        break
                    except Exception:
                        continue

            total += 1
            try:
                if not arquivo:
                    raise FileNotFoundError(f"Máquina {maquina} não localizada nos XLSM do grupo.")
                salvar_snapshot_maquina(grupo_nome, arquivo, maquina, pasta_grupo)
            except Exception as exc:
                falhas += 1
                log(f"FALHA - {grupo_nome} / {maquina}: {exc}")
                traceback.print_exc()

    log(f"Snapshot concluido: {total - falhas}/{total} maquinas salvas com sucesso.")
    if falhas:
        log(f"ATENCAO: {falhas} maquina(s) nao foram salvas. Veja os erros acima.")
    log("=" * 60)


if __name__ == "__main__":
    main()
