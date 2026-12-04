import csv
import json
import hashlib
import secrets
import re
import threading
import time
import traceback
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote, urlparse
from zipfile import ZipFile
from xml.etree import ElementTree as ET

import impressao

BASE = Path(__file__).resolve().parent

with open(BASE / "config.json", "r", encoding="utf-8-sig") as f:
    CONFIG = json.load(f)

HEADERS = [
    "CLIENTE", "SEQ.", "CÓD. INTERNO", "DESCRIÇÃO", "OP", "OP- ORDEM",
    "LOTE PLAN", "LOTE REAL", "SALDO", "MATERIAL", "PESO PEÇA", "CONSUMO",
    "MO", "PÇS/HR", "HRS NEC.", "FALTA", "OBSERVAÇÃO ADICIONAL",
    "MOTIVO", "DESCRITIVO"
]

START_COL = 3       # C
END_COL = 21        # U
STYLE_COLS = (23, 24, 25)  # W:X:Y - colunas auxiliares usadas pela formatação da planilha
DATA_START_ROW = 3
DATA_END_ROW = 500

MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

cache = {}
cache_lock = threading.Lock()

# Histórico diário usado pelo Dashboard PCP.
SNAPSHOT_BASE = Path(
    r"\\192.168.0.248\dados\PUBLICO\PCP\1- PROGRAMAÇÃO GERAL FÁBRICA"
    r"\1 - ESTAMPARIA - PESADA - AUTO - LEVE\Produção"
)
SNAPSHOT_TIME_HOUR = 6
SNAPSHOT_TIME_MINUTE = 0
SNAPSHOT_LOCK = threading.Lock()

# Autenticação exclusiva do Dashboard PCP.
AUTH_SESSIONS = {}
AUTH_LOCK = threading.Lock()
AUTH_SESSION_SECONDS = 8 * 60 * 60

def _auth_config():
    return CONFIG.get("dashboard_auth", {})

def _hash_password(password, salt_hex):
    salt = bytes.fromhex(salt_hex)
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 180_000).hex()

def verify_dashboard_credentials(username, password):
    cfg = _auth_config()
    expected_user = str(cfg.get("username", "pcp"))
    salt = str(cfg.get("salt", ""))
    expected_hash = str(cfg.get("password_hash", ""))
    if not salt or not expected_hash:
        return False
    if not secrets.compare_digest(str(username), expected_user):
        return False
    calculated = _hash_password(str(password), salt)
    return secrets.compare_digest(calculated, expected_hash)

def create_dashboard_session(username):
    token = secrets.token_urlsafe(32)
    with AUTH_LOCK:
        AUTH_SESSIONS[token] = {"username": username, "expires": time.time() + AUTH_SESSION_SECONDS}
    return token

def get_dashboard_session(handler):
    cookie = handler.headers.get("Cookie", "")
    token = None
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("pcp_dashboard_session="):
            token = part.split("=", 1)[1]
            break
    if not token:
        return None
    with AUTH_LOCK:
        session = AUTH_SESSIONS.get(token)
        if not session:
            return None
        if session["expires"] < time.time():
            AUTH_SESSIONS.pop(token, None)
            return None
        session["expires"] = time.time() + AUTH_SESSION_SECONDS
        return {"token": token, "username": session["username"]}

def require_dashboard_auth(handler):
    session = get_dashboard_session(handler)
    if session:
        return session
    handler._send_json({"ok": False, "error": "Acesso ao Dashboard PCP requer autenticação.", "type": "auth_required"}, 401)
    return None


def json_default(value):
    """Fallback seguro para valores que eventualmente não sejam JSON nativo."""
    if isinstance(value, (datetime,)):
        return value.isoformat()
    return str(value)


def col_num(ref):
    match = re.match(r"([A-Z]+)", ref or "")
    if not match:
        return 0
    result = 0
    for ch in match.group(1):
        result = result * 26 + ord(ch) - 64
    return result


