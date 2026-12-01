"""
IMPRESSÃO DE ETIQUETAS (ZPL) — Zebra ZD230, 203 DPI, etiqueta 80 x 45 mm
============================================================================

Fluxo: o navegador pede a impressão ao servidor; o servidor valida tudo,
gera o ZPL e envia por TCP RAW (porta 9100) para a impressora vinculada
à máquina. O navegador nunca escolhe o IP de destino.

Configuração centralizada: impressoras.json (mesma pasta deste arquivo).
Registro de impressões:   impressoes.log  (mesma pasta deste arquivo).

Usa somente a biblioteca padrão do Python.
"""

import json
import socket
import struct
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "impressoras.json"
LOG_FILE = BASE / "impressoes.log"
LOGO_FILE = BASE / "static" / "logo-prometal.png"

# Horário de Brasília. O Brasil não tem horário de verão desde 2019, então
# UTC-3 fixo é exato e não depende da base de fusos do Windows.
BRASILIA = timezone(timedelta(hours=-3), "America/Sao_Paulo")

PRINTER_PORT = 9100
CONNECT_TIMEOUT = 5      # segundos para abrir a conexão com a impressora
SEND_TIMEOUT = 10        # segundos para enviar os dados

# Etiqueta 80 x 45 mm em 203 DPI (8 pontos por mm).
LABEL_WIDTH = 640
LABEL_HEIGHT = 360

_log_lock = threading.Lock()
_printer_locks = {}
_printer_locks_lock = threading.Lock()

# Proteção contra envio duplicado: o mesmo request_id nunca é enviado duas vezes.
_recent_requests = {}
_recent_lock = threading.Lock()
_RECENT_SECONDS = 15 * 60


class PrintError(Exception):
    """Erro com mensagem pronta para o operador."""

    def __init__(self, message, stage, status=400, uncertain=False):
        super().__init__(message)
        self.message = message
        self.stage = stage          # em que etapa parou
        self.status = status        # código HTTP
        self.uncertain = uncertain  # True = dados podem ter chegado à impressora


# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------

def load_config():
    """Relê o impressoras.json a cada pedido: alterações valem sem reiniciar."""
    with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
        cfg = json.load(f)
    max_labels = int(cfg.get("max_etiquetas_por_impressao", 10))
    printers = {str(k).strip().upper(): str(v).strip() for k, v in cfg.get("impressoras", {}).items()}
    enabled = cfg.get("maquinas_habilitadas")
    if enabled is not None:
        enabled = {str(m).strip().upper() for m in enabled}
    return {"max_labels": max_labels, "printers": printers, "enabled": enabled}


def printer_for(machine, cfg):
    """IP da impressora da máquina. Nunca usa outra impressora como alternativa."""
    key = str(machine).strip().upper()
    ip = cfg["printers"].get(key)
    if not ip:
        raise PrintError("Impressora não configurada para esta máquina.", "validacao", 404)
    if cfg["enabled"] is not None and key not in cfg["enabled"]:
        raise PrintError("A impressão de etiquetas ainda não foi liberada para esta máquina.", "validacao", 403)
    return ip


def printer_options(cfg):
    """Impressoras cadastradas (sem repetir IP), com as máquinas que cada uma atende."""
    by_ip = {}
    for machine, ip in cfg["printers"].items():
        by_ip.setdefault(ip, []).append(machine)
    options = []
    for ip in sorted(by_ip, key=lambda v: tuple(int(p) if p.isdigit() else 0 for p in v.split("."))):
        machines = sorted(by_ip[ip])
        options.append({"ip": ip, "label": f"{ip} ({', '.join(machines)})", "machines": machines})
    return options


