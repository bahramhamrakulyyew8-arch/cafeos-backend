"""
Oguzon — Прямая ESC/POS-печать кухонных талонов с сервера (Python).

Архитектура после этого исправления:
  - connection_type = 'network' → сервер сам открывает TCP (ip:port)
    и шлёт ESC/POS байты (CP866). Десктоп не нужен.
  - connection_type = 'system'  → сервер шлёт WS-событие конкретному
    клиенту (assigned_client_id). Десктоп/POS печатает через Windows-драйвер.
    Это нужно только для USB-принтеров подключённых к конкретному компьютеру.

Таким образом:
  - Сетевые IP-принтеры работают всегда, независимо от десктопа.
  - USB-принтеры работают когда открыт компьютер к которому подключены.
"""
from __future__ import annotations

import asyncio
import logging
from typing import List, Optional

log = logging.getLogger("oguzon.kitchen_printer")

_CONNECT_TIMEOUT = 5   # секунд на TCP-коннект
_WRITE_TIMEOUT   = 10  # секунд на запись


# ── CP866 кодировка (DOS-кириллица) ──────────────────────────────────────

# Дополнительные символы CP866, не входящие в кириллический блок.
_CP866_EXTRA: dict[int, int] = {
    0x00B0: 0xF8,  # ° (degree)
    0x2219: 0xF9,  # ∙ (bullet operator)
    0x00B7: 0xFA,  # · (middle dot)
    0x221A: 0xFB,  # √ (sqrt)
    0x2116: 0xFC,  # №
    0x00A4: 0xFD,  # ¤ (currency)
    0x25A0: 0xFE,  # ■ (black square)
    0x00A0: 0xFF,  # NBSP
    0x0401: 0xF0,  # Ё
    0x0451: 0xF1,  # ё
    0x0404: 0xF2,  # Є
    0x0454: 0xF3,  # є
    0x0407: 0xF4,  # Ї
    0x0457: 0xF5,  # ї
    0x040E: 0xF6,  # Ў
    0x045E: 0xF7,  # ў
}

# Unicode → ASCII замена для символов вне CP866.
_TRANSLITERATE: dict[int, str] = {
    0x00D7: 'x',    # ×
    0x2192: '->',   # →
    0x2190: '<-',   # ←
    0x2014: '--',   # — (em dash)
    0x2013: '-',    # – (en dash)
    0x00AB: '<<',   # «
    0x00BB: '>>',   # »
    0x2026: '...',  # …
    0x00C7: 'C',  0x00E7: 'c',  # Ç/ç
    0x00C4: 'A',  0x00E4: 'a',  # Ä/ä
    0x00D6: 'O',  0x00F6: 'o',  # Ö/ö
    0x00DC: 'U',  0x00FC: 'u',  # Ü/ü
    0x015E: 'S',  0x015F: 's',  # Ş/ş
    0x017D: 'Z',  0x017E: 'z',  # Ž/ž
    0x0147: 'N',  0x0148: 'n',  # Ň/ň
    0x00DD: 'Y',  0x00FD: 'y',  # Ý/ý
    0x010C: 'C',  0x010D: 'c',  # Č/č
    0x011E: 'G',  0x011F: 'g',  # Ğ/ğ
    0x0130: 'I',  0x0131: 'i',  # İ/ı (турецкие)
    0x2018: "'", 0x2019: "'", # ‘’
    0x201C: '"', 0x201D: '"', # “”
}


def _encode_cp866(text: str) -> bytes:
    """Unicode → CP866 байты.

    Порядок: кириллица → таблица CP866 → транслитерация → '?'.
    """
    result = bytearray()
    for ch in text:
        code = ord(ch)
        if code < 0x80:
            result.append(code)
        elif 0x0410 <= code <= 0x043F:   # А..п
            result.append(code - 0x0390)
        elif 0x0440 <= code <= 0x044F:   # р..я
            result.append(code - 0x0360)
        elif code in _CP866_EXTRA:
            result.append(_CP866_EXTRA[code])
        elif code in _TRANSLITERATE:
            result.extend(_TRANSLITERATE[code].encode('ascii'))
        else:
            result.append(0x3F)          # ?
    return bytes(result)