def normalize(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.replace("\xa0", " ").strip()
        return value if value else None
    return value


def excel_serial_to_date(value):
    try:
        # Formato brasileiro (DD/MM/AAAA) em vez do ISO (AAAA-MM-DD).
        return (datetime(1899, 12, 30) + timedelta(days=float(value))).strftime("%d/%m/%Y")
    except Exception:
        return value


def read_shared_strings(z):
    shared = []
    if "xl/sharedStrings.xml" not in z.namelist():
        return shared

    root = ET.fromstring(z.read("xl/sharedStrings.xml"))
    for si in root.findall(MAIN_NS + "si"):
        text = "".join(t.text or "" for t in si.iter(MAIN_NS + "t"))
        shared.append(text)
    return shared


def resolve_sheet_target(target):
    target = target.replace("\\", "/")
    if target.startswith("/"):
        return target.lstrip("/")
    if target.startswith("xl/"):
        return target
    return "xl/" + target.lstrip("./")


def parse_cell(cell, shared):
    value_node = cell.find(MAIN_NS + "v")
    inline_node = cell.find(MAIN_NS + "is")

    raw = value_node.text if value_node is not None else None
    cell_type = cell.attrib.get("t")

    # Texto inline (algumas planilhas usam este formato).
    if cell_type == "inlineStr" and inline_node is not None:
        return normalize("".join(t.text or "" for t in inline_node.iter(MAIN_NS + "t")))

    if raw is None:
        return None

    if cell_type == "s":
        try:
            return normalize(shared[int(raw)])
        except (ValueError, IndexError):
            return normalize(raw)

    if cell_type == "b":
        return raw == "1"

    # Fórmulas continuam sendo somente leitura. Usamos o valor em <v>,
    # que é o valor calculado e salvo pelo Excel.
    if cell_type in ("str", "e"):
        return normalize(raw)

    try:
        if any(ch in raw for ch in (".", "E", "e")):
            return float(raw)
        return int(raw)
    except ValueError:
        return normalize(raw)


def find_sheet_xml(z, sheet_name):
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rel_root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))

    rels = {}
    for rel in rel_root:
        rid = rel.attrib.get("Id")
        target = rel.attrib.get("Target")
        if rid and target:
            rels[rid] = target

    sheets = wb.find(MAIN_NS + "sheets")
    if sheets is None:
        raise RuntimeError("O arquivo não possui a estrutura de planilhas esperada.")

    for sheet in sheets:
        if sheet.attrib.get("name") == sheet_name:
            rid = sheet.attrib.get(REL_NS + "id")
            target = rels.get(rid)
            if not target:
                raise RuntimeError(f"Não foi possível localizar o XML da aba '{sheet_name}'.")
            return resolve_sheet_target(target)

    raise KeyError(f"Aba '{sheet_name}' não existe no arquivo.")


def parse_xlsm_sheet(path, sheet_name):
    """
    Leitor XLSM somente leitura.
    Não executa macros e não atualiza vínculos externos.
    Lê os valores já calculados/salvos no arquivo pelo Excel.
    """
    path = Path(path)

    with ZipFile(path, "r") as z:
        sheet_xml = find_sheet_xml(z, sheet_name)
        shared = read_shared_strings(z)
        root = ET.fromstring(z.read(sheet_xml))

        values = {}

        for cell in root.iter(MAIN_NS + "c"):
            ref = cell.attrib.get("r", "")
            row_match = re.search(r"(\d+)", ref)
            if not row_match:
                continue

            row = int(row_match.group(1))
            col = col_num(ref)

            if row > DATA_END_ROW or (col < START_COL) or (col > END_COL and col not in STYLE_COLS):
                continue

            values[(row, col)] = parse_cell(cell, shared)

    # Célula C1 normalmente contém o identificador MQPRN/MQPON.
    machine = values.get((1, START_COL)) or sheet_name

    # Procura a informação de última atualização nas linhas 1 e 2.
    last_update = None
    for row in (1, 2):
        for col in range(START_COL, END_COL + 1):
            value = values.get((row, col))
            if isinstance(value, str) and re.search(r"\b\d{1,2}:\d{2}\b", value):
                last_update = value
                break
        if last_update:
            break

    rows = []
    for row_num in range(DATA_START_ROW, DATA_END_ROW + 1):
        row_values = [normalize(values.get((row_num, col))) for col in range(START_COL, END_COL + 1)]

        if not any(value is not None for value in row_values):
            continue

        # Evita capturar linhas de formatação sem dados.
        if all(value is None for value in row_values[:7]):
            continue

        row_data = {}
        for index, value in enumerate(row_values):
            header = HEADERS[index]

            if header == "FALTA" and isinstance(value, (int, float)):
                value = excel_serial_to_date(value)

            if header == "OP- ORDEM" and isinstance(value, (int, float)):
                value = str(int(value)).zfill(11)

            row_data[header] = value

        # A planilha usa formatação condicional para separar as ordens
        # já destacadas (azul) das demais linhas de produção (verde).
        # W/X/Y são colunas auxiliares ocultas e não são exibidas no painel.
        helper_x = normalize(values.get((row_num, 24)))
        helper_y = normalize(values.get((row_num, 25)))
        if isinstance(helper_x, str) and helper_x.strip().lower() == "x":
            row_data["_cor"] = "azul"
        elif isinstance(helper_y, str) and helper_y.strip().upper() == "Z":
            row_data["_cor"] = "verde"
        else:
            row_data["_cor"] = "normal"

        rows.append(row_data)

    stat = path.stat()

    return {
        "machine": machine,
        "sheet": sheet_name,
        "source_file": path.name,
        "file_modified": datetime.fromtimestamp(stat.st_mtime).strftime("%d/%m/%Y %H:%M:%S"),
        "last_update": last_update,
        "rows": rows,
        "row_count": len(rows),
    }