def resolve_printer(machine, chosen_ip, cfg):
    """Impressora que será usada no pedido.

    Padrão: a impressora vinculada à máquina. O operador pode escolher outra,
    mas SOMENTE entre as impressoras cadastradas no impressoras.json; qualquer
    outro IP é recusado. Retorna (ip, padrao_da_maquina).
    """
    key = str(machine).strip().upper()
    if cfg["enabled"] is not None and key not in cfg["enabled"]:
        raise PrintError("A impressão de etiquetas ainda não foi liberada para esta máquina.", "validacao", 403)
    default_ip = cfg["printers"].get(key)
    chosen = str(chosen_ip or "").strip()
    if chosen:
        if chosen not in set(cfg["printers"].values()):
            raise PrintError("Impressora inválida. Escolha uma impressora da lista.", "validacao")
        return chosen, chosen == default_ip
    if not default_ip:
        raise PrintError("Impressora não configurada para esta máquina. Selecione uma impressora da lista.", "validacao", 404)
    return default_ip, True


def validate_quantity(raw, max_labels):
    """Aceita somente inteiro de 1 até o limite. Rejeita zero, negativo, decimal e texto."""
    if isinstance(raw, bool):
        raise PrintError("Quantidade inválida.", "validacao")
    if isinstance(raw, int):
        qty = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        qty = int(raw.strip())
    else:
        raise PrintError("Quantidade inválida. Informe um número inteiro.", "validacao")
    if qty < 1:
        raise PrintError("Quantidade inválida. O mínimo é 1 etiqueta.", "validacao")
    if qty > max_labels:
        raise PrintError(f"Quantidade inválida. O máximo é {max_labels} etiquetas por impressão.", "validacao")
    return qty


# ---------------------------------------------------------------------------
# Linha da planilha
# ---------------------------------------------------------------------------

def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def find_row(rows, op, cod, index):
    """Localiza a linha escolhida pelo operador na planilha relida agora.

    A linha precisa ter a mesma OP- ORDEM e o mesmo CÓD. INTERNO. Se houver
    mais de uma linha igual, usa a posição enviada para desempatar; se ainda
    assim não for possível identificar uma única linha, recusa.
    """
    op = _text(op)
    cod = _text(cod)
    if not op:
        raise PrintError("Linha selecionada não encontrada.", "validacao", 404)
    matches = [
        (i, r) for i, r in enumerate(rows)
        if _text(r.get("OP- ORDEM")) == op and _text(r.get("CÓD. INTERNO")) == cod
    ]
    if not matches:
        raise PrintError("Linha selecionada não encontrada. A planilha pode ter sido alterada; reabra a janela.", "validacao", 404)
    if len(matches) == 1:
        return matches[0][1]
    for i, r in matches:
        if i == index:
            return r
    raise PrintError("Existe mais de uma linha com esta OP e a posição mudou. Reabra a janela e selecione novamente.", "validacao", 409)


def printable_rows(rows):
    """Linhas válidas para etiqueta (com OP- ORDEM preenchida), com a posição original."""
    result = []
    for i, r in enumerate(rows):
        op = _text(r.get("OP- ORDEM"))
        if not op:
            continue
        result.append({
            "index": i,
            "op": op,
            "cod": _text(r.get("CÓD. INTERNO")),
            "descricao": _text(r.get("DESCRIÇÃO")),
            "cliente": _text(r.get("CLIENTE")),
            "lote_plan": _text(r.get("LOTE PLAN")),
            "saldo": _text(r.get("SALDO")),
            "cor": r.get("_cor", "normal"),
        })
    return result


# ---------------------------------------------------------------------------
# Logo -> gráfico ZPL (^GF)
# ---------------------------------------------------------------------------

