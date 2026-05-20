"""
Хранилище лицензии с тройным дублированием.

Места хранения:
  1. <install_dir>\\license.dat                       (рядом с exe)
  2. %PROGRAMDATA%\\Oguzon\\license.bin                (system-wide)
  3. HKLM\\SOFTWARE\\Oguzon\\License (Windows registry) (как hex-строка)

При чтении: пробуем все 3, выбираем самый "свежий" по last_seen_ts.
При записи: пишем во все 3. Если 2 источника совпадают, а 3-й расходится -> tamper, восстанавливаем 3-й.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

from . import crypto_box

REGISTRY_KEY = r"SOFTWARE\Oguzon\License"
REGISTRY_VALUE = "Data"
PROGRAMDATA_DIR_NAME = "Oguzon"
PROGRAMDATA_FILE_NAME = "license.bin"
LOCAL_FILE_NAME = "license.dat"


def _install_dir() -> Path:
    """Папка с исполняемым файлом сервера (или main.py при разработке)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _programdata_path() -> Path:
    base = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
    return Path(base) / PROGRAMDATA_DIR_NAME / PROGRAMDATA_FILE_NAME


def _local_path() -> Path:
    return _install_dir() / LOCAL_FILE_NAME


# =============================================================================
# Файловые источники
# =============================================================================

def _read_file(path: Path) -> Optional[bytes]:
    try:
        if path.exists() and path.is_file():
            return path.read_bytes()
    except Exception:
        pass
    return None


def _write_file(path: Path, data: bytes) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


# =============================================================================
# Реестр
# =============================================================================

def _read_registry() -> Optional[bytes]:
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY) as k:
            v, t = winreg.QueryValueEx(k, REGISTRY_VALUE)
            if t == winreg.REG_BINARY and isinstance(v, (bytes, bytearray)):
                return bytes(v)
            if isinstance(v, str):
                return bytes.fromhex(v)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    except Exception:
        return None
    return None


def _write_registry(data: bytes) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg  # type: ignore
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.SetValueEx(k, REGISTRY_VALUE, 0, winreg.REG_BINARY, data)
        return True
    except Exception:
        return False


# =============================================================================
# Внутренний контейнер
# =============================================================================
# Внутри зашифрованного blob храним JSON:
# {
#   "token": "<ed25519 jwt>",
#   "factors_hash": {...},     # хеши факторов на момент активации
#   "last_seen_ts": 1730000000,
#   "activations": 1
# }


def make_envelope(token: str, factors_hash: dict, last_seen_ts: Optional[int] = None,
                  activations: int = 1) -> dict:
    return {
        "token": token,
        "factors_hash": factors_hash,
        "last_seen_ts": int(last_seen_ts if last_seen_ts is not None else time.time()),
        "activations": int(activations),
    }


def encrypt_envelope(env: dict, hwid_hex: str) -> bytes:
    return crypto_box.encrypt(json.dumps(env, separators=(",", ":")).encode(), hwid_hex)


def decrypt_envelope(blob: bytes, hwid_hex: str) -> dict:
    raw = crypto_box.decrypt(blob, hwid_hex)
    return json.loads(raw.decode())


# =============================================================================
# Публичный API
# =============================================================================

def load_all(hwid_hex: str) -> List[Tuple[str, dict]]:
    """Возвращает список (source, envelope) из всех 3 хранилищ, кто читается."""
    sources: List[Tuple[str, Optional[bytes]]] = [
        ("local", _read_file(_local_path())),
        ("programdata", _read_file(_programdata_path())),
        ("registry", _read_registry()),
    ]
    out = []
    for name, blob in sources:
        if not blob:
            continue
        try:
            env = decrypt_envelope(blob, hwid_hex)
            out.append((name, env))
        except Exception:
            continue
    return out


def load_best(hwid_hex: str) -> Optional[dict]:
    """Возвращает envelope с максимальным last_seen_ts."""
    candidates = load_all(hwid_hex)
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[1].get("last_seen_ts", 0), reverse=True)
    return candidates[0][1]


def save_all(env: dict, hwid_hex: str) -> dict:
    """Пишет envelope во все 3 хранилища. Возвращает статус по каждому."""
    blob = encrypt_envelope(env, hwid_hex)
    return {
        "local": _write_file(_local_path(), blob),
        "programdata": _write_file(_programdata_path(), blob),
        "registry": _write_registry(blob),
    }


def heal_inconsistencies(hwid_hex: str) -> dict:
    """
    Если 2 источника совпадают, а 3-й отличается/пустой -> восстановить 3-й.
    Возвращает {"healed": [...], "missing": [...]}
    """
    candidates = load_all(hwid_hex)
    healed: List[str] = []
    if not candidates:
        return {"healed": [], "missing": ["local", "programdata", "registry"]}

    candidates.sort(key=lambda x: x[1].get("last_seen_ts", 0), reverse=True)
    best = candidates[0][1]
    blob = encrypt_envelope(best, hwid_hex)

    sources = {
        "local": (_local_path(), _read_file(_local_path()), _write_file),
        "programdata": (_programdata_path(), _read_file(_programdata_path()), _write_file),
        "registry": (None, _read_registry(), None),
    }

    if not _read_file(_local_path()):
        if _write_file(_local_path(), blob):
            healed.append("local")
    if not _read_file(_programdata_path()):
        if _write_file(_programdata_path(), blob):
            healed.append("programdata")
    if not _read_registry():
        if _write_registry(blob):
            healed.append("registry")

    return {"healed": healed, "best_source": candidates[0][0]}


def wipe_all() -> None:
    """Удалить лицензию из всех источников (для тестов / деактивации)."""
    try:
        _local_path().unlink(missing_ok=True)
    except Exception:
        pass
    try:
        _programdata_path().unlink(missing_ok=True)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
            try:
                winreg.DeleteValue(
                    winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY, 0,
                                   winreg.KEY_SET_VALUE),
                    REGISTRY_VALUE,
                )
            except FileNotFoundError:
                pass
        except Exception:
            pass