def read_machine(workbook_path, sheet_name, force_reload=False):
    path = Path(workbook_path)

    if not path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado ou inacessível: {path}")

    stat = path.stat()
    signature = (stat.st_mtime_ns, stat.st_size)
    key = f"{str(path).lower()}|{sheet_name}"

    # A tela principal pode usar cache para reduzir leituras repetidas.
    # O Dashboard PCP, porém, precisa refletir imediatamente a planilha
    # que o PCP acabou de salvar; nesse caso o cache é ignorado.
    if not force_reload:
        with cache_lock:
            cached = cache.get(key)
            if cached and cached["signature"] == signature:
                return cached["data"]

    last_error = None

    # O Excel pode estar salvando o XLSM no momento da leitura.
    for attempt in range(3):
        try:
            data = parse_xlsm_sheet(path, sheet_name)
            break
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    else:
        raise last_error

    with cache_lock:
        cache[key] = {"signature": signature, "data": data}

    return data




_WORKBOOK_MACHINE_CACHE = {}
_WORKBOOK_MACHINE_LOCK = threading.Lock()

def discover_workbook_machines(workbook_path, configured=None):
    """Descobre todas as abas de máquinas do XLSM.

    Mantém as máquinas configuradas e acrescenta abas cujo nome ou célula C1
    identifica uma máquina MQPRN/MQPON. Isso evita perder máquinas quando o
    PCP mantém mais abas no arquivo do que as listadas no config.json.
    """
    configured = list(configured or [])
    path = Path(workbook_path)
    if not path.exists():
        return configured
    try:
        stat = path.stat()
        cache_key = str(path).lower()
        signature = (stat.st_mtime_ns, stat.st_size)
        with _WORKBOOK_MACHINE_LOCK:
            cached = _WORKBOOK_MACHINE_CACHE.get(cache_key)
            if cached and cached[0] == signature:
                discovered = cached[1]
            else:
                discovered = []
                with ZipFile(path, 'r') as z:
                    wb = ET.fromstring(z.read('xl/workbook.xml'))
                    rel_root = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
                    rels = {}
                    for rel in rel_root:
                        rid = rel.attrib.get('Id')
                        target = rel.attrib.get('Target')
                        if rid and target:
                            rels[rid] = target
                    sheets = wb.find(MAIN_NS + 'sheets')
                    if sheets is not None:
                        for sheet in sheets:
                            name = sheet.attrib.get('name', '')
                            # Normalmente a aba já possui o nome da máquina.
                            if re.fullmatch(r'MQ(?:PRN|PON|SOL|GUI)\d{4}', name.strip(), re.I):
                                discovered.append(name.strip())
                _WORKBOOK_MACHINE_CACHE[cache_key] = (signature, discovered)
        result = []
        for m in configured + discovered:
            if m not in result:
                result.append(m)
        return result
    except Exception:
        return configured