def _decode_png(path):
    """Decodificador PNG mínimo (8 bits, RGB/RGBA/cinza, sem entrelaçamento)."""
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Arquivo de logo não é PNG.")
    pos, idat = 8, b""
    width = height = color = None
    while pos < len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
            if depth != 8 or interlace != 0 or color not in (0, 2, 4, 6):
                raise ValueError("Formato de PNG da logo não suportado.")
        elif ctype == b"IDAT":
            idat += chunk
        pos += 12 + length
    bpp = {0: 1, 2: 3, 4: 2, 6: 4}[color]
    raw = zlib.decompress(idat)
    stride = width * bpp
    pixels, prev, i = [], bytearray(stride), 0
    for _ in range(height):
        ftype = raw[i]; i += 1
        line = bytearray(raw[i:i + stride]); i += stride
        for x in range(stride):
            a = line[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if ftype == 1:
                line[x] = (line[x] + a) & 255
            elif ftype == 2:
                line[x] = (line[x] + b) & 255
            elif ftype == 3:
                line[x] = (line[x] + ((a + b) >> 1)) & 255
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        pixels.append(line)
        prev = line
    def pixel(x, y):
        px = pixels[y][x * bpp:(x + 1) * bpp]
        if color == 0:
            return px[0], px[0], px[0], 255
        if color == 4:
            return px[0], px[0], px[0], px[1]
        if color == 2:
            return px[0], px[1], px[2], 255
        return px[0], px[1], px[2], px[3]
    return width, height, pixel


_logo_cache = {}


def logo_zpl(x, y, target_height):
    """Converte a logo para ^GF em preto e branco (calculado uma vez e guardado)."""
    key = (x, y, target_height)
    if key in _logo_cache:
        return _logo_cache[key]
    try:
        w, h, pixel = _decode_png(LOGO_FILE)
    except Exception:
        _logo_cache[key] = ""
        return ""
    th = target_height
    tw = max(1, round(w * th / h))
    row_bytes = (tw + 7) // 8
    out = []
    for ty in range(th):
        bits = 0
        line = bytearray(row_bytes)
        for tx in range(tw):
            # média da área correspondente no original (redução com qualidade)
            x0, x1 = tx * w // tw, max(tx * w // tw + 1, (tx + 1) * w // tw)
            y0, y1 = ty * h // th, max(ty * h // th + 1, (ty + 1) * h // th)
            dark = total = 0
            for sy in range(y0, y1):
                for sx in range(x0, x1):
                    r, g, b, a = pixel(sx, sy)
                    lum = 0.299 * r + 0.587 * g + 0.114 * b
                    # pixel visível e não claro = tinta
                    dark += 1 if (a >= 128 and lum < 200) else 0
                    total += 1
            if dark * 2 >= total:
                line[tx // 8] |= 0x80 >> (tx % 8)
        out.append(line.hex().upper())
    data = "".join(out)
    total_bytes = row_bytes * th
    result = f"^FO{x},{y}^GFA,{total_bytes},{total_bytes},{row_bytes},{data}^FS"
    _logo_cache[key] = result
    return result


# ---------------------------------------------------------------------------
# ZPL
# ---------------------------------------------------------------------------

def _zpl_text(value, max_len):
    """Texto seguro para ZPL: remove quebras e codifica ^ ~ _ via ^FH."""
    text = " ".join(_text(value).split())
    if len(text) > max_len:
        text = text[:max_len - 3].rstrip() + "..."
    return text.replace("_", "_5F").replace("^", "_5E").replace("~", "_7E")


def _fmt_lote(value):
    text = _text(value)
    try:
        n = float(text)
    except ValueError:
        return text
    if n.is_integer():
        return f"{int(n):,}".replace(",", ".")
    return f"{n:,.3f}".rstrip("0").rstrip(".").replace(",", "X").replace(".", ",").replace("X", ".")


def build_zpl(row, machine, quantity, now):
    """Etiqueta 80 x 45 mm baseada no modelo aprovado (logo, quadros, QR à direita)."""
    op = _text(row.get("OP- ORDEM"))           # texto: zeros à esquerda preservados
    cod = _zpl_text(row.get("CÓD. INTERNO"), 14)
    desc = _zpl_text(row.get("DESCRIÇÃO"), 72)
    lote = _zpl_text(_fmt_lote(row.get("LOTE PLAN")), 9)
    maq = _zpl_text(machine, 12)
    op_txt = _zpl_text(op, 14)
    data = now.strftime("%d/%m/%Y")
    hora = now.strftime("%H:%M")

    def box(x, y, w, h):
        return f"^FO{x},{y}^GB{w},{h},2^FS"

    def label(x, y, text):
        return f"^FO{x},{y}^A0N,15,15^FH_^FD{text}^FS"

    def value(x, y, text, size=28):
        return f"^FO{x},{y}^A0N,{size},{size}^FH_^FD{text}^FS"

    z = [
        "^XA",
        "^CI28",                     # UTF-8 (acentos)
        f"^PW{LABEL_WIDTH}",
        f"^LL{LABEL_HEIGHT}",
        "^LH0,0",
        "^PON",
        # Cabeçalho: logo + PROMETAL à esquerda, máquina à direita
        logo_zpl(16, 12, 38),
        "^FO62,20^A0N,30,30^FDPROMETAL^FS",
        f"^FO300,22^FB324,1,0,R^A0N,28,28^FH_^FD{maq}^FS",
        "^FO16,56^GB608,3,3^FS",
        # Descrição do item
        box(16, 66, 448, 118),
        label(24, 72, "DESCRIÇÃO DO ITEM"),
        f"^FO24,92^FB432,3,4,L^A0N,26,26^FH_^FD{desc}^FS",
        # OP | CÓD. INTERNO | LOTE PLAN
        box(16, 192, 178, 74),
        label(24, 198, "OP"),
        value(24, 222, op_txt, 27),
        box(200, 192, 148, 74),
        label(208, 198, "CÓD. INTERNO"),
        value(208, 222, cod, 25),
        box(354, 192, 110, 74),
        label(362, 198, "LOTE PLAN"),
        value(362, 222, lote, 27),
        # DATA | HORA
        box(16, 274, 332, 72),
        label(24, 280, "DATA"),
        value(24, 304, data),
        box(354, 274, 110, 72),
        label(362, 280, "HORA"),
        value(362, 304, hora),
        # QR Code à direita: conteúdo = somente a OP- ORDEM
        f"^FO478,96^BQN,2,6^FDMA,{op}^FS",
        f"^FO470,262^FB154,1,0,C^A0N,18,18^FH_^FDOP {op_txt}^FS",
        f"^PQ{quantity},0,1,Y",      # exatamente N etiquetas neste envio
        "^XZ",
    ]
    return "\n".join(part for part in z if part) + "\n"


# ---------------------------------------------------------------------------
# Envio TCP RAW
# ---------------------------------------------------------------------------

def _printer_lock(ip):
    with _printer_locks_lock:
        return _printer_locks.setdefault(ip, threading.Lock())


def send_to_printer(ip, payload, port=PRINTER_PORT):
    """Envia o ZPL. Nunca repete automaticamente.

    - Falha ao conectar: nada foi enviado (seguro tentar de novo).
    - Falha depois de conectado: resultado incerto (pode ter impresso).
    """
    data = payload.encode("utf-8")
    with _printer_lock(ip):
        try:
            sock = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)
        except socket.timeout:
            raise PrintError("Não foi possível conectar à impressora (tempo esgotado). Nada foi enviado.", "conexao", 502)
        except OSError as exc:
            raise PrintError(f"Não foi possível conectar à impressora. Nada foi enviado. ({exc.strerror or exc})", "conexao", 502)
        try:
            sock.settimeout(SEND_TIMEOUT)
            sock.sendall(data)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        except OSError as exc:
            raise PrintError(
                "Falha ao enviar os dados de impressão. A impressora pode ter recebido parte dos dados: "
                "confira se saiu alguma etiqueta antes de tentar novamente.",
                "envio", 502, uncertain=True,
            ) from exc
        finally:
            try:
                sock.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Registro
# ---------------------------------------------------------------------------

def write_log(entry):
    line = json.dumps(entry, ensure_ascii=False)
    with _log_lock:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------------------------------------------------------------------------
# Pedido completo
# ---------------------------------------------------------------------------

def handle_print_request(payload, client_ip, read_rows, now=None, sender=send_to_printer):
    """Executa um pedido de impressão.

    payload: {group, machine, op, cod, index, quantity, request_id}
    read_rows(group, machine) -> dict com "rows" e "machine" relidos da planilha.
    Retorna dict de resultado; levanta PrintError com mensagem para o operador.
    """
    now = now or datetime.now(BRASILIA)
    entry = {
        "data_hora": now.strftime("%d/%m/%Y %H:%M:%S"),
        "cliente_ip": client_ip,
        "maquina": str(payload.get("machine", "")),
        "op": str(payload.get("op", "")),
        "cod_interno": str(payload.get("cod", "")),
        "quantidade": payload.get("quantity"),
        "impressora_ip": None,
        "etapa": "recebido",
        "resultado": None,
    }
    request_id = str(payload.get("request_id") or "")[:64]

    # Clique repetido / reenvio do mesmo pedido: devolve o resultado anterior sem imprimir de novo.
    if request_id:
        with _recent_lock:
            cutoff = time.time() - _RECENT_SECONDS
            for k in [k for k, v in _recent_requests.items() if v["t"] < cutoff]:
                _recent_requests.pop(k, None)
            prev = _recent_requests.get(request_id)
            if prev:
                if prev["result"] is None:
                    raise PrintError("Este pedido já está sendo processado.", "duplicado", 409)
                return dict(prev["result"], duplicado=True)
            _recent_requests[request_id] = {"t": time.time(), "result": None}

    try:
        cfg = load_config()
        group = str(payload.get("group", ""))
        machine = str(payload.get("machine", "")).strip()
        if not group or not machine:
            raise PrintError("Máquina não informada.", "validacao")

        ip, is_default = resolve_printer(machine, payload.get("printer"), cfg)
        entry["impressora_ip"] = ip
        entry["impressora_padrao_da_maquina"] = is_default
        qty = validate_quantity(payload.get("quantity"), cfg["max_labels"])
        entry["quantidade"] = qty

        try:
            sheet = read_rows(group, machine)
        except Exception as exc:
            raise PrintError(f"Não foi possível ler a planilha da máquina: {exc}", "validacao", 502)
        index = payload.get("index")
        index = index if isinstance(index, int) and not isinstance(index, bool) else -1
        row = find_row(sheet.get("rows", []), payload.get("op"), payload.get("cod"), index)
        entry["op"] = _text(row.get("OP- ORDEM"))
        entry["cod_interno"] = _text(row.get("CÓD. INTERNO"))
        entry["etapa"] = "validado"

        zpl = build_zpl(row, machine, qty, now)
        sender(ip, zpl)
        entry["etapa"] = "enviado"
        entry["resultado"] = "Dados enviados à impressora"
        result = {
            "ok": True,
            "stage": "enviado",
            "message": f"{qty} etiqueta(s) enviada(s) para a impressora {ip}"
                       + (" (padrão da máquina)." if is_default else " (escolhida manualmente)."),
            "machine": machine,
            "printer": ip,
            "op": entry["op"],
            "quantity": qty,
            "printed_at": now.strftime("%d/%m/%Y %H:%M"),
        }
        if request_id:
            with _recent_lock:
                _recent_requests[request_id] = {"t": time.time(), "result": result}
        return result

    except PrintError as err:
        entry["etapa"] = err.stage
        entry["resultado"] = ("INCERTO: " if err.uncertain else "FALHA: ") + err.message
        if request_id:
            with _recent_lock:
                if err.uncertain:
                    # Não libera o mesmo pedido para reenvio automático.
                    _recent_requests[request_id] = {"t": time.time(), "result": {
                        "ok": False, "stage": err.stage, "uncertain": True, "error": err.message}}
                else:
                    _recent_requests.pop(request_id, None)
        raise
    except Exception as exc:
        entry["etapa"] = "erro_interno"
        entry["resultado"] = f"FALHA: erro interno: {exc}"
        if request_id:
            with _recent_lock:
                _recent_requests.pop(request_id, None)
        raise PrintError(f"Erro interno ao processar a impressão: {exc}", "erro_interno", 500)
    finally:
        try:
            write_log(entry)
        except Exception:
            pass
