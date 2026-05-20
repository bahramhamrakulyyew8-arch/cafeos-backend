"""
Self-integrity check.

Идея:
  - После сборки (Nuitka) post-build скрипт считает SHA-256 от .exe и зашивает его
    в файл ``integrity.dat`` рядом с exe (зашифрованный AES статическим ключом).
  - При запуске читаем .exe целиком (минус сам integrity.dat), считаем SHA-256,
    сравниваем. Несовпадение -> tamper.

Также проверяем, что критичные DLL/pyd рядом с exe не модифицировались
(``protection_license.pyd`` и т. п.).
"""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Dict, Optional

from . import crypto_box

_INTEGRITY_FILE = "integrity.dat"
_INTEGRITY_KEY_HWID = "00" * 32  # статический "псевдо-HWID" для интегрити-файла,
                                  # чтобы он шифровался независимо от лицензии.


def _exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _exe_path() -> Optional[Path]:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_baseline(targets: Dict[str, Path]) -> None:
    """
    Вызывается post-build скриптом.
    targets: {"server.exe": Path("server.exe"), "protection_license.pyd": Path(...), ...}
    """
    import json
    base = {name: file_sha256(p) for name, p in targets.items() if p.exists()}
    blob = crypto_box.encrypt(json.dumps(base, separators=(",", ":")).encode(), _INTEGRITY_KEY_HWID)
    (_exe_dir() / _INTEGRITY_FILE).write_bytes(blob)


def verify() -> Optional[str]:
    """
    Возвращает None если всё ок, иначе сообщение об ошибке.
    При запуске из исходников (не frozen) -- пропускаем проверку.
    """
    exe = _exe_path()
    if exe is None:
        return None  # development mode

    intf = _exe_dir() / _INTEGRITY_FILE
    if not intf.exists():
        return None  # baseline not stamped yet

    try:
        import json
        baseline = json.loads(crypto_box.decrypt(intf.read_bytes(), _INTEGRITY_KEY_HWID).decode())
    except Exception as e:
        return f"integrity baseline corrupted: {e}"

    for name, expected in baseline.items():
        target = _exe_dir() / name
        if not target.exists():
            return f"integrity: missing file {name}"
        actual = file_sha256(target)
        if actual.lower() != expected.lower():
            return f"integrity: hash mismatch for {name}"

    return None