def get_group_workbook_paths(cfg):
    """Retorna todos os XLSM que pertencem ao grupo, na ordem configurada."""
    paths = cfg.get("arquivos")
    if paths:
        return [p for p in paths if p]
    arquivo = cfg.get("arquivo", "")
    return [arquivo] if arquivo else []


def get_group_machines(group_id, cfg):
    """Une as máquinas de todos os XLSM configurados para o grupo."""
    configured = list(cfg.get("maquinas", []))
    result = []
    for arquivo in get_group_workbook_paths(cfg):
        discovered = discover_workbook_machines(arquivo, [])
        for m in discovered:
            if m not in result:
                result.append(m)
    for m in configured:
        if m not in result:
            result.append(m)
    return result


def get_group_machine(group, machine, force_reload=False):
    """Lê a máquina no primeiro XLSM do grupo que realmente contém a aba."""
    workbooks = CONFIG.get("workbooks", {})
    group_cfg = workbooks.get(group)

    if not group_cfg:
        raise KeyError(f"Grupo inválido: {group}")

    maquinas = get_group_machines(group, group_cfg)
    if machine not in maquinas:
        raise KeyError(f"Máquina {machine} não está cadastrada em {group}.")

    last_error = None
    for arquivo in get_group_workbook_paths(group_cfg):
        try:
            data = read_machine(arquivo, machine, force_reload=force_reload)
        except (KeyError, FileNotFoundError) as exc:
            last_error = exc
            continue
        except Exception as exc:
            last_error = exc
            continue
        try:
            impressao.track_queue(machine, data.get("rows", []))
        except Exception as exc:
            print(f"[fila_ops] {machine}: {exc}")
        return data

    raise KeyError(f"Não foi possível localizar a máquina {machine} nos XLSM do grupo {group}: {last_error}")


def snapshot_path(date_str, group_name, machine):
    """Retorna o CSV do snapshot, validando a data para evitar path traversal."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str or ""):
        raise ValueError("Data inválida. Use AAAA-MM-DD.")

    group_name = str(group_name).replace("/", "_").replace("\\", "_")
    machine = str(machine).replace("/", "_").replace("\\", "_")
    return SNAPSHOT_BASE / date_str / group_name / f"{machine}.csv"


def list_snapshot_dates():
    if not SNAPSHOT_BASE.exists():
        return []
    dates = []
    for item in SNAPSHOT_BASE.iterdir():
        if item.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", item.name):
            dates.append(item.name)
    return sorted(dates, reverse=True)


def read_snapshot_csv(path):
    """Lê um snapshot CSV antigo ou novo e devolve metadados + linhas."""
    if not path.exists():
        return None

    metadata = {}
    rows = []
    with open(path, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f, delimiter=";")
        header = None
        for values in reader:
            if not values:
                continue
            if values[0].startswith("Grupo:"):
                metadata["group"] = values[0].split(":", 1)[1].strip()
                continue
            if values[0].startswith("Máquina:"):
                metadata["machine"] = values[0].split(":", 1)[1].strip()
                continue
            if values[0].startswith("Arquivo de origem:"):
                metadata["source_file"] = values[0].split(":", 1)[1].strip()
                continue
            if values[0].startswith("Última atualização na planilha:"):
                metadata["last_update"] = values[0].split(":", 1)[1].strip()
                continue
            if values[0].startswith("Snapshot gerado em:"):
                metadata["snapshot_at"] = values[0].split(":", 1)[1].strip()
                continue
            if header is None and "CLIENTE" in values:
                header = values
                continue
            if header:
                row = {h: (values[i] if i < len(values) else "") for i, h in enumerate(header)}
                stored_color = row.pop("__COR", None)
                if stored_color in ("azul", "verde", "normal"):
                    row["_cor"] = stored_color
                rows.append(row)
    return {"metadata": metadata, "rows": rows}


def to_number(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(".", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def row_key(row):
    # OP- ORDEM é a identificação mais forte disponível no painel.
    op = str(row.get("OP- ORDEM") or "").strip()
    if op:
        return "OP:" + op
    cod = str(row.get("CÓD. INTERNO") or "").strip()
    seq = str(row.get("SEQ.") or "").strip()
    desc = str(row.get("DESCRIÇÃO") or "").strip()
    return "ROW:" + "|".join((cod, seq, desc))


def _numero_producao(value):
    """Converte para número SOMENTE para o cálculo da Produção 24H.

    O snapshot CSV guarda os números como o Python os escreve (ponto = decimal,
    ex.: "3.4166666666666665"). A função to_number() trata o ponto como
    separador de milhar (padrão pt-BR) e transformava esse valor em
    34166666666666665, o que zerava a Produção 24H da fotografia das 06h.
    Aqui: ponto sozinho = decimal; vírgula = decimal pt-BR (ponto vira milhar).
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def production_24h(saldo, hrs_necessarias):
    """Calcula a produção teórica em 24h pela regra de três.

    Se SALDO representa a quantidade restante e HRS NEC. o tempo necessário
    para produzir esse saldo, então: SALDO / HRS NEC. = peças/h;
    peças/h * 24 = produção em 24h. O resultado é limitado ao próprio SALDO.
    """
    saldo_n = _numero_producao(saldo)
    hrs_n = _numero_producao(hrs_necessarias)
    if saldo_n is None or hrs_n is None or hrs_n <= 0 or saldo_n <= 0:
        return 0.0 if saldo_n is not None and saldo_n <= 0 else None
    return min(saldo_n, (saldo_n / hrs_n) * 24.0)


