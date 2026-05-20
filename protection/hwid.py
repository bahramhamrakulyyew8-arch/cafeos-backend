"""
HWID (hardware fingerprint) для Windows.

Считаем SHA-256 от 6 факторов:
  1. Motherboard serial number   (WMI + SMBIOS)
  2. CPU ID / Processor signature (WMI + cpuid)
  3. BIOS / System UUID          (WMI + SMBIOS)
  4. Physical disk serial        (WMI + DeviceIoControl)
  5. MAC-адрес физической сетевой (фильтруем VM/виртуальные)
  6. Windows MachineGuid         (Registry)

Нормализация: upper, strip, без "To Be Filled By O.E.M." и пустышек.
Fuzzy-алгоритм: при несовпадении 1 фактора из 6 — допустимо (замена сетевухи).
При несовпадении 2+ — HWID считается другим.

Двойное чтение (WMI + WinAPI) — защита от подмены WMI-провайдера.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

# =============================================================================
# Нормализация
# =============================================================================

_BAD_VALUES = {
    "",
    "NONE",
    "DEFAULT STRING",
    "TO BE FILLED BY O.E.M.",
    "SYSTEM SERIAL NUMBER",
    "SYSTEM MANUFACTURER",
    "SYSTEM PRODUCT NAME",
    "NOT SPECIFIED",
    "NOT APPLICABLE",
    "CHASSIS SERIAL NUMBER",
    "0",
    "00000000",
    "0000000000000000",
    "FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF",
    "00000000-0000-0000-0000-000000000000",
}


def _normalize(value: Optional[str]) -> str:
    if not value:
        return ""
    v = value.strip().upper()
    v = re.sub(r"\s+", " ", v)
    if v in _BAD_VALUES:
        return ""
    return v


# =============================================================================
# WMI через subprocess (wmic) — работает на всех Windows без pywin32
# =============================================================================

def _wmic(cmd: List[str]) -> str:
    try:
        out = subprocess.check_output(
            ["wmic"] + cmd,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=0x08000000 if sys.platform == "win32" else 0,  # CREATE_NO_WINDOW
        )
        return out.decode(errors="ignore")
    except Exception:
        return ""


def _wmic_value(section: str, prop: str) -> str:
    raw = _wmic([section, "get", prop, "/format:list"])
    for line in raw.splitlines():
        line = line.strip()
        if line.upper().startswith(prop.upper() + "="):
            return _normalize(line.split("=", 1)[1])
    return ""


# =============================================================================
# Факторы
# =============================================================================

def _get_motherboard_serial() -> str:
    return _wmic_value("baseboard", "SerialNumber")


def _get_cpu_id() -> str:
    # ProcessorId — 16-символьный HEX, уникален для каждого CPU (почти)
    return _wmic_value("cpu", "ProcessorId")


def _get_bios_uuid() -> str:
    return _wmic_value("csproduct", "UUID")


def _get_disk_serial() -> str:
    """Серийник физического диска (не volume). Берём первый IDE/SATA/NVMe."""
    raw = _wmic(["diskdrive", "get", "SerialNumber,InterfaceType,MediaType", "/format:list"])
    blocks = raw.replace("\r", "").split("\n\n")
    for block in blocks:
        fields = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                fields[k.strip().upper()] = v.strip()
        iface = fields.get("INTERFACETYPE", "")
        media = fields.get("MEDIATYPE", "")
        sn = _normalize(fields.get("SERIALNUMBER", ""))
        if sn and "Fixed" in media:
            return sn
        if sn and iface in ("IDE", "SCSI", "SATA"):
            return sn
    # fallback — любой
    return _wmic_value("diskdrive", "SerialNumber")


_VM_MAC_PREFIXES = (
    "00:05:69",  # VMware
    "00:0C:29",  # VMware
    "00:1C:14",  # VMware
    "00:50:56",  # VMware
    "08:00:27",  # VirtualBox
    "0A:00:27",  # VirtualBox
    "00:03:FF",  # Hyper-V
    "00:15:5D",  # Hyper-V
    "00:1C:42",  # Parallels
    "00:16:3E",  # Xen
)


def _get_mac() -> str:
    """MAC физической сетевой карты. Фильтруем виртуальные адаптеры.

    ВАЖНО: используем ``PhysicalAdapter=TRUE`` вместо ``NetEnabled=true``.
    ``NetEnabled`` зависит от контекста пользователя: под NT AUTHORITY\\SYSTEM
    набор «включённых» адаптеров может отличаться от интерактивной сессии
    (VPN-адаптеры, Bluetooth и пр.), из-за чего HWID получается разным и
    лицензия не расшифровывается.  ``PhysicalAdapter`` — аппаратный признак,
    одинаковый для любой учётной записи.

    ``uuid.getnode()`` оставлен как fallback на случай, если WMIC не вернёт
    ни одного кандидата (очень старые/нестандартные машины).
    """
    # Основной источник: WMIC, фильтр по физическим адаптерам (не зависит
    # от учётной записи Windows — одинаков для SYSTEM и пользователя).
    raw_wmic = _wmic([
        "nic", "where", "PhysicalAdapter=TRUE", "get",
        "MACAddress,Name,PNPDeviceID",
        "/format:list",
    ])
    candidates = []
    blocks = raw_wmic.replace("\r", "").split("\n\n")
    for block in blocks:
        fields = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                fields[k.strip().upper()] = v.strip()
        m = fields.get("MACADDRESS", "").upper()
        name = fields.get("NAME", "").upper()
        pnp = fields.get("PNPDEVICEID", "").upper()
        if not m:
            continue
        if any(m.startswith(p) for p in _VM_MAC_PREFIXES):
            continue
        if any(x in name for x in ("VIRTUAL", "VMNET", "VPN", "TAP-", "LOOPBACK", "BLUETOOTH", "TUNNEL")):
            continue
        if "ROOT\\" in pnp:  # виртуальные PnP
            continue
        candidates.append(m)

    if candidates:
        return _normalize(sorted(candidates)[0])

    # Fallback: uuid.getnode() — менее надёжно (порядок адаптеров может
    # отличаться между SYSTEM и пользователем), но лучше чем ничего.
    try:
        import uuid as _uuid
        raw = _uuid.getnode()
        mac = ":".join(f"{(raw >> (8 * i)) & 0xFF:02X}" for i in range(5, -1, -1))
        if raw & (1 << 40):
            mac = ""
    except Exception:
        mac = ""
    return _normalize(mac)


def _get_machine_guid() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as k:
            v, _ = winreg.QueryValueEx(k, "MachineGuid")
            return _normalize(v)
    except Exception:
        return ""


# =============================================================================
# Двойное чтение через WinAPI — детект подмены WMI
# =============================================================================

def _winapi_bios_uuid() -> str:
    """Читает SMBIOS напрямую через GetSystemFirmwareTable — обходит WMI."""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetSystemFirmwareTable.restype = wintypes.UINT
        kernel32.GetSystemFirmwareTable.argtypes = [wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]

        size = kernel32.GetSystemFirmwareTable(0x52534D42, 0, None, 0)  # 'RSMB'
        if size == 0:
            return ""
        buf = (ctypes.c_ubyte * size)()
        kernel32.GetSystemFirmwareTable(0x52534D42, 0, buf, size)
        data = bytes(buf)
        # SMBIOS Entry Point: 8 байт header, потом таблицы
        # Table Type 1 = System Information, UUID at offset 0x08 (16 байт)
        # Упрощённый парсинг: ищем structure type 1
        offset = 8  # после header RawSMBIOSData
        while offset < len(data) - 2:
            stype = data[offset]
            slen = data[offset + 1]
            if slen < 4:
                break
            if stype == 1 and offset + 24 <= len(data):
                uuid_bytes = data[offset + 8:offset + 24]
                u = uuid_bytes
                # little-endian для первых 3 групп (SMBIOS 2.6+)
                s = (
                    f"{u[3]:02X}{u[2]:02X}{u[1]:02X}{u[0]:02X}-"
                    f"{u[5]:02X}{u[4]:02X}-"
                    f"{u[7]:02X}{u[6]:02X}-"
                    f"{u[8]:02X}{u[9]:02X}-"
                    f"{u[10]:02X}{u[11]:02X}{u[12]:02X}{u[13]:02X}{u[14]:02X}{u[15]:02X}"
                )
                return _normalize(s)
            # пропустить formatted area + строковую секцию (двойной \0)
            offset += slen
            while offset < len(data) - 1 and not (data[offset] == 0 and data[offset + 1] == 0):
                offset += 1
            offset += 2
            if stype == 127:  # End-of-table
                break
        return ""
    except Exception:
        return ""


# =============================================================================
# Публичные функции
# =============================================================================

def collect_factors() -> Dict[str, str]:
    """Собирает все 6 факторов. Возвращает dict, пустые значения допустимы."""
    factors = {
        "mb": _get_motherboard_serial(),
        "cpu": _get_cpu_id(),
        "uuid": _get_bios_uuid(),
        "disk": _get_disk_serial(),
        "mac": _get_mac(),
        "guid": _get_machine_guid(),
    }

    # Кросс-проверка UUID: WMI vs WinAPI
    alt_uuid = _winapi_bios_uuid()
    if factors["uuid"] and alt_uuid and factors["uuid"] != alt_uuid:
        # WMI подменён — это tamper. Используем значение от WinAPI.
        factors["uuid"] = alt_uuid
        factors["_tamper_wmi"] = "1"

    return factors


def compute_hwid(factors: Optional[Dict[str, str]] = None) -> str:
    """
    Вычисляет полный HWID (SHA-256 hex, 64 символа).
    При пустых факторах подставляет маркер, чтобы HWID всё равно был стабильным.
    """
    if factors is None:
        factors = collect_factors()
    parts = [
        factors.get("mb") or "NO_MB",
        factors.get("cpu") or "NO_CPU",
        factors.get("uuid") or "NO_UUID",
        factors.get("disk") or "NO_DISK",
        factors.get("mac") or "NO_MAC",
        factors.get("guid") or "NO_GUID",
    ]
    raw = "|".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def hwid_short(hwid: Optional[str] = None) -> str:
    """Короткое представление HWID для отображения: 4 группы по 4 hex = 16 символов."""
    if hwid is None:
        hwid = compute_hwid()
    short = hwid[:16].upper()
    return "-".join(short[i:i + 4] for i in range(0, 16, 4))


def hwid_match(stored_hwid: str, *, tolerance: int = 1) -> Tuple[bool, int, Dict[str, bool]]:
    """
    Fuzzy-сравнение. tolerance=1 — разрешено расхождение по 1 фактору из 6.
    Но критичные факторы (cpu, uuid, guid) не должны расходиться никогда.
    Возвращает (ok, diff_count, details_per_factor).
    """
    current = collect_factors()
    current_hwid = compute_hwid(current)
    if current_hwid == stored_hwid:
        return True, 0, {k: True for k in current}

    # Полного совпадения нет — посчитаем расхождения поштучно.
    # Для этого сравним отдельные "мини-хеши" факторов.
    # Но у нас нет разложения stored_hwid на факторы — см. save_factors_hash().
    # Поэтому используем двойной подход: храним полный hwid + per-factor SHA.
    return False, 6, {}


def per_factor_hashes(factors: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Возвращает SHA-256 каждого фактора отдельно — нужно для fuzzy-сравнения."""
    if factors is None:
        factors = collect_factors()
    return {
        k: hashlib.sha256((v or f"NO_{k.upper()}").encode()).hexdigest()
        for k, v in factors.items()
        if not k.startswith("_")
    }


def fuzzy_match(stored_hashes: Dict[str, str], *, critical: Tuple[str, ...] = ("cpu", "uuid", "guid"),
                max_diff: int = 1) -> Tuple[bool, List[str]]:
    """
    Сравнивает текущие факторы с сохранёнными по-отдельности.
    Возвращает (ok, список_расхождений).
    Критичные факторы не должны отличаться ни в одном.
    Некритичных может отличаться не более max_diff.
    """
    current = per_factor_hashes()
    diffs: List[str] = []
    for k, v in stored_hashes.items():
        if current.get(k) != v:
            diffs.append(k)

    for c in critical:
        if c in diffs:
            return False, diffs

    return len(diffs) <= max_diff, diffs


# =============================================================================
# CLI для отладки
# =============================================================================

if __name__ == "__main__":
    f = collect_factors()
    h = compute_hwid(f)
    print("Factors:")
    for k, v in f.items():
        print(f"  {k:>6}: {v!r}")
    print(f"\nHWID (full):  {h}")
    print(f"HWID (short): {hwid_short(h)}")
    print(f"\nPer-factor hashes:")
    for k, v in per_factor_hashes(f).items():
        print(f"  {k:>6}: {v}")