# ── Построитель ESC/POS талона ───────────────────────────────────────────

# GS ! n — коды размеров для ESC/POS
_SIZE_CODES: dict[str, int] = {
    'small':  0x00,  # 1x1 — обычный (32 знака на 58мм)
    'normal': 0x10,  # 1x ширина, 2x высота — крупнее, но без обрезки (32 знака)
    'large':  0x11,  # 2x2 — крупный (16 знаков на 58мм, может обрезать длинные строки)
}

# Количество символов в строке для каждого размера (для 58мм ленты).
_CHARS_PER_LINE: dict[str, int] = {
    'small':  32,
    'normal': 32,  # только высота увеличена — ширина прежняя
    'large':  16,
}


def build_kitchen_ticket(
    order_number: int,
    table_number: Optional[int],
    waiter_name: Optional[str],
    time_str: str,
    items: List[dict],      # [{"name": str, "quantity": num, "comment": str}, ...]
    repeat: bool = False,
    order_type: Optional[str] = None,
    font_size: str = 'normal',
) -> bytes:
    """Строит полный ESC/POS байтовый буфер кухонного талона.

    font_size: 'small' | 'normal' | 'large'.
    """
    buf = bytearray()
    sz_code = _SIZE_CODES.get(font_size, 0x10)
    line_width = _CHARS_PER_LINE.get(font_size, 32)

    # Инициализация + CP866
    buf += b"\x1B\x40"       # ESC @ — Initialize
    buf += b"\x1C\x2E"       # FS .  — отключить китайский режим
    buf += b"\x1B\x74\x11"  # ESC t 17 — PC866 (DOS-кириллица)

    def _line(text: str, bold: bool = False,
              center: bool = False, large: bool = False) -> bytes:
        lb = bytearray()
        lb += b"\x1B\x61\x01" if center else b"\x1B\x61\x00"
        if large:
            lb += b"\x1D\x21\x11"  # заголовок всегда 2x2
        else:
            lb += bytes([0x1D, 0x21, sz_code])  # выбранный размер
        lb += b"\x1B\x45\x01" if bold   else b"\x1B\x45\x00"
        lb += _encode_cp866(text)
        lb += b"\x0A"
        if bold:   lb += b"\x1B\x45\x00"
        if large:  lb += b"\x1D\x21\x00"
        else:      lb += b"\x1D\x21\x00"
        if center: lb += b"\x1B\x61\x00"
        return bytes(lb)

    def _divider() -> bytes:
        return _encode_cp866("-" * line_width) + b"\x0A"

    def _fmt_qty(v) -> str:
        try:
            f = float(v)
            return str(int(f)) if f == int(f) else f"{f:.1f}"
        except Exception:
            return str(v)

    header = "ПОВТОР — КУХНЯ" if repeat else "КУХНЯ"
    buf += _line(header, bold=True, center=True, large=True)
    if order_type == "takeaway":
        buf += _line("*** НА ВЫНОС ***", bold=True, center=True, large=True)
    buf += _line(f"Заказ #{order_number}", bold=True, center=True)
    buf += _divider()

    if table_number is not None:
        buf += _line(f"Стол: {table_number}")
    if waiter_name:
        buf += _line(f"Официант: {waiter_name}")
    if time_str:
        buf += _line(f"Время: {time_str}")
    buf += _divider()

    for it in items:
        name    = it.get("name", "")
        qty     = _fmt_qty(it.get("quantity", 1))
        comment = it.get("comment", "")
        buf += _line(f"x{qty}  {name}", bold=True)
        if comment:
            buf += _line(f"  // {comment}")

    # 5 пустых строк + частичный отрез (лезвие ~10мм выше печатающей головки)
    buf += b"\x1B\x64\x05"  # ESC d 5
    buf += b"\x1D\x56\x01"  # GS V 1 — partial cut
    return bytes(buf)