def enrich_production_rows(rows):
    """Adiciona a produção teórica de 24h sem alterar os dados originais."""
    result = []
    for row in rows or []:
        item = dict(row)
        item["PRODUÇÃO 24H"] = production_24h(item.get("SALDO"), item.get("HRS NEC."))
        result.append(item)
    return result


def compare_rows(snapshot_rows, current_rows):
    """Compara o SALDO do snapshot das 06h com o SALDO atual.

    Não chama a diferença de produção realizada: a planilha disponível
    não possui um campo explícito de produção realizada. A redução de
    SALDO é apresentada como variação de saldo.
    """
    snap = {}
    cur = {}
    for row in snapshot_rows:
        snap.setdefault(row_key(row), []).append(row)
    for row in current_rows:
        cur.setdefault(row_key(row), []).append(row)

    result = []
    # Mantém a ordem original da planilha/snapshot. Nunca ordenar pela chave
    # da OP, pois isso embaralha a sequência definida pelo PCP.
    ordered_keys = []
    seen = set()
    for row in snapshot_rows:
        key = row_key(row)
        if key not in seen:
            seen.add(key)
            ordered_keys.append(key)
    for row in current_rows:
        key = row_key(row)
        if key not in seen:
            seen.add(key)
            ordered_keys.append(key)

    for key in ordered_keys:
        srows = snap.get(key, [])
        crows = cur.get(key, [])
        n = max(len(srows), len(crows))
        for i in range(n):
            sr = srows[i] if i < len(srows) else None
            cr = crows[i] if i < len(crows) else None
            base = dict(sr or cr or {})
            saldo_snapshot = to_number(sr.get("SALDO")) if sr else None
            saldo_atual = to_number(cr.get("SALDO")) if cr else None
            variacao = None
            status = ""
            if saldo_snapshot is not None and saldo_atual is not None:
                variacao = saldo_snapshot - saldo_atual
                if abs(variacao) < 1e-9:
                    status = "SEM ALTERAÇÃO"
                elif variacao > 0:
                    status = "SALDO REDUZIDO"
                else:
                    status = "SALDO AUMENTADO"
            elif sr and not cr:
                status = "NÃO ENCONTRADO ATUAL"
            elif cr and not sr:
                status = "NOVA NA PROGRAMAÇÃO"

            base["SALDO_SNAPSHOT"] = saldo_snapshot
            base["SALDO_ATUAL"] = saldo_atual
            base["VARIACAO_SALDO"] = variacao

            # A coluna PRODUÇÃO 24H da tabela "Snapshot 06h" pertence ao
            # instante congelado. Nunca usa SALDO/HRS NEC. da planilha atual.
            if sr is not None:
                base["PRODUÇÃO 24H"] = production_24h(
                    sr.get("SALDO"), sr.get("HRS NEC.")
                )
            elif cr is not None:
                base["PRODUÇÃO 24H"] = None

            base["STATUS_COMPARACAO"] = status
            result.append(base)
    return result


