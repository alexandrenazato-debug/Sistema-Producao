"""
IMPRESSÃO DE ETIQUETAS (ZPL) — Zebra ZD230, 203 DPI, etiqueta 80 x 39 mm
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

# Etiqueta 80 x 39 mm em 203 DPI (8 pontos por mm).
LABEL_WIDTH = 640
LABEL_HEIGHT = 312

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
    offset_x = int(cfg.get("ajuste_horizontal_pontos", 0) or 0)
    offset_y = int(cfg.get("ajuste_vertical_pontos", 0) or 0)
    height_mm = float(cfg.get("altura_etiqueta_mm", 39) or 39)
    if not 39 <= height_mm <= 60:
        raise ValueError("altura_etiqueta_mm deve ficar entre 39 e 60.")
    return {"max_labels": max_labels, "printers": printers, "enabled": enabled,
            "offset_x": offset_x, "offset_y": offset_y,
            "height_mm": height_mm}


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
# OP que saiu da fila
# ---------------------------------------------------------------------------
# Quando a primeira OP da fila sai da planilha, ela continua disponível para
# impressão até a próxima primeira da fila sair e tomar o lugar dela.
# Guardado em fila_ops.json para sobreviver a reinício do serviço.

QUEUE_FILE = BASE / "fila_ops.json"
_RAW_KEYS = ("OP- ORDEM", "CÓD. INTERNO", "DESCRIÇÃO", "LOTE PLAN", "SALDO", "CLIENTE", "MATERIAL")
_queue_lock = threading.Lock()
_queue_state = None


def _queue_load():
    global _queue_state
    if _queue_state is None:
        try:
            with open(QUEUE_FILE, "r", encoding="utf-8") as f:
                _queue_state = json.load(f)
            if not isinstance(_queue_state, dict):
                _queue_state = {}
        except Exception:
            _queue_state = {}
    return _queue_state


def _queue_save():
    tmp = QUEUE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_queue_state, f, ensure_ascii=False)
    tmp.replace(QUEUE_FILE)


def _slim(row):
    return {k: row.get(k) for k in _RAW_KEYS}


def _key(row):
    return (_text(row.get("OP- ORDEM")), _text(row.get("CÓD. INTERNO")))


def track_queue(machine, rows, now=None):
    """Compara a fila atual com a anterior e guarda a primeira OP que saiu."""
    machine = str(machine).strip().upper()
    current = [_slim(r) for r in rows if _text(r.get("OP- ORDEM"))]
    if not current:
        return  # planilha vazia/ilegível: não conclui nada
    with _queue_lock:
        state = _queue_load()
        info = state.get(machine) or {}
        prev = info.get("rows") or []
        changed = [_key(r) for r in prev] != [_key(r) for r in current]
        if prev and _key(prev[0]) not in {_key(r) for r in current}:
            # A primeira saiu. Se várias saíram de uma vez, fica a última delas
            # (a que estava logo antes da nova primeira).
            new_first = _key(current[0])
            prev_keys = [_key(r) for r in prev]
            stop = prev_keys.index(new_first) if new_first in prev_keys else len(prev)
            cur_keys = {_key(r) for r in current}
            gone = [r for r in prev[:stop] if _key(r) not in cur_keys] or [prev[0]]
            saida = dict(gone[-1])
            saida["saiu_em"] = (now or datetime.now(BRASILIA)).strftime("%d/%m/%Y %H:%M")
            info["saida"] = saida
            changed = True
        if changed:
            info["rows"] = current
            state[machine] = info
            _queue_save()


def get_departed(machine):
    """OP que saiu da fila desta máquina (formato da lista de impressão) ou None."""
    with _queue_lock:
        saida = (_queue_load().get(str(machine).strip().upper()) or {}).get("saida")
    if not saida:
        return None
    item = printable_rows([saida])[0]
    item["index"] = -1
    item["saiu_em"] = saida.get("saiu_em", "")
    return item


def _departed_row(machine, op, cod):
    with _queue_lock:
        saida = (_queue_load().get(str(machine).strip().upper()) or {}).get("saida")
    if not saida or _key(saida) != (_text(op), _text(cod)):
        raise PrintError("A OP que saiu da fila mudou. Reabra a janela e selecione novamente.", "validacao", 409)
    return saida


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

def _zpl_escape(text):
    """Codifica ^ ~ _ para uso com ^FH (evita quebrar o comando ZPL)."""
    return text.replace("_", "_5F").replace("^", "_5E").replace("~", "_7E")


def _clean(value):
    return " ".join(_text(value).split())


def _zpl_text(value, max_len):
    """Texto seguro para ZPL, cortado em max_len caracteres."""
    text = _clean(value)
    if len(text) > max_len:
        text = text[:max_len - 3].rstrip() + "..."
    return _zpl_escape(text)


# Largura média de um caractere da fonte 0 (A0) em relação à largura pedida.
# Valor conservador (maiúsculas e dígitos), para o texto nunca passar do quadro.
_CHAR_RATIO = 0.64


def _fits(text, width, char_w):
    return len(text) * char_w * _CHAR_RATIO <= width


def fit_text(x, y, width, value, height, lines=1, min_ratio=0.55, line_gap=2, align="L"):
    """Escreve o texto dentro de um espaço de `width` pontos sem ultrapassar.

    Ordem: letra normal ou um pouco mais estreita em 1 linha; depois em mais
    linhas (se permitido); só então letra bem estreita; por último corta com "...".
    """
    text = _clean(value)
    if not text:
        return ""

    def height_for(n):
        return height if n == 1 else max(16, int(height * (0.8 if n == 2 else 0.68)))

    def fits(n, w):
        if n == 1:
            return _fits(text, width, w)
        return len(text) * w * _CHAR_RATIO <= width * n * 0.85  # folga para quebra de palavras

    def field(n, h, w, txt):
        if n == 1 and align == "L":
            return f"^FO{x},{y}^A0N,{h},{w}^FH_^FD{_zpl_escape(txt)}^FS"
        return f"^FO{x},{y}^FB{width},{n},{line_gap},{align}^A0N,{h},{w}^FH_^FD{_zpl_escape(txt)}^FS"

    for ratios in ((1.0, 0.9, 0.8, 0.7), (0.62, min_ratio)):
        for n in range(1, lines + 1):
            h = height_for(n)
            for ratio in ratios:
                w = max(10, int(h * ratio))
                if fits(n, w):
                    return field(n, h, w, text)
    # Não coube: corta o texto.
    n = lines
    h = height_for(n)
    w = max(10, int(h * min_ratio))
    max_chars = max(4, int(width * n * 0.85 / (w * _CHAR_RATIO)))
    return field(n, h, w, text[:max_chars - 3].rstrip() + "...")


def _fmt_lote(value):
    text = _text(value)
    try:
        n = float(text)
    except ValueError:
        return text
    if n.is_integer():
        return f"{int(n):,}".replace(",", ".")
    return f"{n:,.3f}".rstrip("0").rstrip(".").replace(",", "X").replace(".", ",").replace("X", ".")


# Área útil: margem de 3 mm nas laterais e 2 mm em cima/embaixo (etiqueta 80 x 39 mm).
MARGIN = 24
RIGHT = LABEL_WIDTH - MARGIN      # 616
MARGIN_Y = 16
BOTTOM = LABEL_HEIGHT - MARGIN_Y  # 296


def build_zpl(row, machine, quantity, now, offset_x=0, offset_y=0, height_mm=39):
    """Layout de 80 x 39 mm (centralizado na altura do papel) baseado no modelo aprovado (logo, quadros, QR à direita).

    Todos os textos são ajustados para caber no seu quadro (letra mais estreita,
    mais linhas ou corte com "..."), nunca ultrapassando os limites.
    offset_x/offset_y: ajuste fino de posição (pontos) vindo do impressoras.json.
    """
    label_len = int(round(float(height_mm) * 8))   # altura real do papel em pontos
    center_y = max(0, (label_len - LABEL_HEIGHT) // 2)  # centraliza o layout de 39 mm
    op = _text(row.get("OP- ORDEM"))           # texto: zeros à esquerda preservados
    data = now.strftime("%d/%m/%Y")
    hora = now.strftime("%H:%M")

    def box(x, y, w, h):
        return f"^FO{x},{y}^GB{w},{h},2^FS"

    def caption(x, y, text):
        return f"^FO{x},{y}^A0N,15,15^FD{text}^FS"

    L = MARGIN                 # 24
    COL_R = 448                # fim da coluna de quadros
    QR_X = 462                 # início da coluna do QR
    pad = 7

    # Quadros: (x, largura)
    op_x, op_w = L, 158
    cod_x, cod_w = op_x + op_w + 6, 150
    lote_x, lote_w = cod_x + cod_w + 6, COL_R - (cod_x + cod_w + 6)

    y_line = 50
    desc_y, desc_h = 56, 88
    row1_y, row_h = 150, 66
    row2_y = row1_y + row_h + 6          # 222 -> termina em 288

    z = [
        "^XA",
        "^CI28",                     # UTF-8 (acentos)
        f"^PW{LABEL_WIDTH}",
        f"^LL{label_len}",
        "^LH0,0",
        f"^LS{-max(-200, min(200, int(offset_x)))}",   # ajuste horizontal (^LS positivo move para a esquerda)
        f"^LT{max(-120, min(120, int(offset_y) + center_y))}",  # centraliza + ajuste vertical
        "^PON",
        # Cabeçalho: logo + PROMETAL à esquerda, máquina à direita
        logo_zpl(L, 16, 28),
        f"^FO{L + 34},20^A0N,24,24^FDPROMETAL^FS",
        fit_text(L + 228, 21, RIGHT - (L + 228), machine, 22, align="R"),
        f"^FO{L},{y_line}^GB{RIGHT - L},3,3^FS",
        # Quadro grande: valor da coluna DESCRIÇÃO, com o título "CÓD. INTERNO"
        box(L, desc_y, COL_R - L, desc_h),
        caption(L + pad, desc_y + 5, "CÓD. INTERNO"),
        fit_text(L + pad, desc_y + 22, COL_R - L - 2 * pad, row.get("DESCRIÇÃO"), 26, lines=3),
        # OP | (CÓD. INTERNO com título "DESCRIÇÃO DO ITEM") | LOTE PLAN
        box(op_x, row1_y, op_w, row_h),
        caption(op_x + pad, row1_y + 5, "OP"),
        fit_text(op_x + pad, row1_y + 27, op_w - 2 * pad, op, 26),
        box(cod_x, row1_y, cod_w, row_h),
        caption(cod_x + pad, row1_y + 5, "DESCRIÇÃO DO ITEM"),
        fit_text(cod_x + pad, row1_y + 22, cod_w - 2 * pad, row.get("CÓD. INTERNO"), 24, lines=2),
        box(lote_x, row1_y, lote_w, row_h),
        caption(lote_x + pad, row1_y + 5, "LOTE PLAN"),
        fit_text(lote_x + pad, row1_y + 27, lote_w - 2 * pad, _fmt_lote(row.get("LOTE PLAN")), 26),
        # MATÉRIA-PRIMA | DATA | HORA
        box(op_x, row2_y, op_w, row_h),
        caption(op_x + pad, row2_y + 5, "MATÉRIA-PRIMA"),
        fit_text(op_x + pad, row2_y + 27, op_w - 2 * pad, _text(row.get("MATERIAL")), 26),
        box(cod_x, row2_y, cod_w, row_h),
        caption(cod_x + pad, row2_y + 5, "DATA"),
        fit_text(cod_x + pad, row2_y + 27, cod_w - 2 * pad, data, 26),
        box(lote_x, row2_y, lote_w, row_h),
        caption(lote_x + pad, row2_y + 5, "HORA"),
        fit_text(lote_x + pad, row2_y + 27, lote_w - 2 * pad, hora, 26),
        # QR Code à direita: conteúdo = somente a OP- ORDEM
        f"^FO{QR_X + 8},{desc_y}^BQN,2,5^FDMA,{op}^FS",
        fit_text(QR_X, row1_y + 30, RIGHT - QR_X, "OP " + op, 16),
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

        if payload.get("source") == "saida":
            row = _departed_row(machine, payload.get("op"), payload.get("cod"))
            entry["origem"] = "OP que saiu da fila"
        else:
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

        zpl = build_zpl(row, machine, qty, now, cfg["offset_x"], cfg["offset_y"], cfg["height_mm"])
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