def build_delta_ticket(
    order_number: int,
    table_number: Optional[int],
    changed_by: Optional[str],
    time_str: str,
    added: List[dict],
    removed: List[dict],
    qty_changed: List[dict],
    waiter_name: Optional[str] = None,
    font_size: str = 'normal',
) -> bytes:
    """Строит дельта-талон (изменения в заказе)."""
    buf = bytearray()
    sz_code = _SIZE_CODES.get(font_size, 0x10)
    line_width = _CHARS_PER_LINE.get(font_size, 32)
    buf += b"\x1B\x40"
    buf += b"\x1C\x2E"       # FS .  — отключить китайский режим
    buf += b"\x1B\x74\x11"

    def _line(text: str, bold: bool = False, center: bool = False) -> bytes:
        lb = bytearray()
        lb += b"\x1B\x61\x01" if center else b"\x1B\x61\x00"
        lb += bytes([0x1D, 0x21, sz_code])
        lb += b"\x1B\x45\x01" if bold   else b"\x1B\x45\x00"
        lb += _encode_cp866(text)
        lb += b"\x0A"
        if bold:   lb += b"\x1B\x45\x00"
        lb += b"\x1D\x21\x00"
        if center: lb += b"\x1B\x61\x00"
        return bytes(lb)

    def _divider() -> bytes:
        return _encode_cp866("-" * line_width) + b"\x0A"

    def _fmt_qty(v) -> str:
        try:
            f = float(v)
            return str(int(f)) if f == int(f) else f"{f:.1f}"
        except Exception:
            return str(v)

    buf += _line("ИЗМЕНЕНИЕ", bold=True, center=True)
    buf += _line(f"Заказ #{order_number}", bold=True, center=True)
    buf += _divider()

    if table_number is not None:
        buf += _line(f"Стол: {table_number}")
    if waiter_name:
        buf += _line(f"Официант: {waiter_name}")
    if changed_by and changed_by != waiter_name:
        buf += _line(f"Изменил: {changed_by}")
    if time_str:
        buf += _line(f"Время: {time_str}")
    buf += _divider()

    if added:
        buf += _line("ДОБАВЛЕНО:", bold=True)
        for a in added:
            buf += _line(f"  + x{_fmt_qty(a['quantity'])}  {a.get('name','')}")
        buf += _encode_cp866("") + b"\x0A"

    if removed:
        buf += _line("УБРАНО:", bold=True)
        for r in removed:
            buf += _line(f"  - x{_fmt_qty(r['quantity'])}  {r.get('name','')}")
        buf += _encode_cp866("") + b"\x0A"

    if qty_changed:
        buf += _line("ИЗМЕНЕНО:", bold=True)
        for c in qty_changed:
            buf += _line(
                f"  x{_fmt_qty(c['old_quantity'])} -> "
                f"x{_fmt_qty(c['new_quantity'])}  {c.get('name','')}"
            )

    buf += b"\x1B\x64\x05"
    buf += b"\x1D\x56\x01"
    return bytes(buf)


# ── TCP-отправка ─────────────────────────────────────────────────────────

async def print_direct(ip: str, port: int, data: bytes) -> bool:
    """Отправить байты на ESC/POS принтер по TCP. Возвращает True при успехе."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port),
            timeout=_CONNECT_TIMEOUT,
        )
        try:
            writer.write(data)
            await asyncio.wait_for(writer.drain(), timeout=_WRITE_TIMEOUT)
            # Даём принтеру время принять все данные из TCP-буфера,
            # иначе при быстром close() чек обрезается.
            await asyncio.sleep(0.5)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        return True
    except asyncio.TimeoutError:
        log.warning("[kitchen_printer] timeout: %s:%d", ip, port)
    except ConnectionRefusedError:
        log.warning("[kitchen_printer] refused: %s:%d", ip, port)
    except OSError as e:
        log.warning("[kitchen_printer] OSError %s:%d — %s", ip, port, e)
    except Exception as e:
        log.error("[kitchen_printer] unexpected error %s:%d — %s", ip, port, e)
    return False