def build_dashboard(date_str, group_id=None, machine=None):
    workbooks = CONFIG.get("workbooks", {})
    groups = []
    total_snapshot = 0.0
    total_current = 0.0
    total_variation = 0.0
    total_production_24h = 0.0

    selected_groups = []
    for gid, cfg in workbooks.items():
        if group_id and group_id != "all" and gid != group_id:
            continue
        selected_groups.append((gid, cfg))

    for gid, cfg in selected_groups:
        group_name = cfg.get("nome", gid)
        machines = get_group_machines(gid, cfg)
        if machine and machine != "all":
            machines = [m for m in machines if m == machine]
        for m in machines:
            path = snapshot_path(date_str, group_name, m)
            snap_data = read_snapshot_csv(path)
            if not snap_data:
                snap_data = {"metadata": {}, "rows": []}
            try:
                # No Dashboard PCP NÃO usamos o cache da tela principal.
                # Procura a máquina em todos os XLSM pertencentes ao grupo.
                # Isso é necessário porque Produção Pesada possui dois arquivos.
                current = get_group_machine(gid, m, force_reload=True)
            except Exception as exc:
                current = {"rows": [], "error": str(exc)}

            snapshot_rows = enrich_production_rows(snap_data.get("rows", []))
            current_rows = enrich_production_rows(current.get("rows", []))

            # Snapshots antigos não possuem a coluna de cor. Quando isso
            # ocorrer, usamos a cor atual apenas como fallback visual;
            # snapshots novos passam a guardar a cor histórica.
            if current_rows:
                current_color_by_key = {}
                for crow in current_rows:
                    current_color_by_key.setdefault(row_key(crow), crow.get("_cor", "normal"))
                for srow in snapshot_rows:
                    if not srow.get("_cor"):
                        srow["_cor"] = current_color_by_key.get(row_key(srow), "normal")

            rows = compare_rows(snapshot_rows, current_rows)
            ssum = sum(x for x in (to_number(r.get("SALDO_SNAPSHOT")) for r in rows) if x is not None)
            csum = sum(x for x in (to_number(r.get("SALDO_ATUAL")) for r in rows) if x is not None)
            vsum = ssum - csum

            # Mantém separados os dois momentos:
            # - snapshot_24h: valor calculado com SALDO/HRS NEC. congelados às 06h;
            # - current_24h: valor calculado com a planilha atual.
            # A comparação exibida para o snapshot usa sempre snapshot_24h.
            snapshot_24h = sum(
                x for x in (to_number(r.get("PRODUÇÃO 24H")) for r in snapshot_rows)
                if x is not None
            )
            current_24h = sum(
                x for x in (to_number(r.get("PRODUÇÃO 24H")) for r in current_rows)
                if x is not None
            )

            total_snapshot += ssum
            total_current += csum
            total_variation += vsum
            total_production_24h += current_24h

            groups.append({
                "group_id": gid,
                "group_name": group_name,
                "machine": m,
                "snapshot_at": snap_data.get("metadata", {}).get("snapshot_at"),
                "last_update": current.get("last_update") or snap_data.get("metadata", {}).get("last_update"),
                "file_modified": current.get("file_modified"),
                "source_file": current.get("source_file"),
                "sheet": current.get("sheet"),
                "row_count": len(rows),
                "snapshot_available": bool(read_snapshot_csv(path)),
                "snapshot_saldo": ssum,
                "current_saldo": csum,
                "variation_saldo": vsum,
                "production_24h": current_24h,
                "snapshot_production_24h": snapshot_24h,
                "current_error": current.get("error"),
                "rows": rows,
                "snapshot_rows": snapshot_rows,
                "current_rows": current_rows,
            })

    return {
        "ok": True,
        "date": date_str,
        "generated_at": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
        "machines": groups,
        "totals": {
            "snapshot_saldo": total_snapshot,
            "current_saldo": total_current,
            "variation_saldo": total_variation,
            "production_24h": total_production_24h,
        },
    }


def run_daily_snapshot():
    """Executa o snapshot dentro do processo do serviço, uma vez por dia."""
    try:
        from snapshot_diario import main as snapshot_main
        with SNAPSHOT_LOCK:
            snapshot_main()
    except Exception:
        traceback.print_exc()


def snapshot_scheduler():
    """Thread simples: dispara diariamente às 06:00 sem depender do Task Scheduler."""
    last_run_date = None
    while True:
        now = datetime.now()
        if now.hour == SNAPSHOT_TIME_HOUR and now.minute == SNAPSHOT_TIME_MINUTE:
            today = now.strftime("%Y-%m-%d")
            if last_run_date != today:
                run_daily_snapshot()
                last_run_date = today
        time.sleep(20)


def api_error(handler, status, error_type, message):
    return handler._send_json(
        {
            "ok": False,
            "error": message,
            "type": error_type,
            "time": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
        },
        status,
    )


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE / "static"), **kwargs)

    def _send_json(self, payload, status=200):
        body = json.dumps(
            payload,
            ensure_ascii=False,
            default=json_default,
        ).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path == "/api/dashboard/login":
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    return api_error(self, 400, "invalid_json", "Dados de login inválidos.")
                username = str(payload.get("username", "")).strip()
                password = str(payload.get("password", ""))
                if not verify_dashboard_credentials(username, password):
                    return api_error(self, 401, "invalid_credentials", "Usuário ou senha incorretos.")
                token = create_dashboard_session(username)
                body = json.dumps({"ok": True, "username": username}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Set-Cookie", f"pcp_dashboard_session={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={AUTH_SESSION_SECONDS}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/print":
                return self._handle_print()

            if path == "/api/dashboard/logout":
                session = get_dashboard_session(self)
                if session:
                    with AUTH_LOCK:
                        AUTH_SESSIONS.pop(session["token"], None)
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Set-Cookie", "pcp_dashboard_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            return api_error(self, 404, "not_found", "Endpointo não encontrado.")
        except Exception as exc:
            traceback.print_exc()
            return api_error(self, 500, "server_error", f"Erro interno: {exc}")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        try:
            # Deve responder mesmo que os XLSM estejam indisponíveis.
            if path == "/health":
                return self._send_json(
                    {
                        "ok": True,
                        "status": "online",
                        "time": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                    }
                )

            if path == "/api/config":
                groups = []
                for group_id, cfg in CONFIG.get("workbooks", {}).items():
                    groups.append(
                        {
                            "id": group_id,
                            "nome": cfg.get("nome", group_id),
                            "maquinas": get_group_machines(group_id, cfg),
                        }
                    )

                return self._send_json(
                    {
                        "ok": True,
                        "refresh_seconds": int(CONFIG.get("server", {}).get("refresh_seconds", 5)),
                        "grupos": groups,
                    }
                )

            parts = [part for part in path.split("/") if part]

            if path == "/api/dashboard/auth":
                session = get_dashboard_session(self)
                return self._send_json({"ok": True, "authenticated": bool(session), "username": session.get("username") if session else None})

            if path == "/api/dashboard/dates":
                if not require_dashboard_auth(self):
                    return
                return self._send_json({"ok": True, "dates": list_snapshot_dates()})

            if path == "/api/dashboard":
                if not require_dashboard_auth(self):
                    return
                query = {}
                if parsed.query:
                    for item in parsed.query.split("&"):
                        if "=" in item:
                            k, v = item.split("=", 1)
                            query[unquote(k)] = unquote(v)
                date_str = query.get("date") or (list_snapshot_dates() or [None])[0]
                if not date_str:
                    return self._send_json({"ok": True, "date": None, "machines": [], "totals": {"snapshot_saldo": 0, "current_saldo": 0, "variation_saldo": 0}})
                try:
                    return self._send_json(build_dashboard(date_str, query.get("group"), query.get("machine")))
                except Exception as exc:
                    traceback.print_exc()
                    return api_error(self, 500, "dashboard_error", f"Falha ao montar o Dashboard PCP: {exc}")

            # Linhas disponíveis para etiqueta + situação da impressora da máquina.
            if len(parts) == 5 and parts[:3] == ["api", "print", "rows"]:
                return self._print_rows(parts[3], parts[4])

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "production":
                group = parts[2]
                machine = parts[3]

                try:
                    data = get_group_machine(group, machine)
                    data["ok"] = True
                    return self._send_json(data)

                except FileNotFoundError as exc:
                    traceback.print_exc()
                    return api_error(self, 404, "file_not_found", str(exc))

                except KeyError as exc:
                    return api_error(self, 404, "not_found", str(exc))

                except Exception as exc:
                    traceback.print_exc()
                    return api_error(
                        self,
                        500,
                        "read_error",
                        f"Falha ao ler a aba {machine}: {exc}",
                    )

            # URLs diretas das máquinas.
            if len(parts) == 2 and parts[0] in CONFIG.get("workbooks", {}):
                self.path = "/index.html"
                return super().do_GET()

            if path == "/":
                self.path = "/index.html"
                return super().do_GET()

            return super().do_GET()

        except Exception as exc:
            traceback.print_exc()
            return api_error(self, 500, "server_error", f"Erro interno: {exc}")

    # ------------------------------------------------------------------
    # Impressão de etiquetas (ZPL via TCP 9100) — ver impressao.py
    # ------------------------------------------------------------------
    def _print_rows(self, group, machine):
        try:
            cfg = impressao.load_config()
        except Exception as exc:
            return api_error(self, 500, "print_config", f"Configuração de impressoras inválida: {exc}")
        printer_error = None
        try:
            impressao.printer_for(machine, cfg)
        except impressao.PrintError as err:
            printer_error = err.message
        default_printer = cfg["printers"].get(str(machine).strip().upper())
        blocked = cfg["enabled"] is not None and str(machine).strip().upper() not in cfg["enabled"]
        try:
            data = get_group_machine(group, machine, force_reload=True)
        except Exception as exc:
            return api_error(self, 404, "not_found", f"Não foi possível ler a planilha da máquina: {exc}")
        return self._send_json({
            "ok": True,
            "machine": machine,
            "max_labels": cfg["max_labels"],
            "printer_ready": printer_error is None,
            "printer_error": printer_error,
            "printing_blocked": blocked,
            "default_printer": default_printer,
            "printers": impressao.printer_options(cfg),
            "rows": impressao.printable_rows(data.get("rows", [])),
            "saida": impressao.get_departed(machine),
        })

    def _handle_print(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 10_000:
            return api_error(self, 400, "invalid_request", "Pedido de impressão inválido.")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
        except Exception:
            return api_error(self, 400, "invalid_json", "Pedido de impressão inválido.")
        try:
            result = impressao.handle_print_request(
                payload,
                client_ip=self.client_address[0],
                read_rows=lambda g, m: get_group_machine(g, m, force_reload=True),
            )
        except impressao.PrintError as err:
            body = {"ok": False, "error": err.message, "stage": err.stage, "uncertain": err.uncertain}
            return self._send_json(body, err.status)
        return self._send_json(result, 200 if result.get("ok") else 409)

    def log_message(self, fmt, *args):
        print(
            "[%s] %s"
            % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), fmt % args)
        )


def queue_watcher():
    """A cada minuto relê as máquinas para perceber a OP que saiu da fila,
    mesmo sem ninguém com a tela aberta."""
    while True:
        for group, group_cfg in CONFIG.get("workbooks", {}).items():
            try:
                machines = get_group_machines(group, group_cfg)
            except Exception:
                continue
            for machine in machines:
                try:
                    get_group_machine(group, machine)
                except Exception:
                    pass
        time.sleep(60)


def main():
    server_cfg = CONFIG.get("server", {})
    host = server_cfg.get("host", "0.0.0.0")
    port = int(server_cfg.get("port", 8088))

    print("=" * 60)
    print("PAINEL WEB DE PRODUÇÃO - PROMETAL V2")
    print("=" * 60)
    print(f"Servidor: http://{host}:{port}")
    print("Health:   /health")
    print("Config:   /api/config")
    print("Pressione Ctrl+C para parar.")
    print()

    server = ThreadingHTTPServer((host, port), Handler)

    scheduler = threading.Thread(target=snapshot_scheduler, name="snapshot-diario", daemon=True)
    scheduler.start()
    print("Snapshot diário: todos os dias às 06:00")
    threading.Thread(target=queue_watcher, name="fila-ops", daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
