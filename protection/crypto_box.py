"""
AES-256-GCM + HMAC-SHA256 шифрование/валидация содержимого лицензии.

Ключ шифрования выводится из HWID через HKDF-SHA256, поэтому:
  - При клонировании на другой ПК ключ меняется -> лицензия не расшифруется
  - При подмене файла HMAC не сойдётся -> детект tamper

Структура файла license.dat:

    magic(4)   = b"OGZ1"
    version(1) = 1
    nonce(12)  = случайный
    ciphertext(N) = AES-256-GCM(plain, key, nonce, aad)
    tag(16)    = встроен в ciphertext (последние 16 байт GCM)
    hmac(32)   = HMAC-SHA256(magic+version+nonce+ciphertext, hmac_key)
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from typing import Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes

MAGIC = b"OGZ1"
VERSION = 1

# Статическая "соль вендора" — должна быть той же, что использует License Issuer.
# В production -- генерируется один раз и зашивается в код (или в constants.py).
_VENDOR_SALT = b"oguzon-cafeos-2025-vendor-salt-v1"


def _derive_keys(hwid_hex: str) -> Tuple[bytes, bytes]:
    """
    Выводит 2 ключа из HWID:
      - AES-256 ключ (32 байта) для шифрования payload
      - HMAC-SHA256 ключ (32 байта) для валидации контейнера
    """
    ikm = bytes.fromhex(hwid_hex)
    # Два раунда HKDF с разными info
    aes_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_VENDOR_SALT,
        info=b"oguzon-license-aes-key",
    ).derive(ikm)
    hmac_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_VENDOR_SALT,
        info=b"oguzon-license-hmac-key",
    ).derive(ikm)
    return aes_key, hmac_key


def encrypt(plaintext: bytes, hwid_hex: str, *, aad: bytes = b"") -> bytes:
    aes_key, hmac_key = _derive_keys(hwid_hex)
    nonce = secrets.token_bytes(12)
    aead = AESGCM(aes_key)
    ct = aead.encrypt(nonce, plaintext, aad)
    body = MAGIC + bytes([VERSION]) + nonce + ct
    tag = hmac.new(hmac_key, body, hashlib.sha256).digest()
    return body + tag


def decrypt(blob: bytes, hwid_hex: str, *, aad: bytes = b"") -> bytes:
    if len(blob) < 4 + 1 + 12 + 16 + 32:
        raise ValueError("blob too short")
    if blob[:4] != MAGIC:
        raise ValueError("bad magic")
    version = blob[4]
    if version != VERSION:
        raise ValueError(f"unsupported version {version}")
    body = blob[:-32]
    tag = blob[-32:]

    aes_key, hmac_key = _derive_keys(hwid_hex)
    expected = hmac.new(hmac_key, body, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise ValueError("HMAC mismatch — file tampered or wrong HWID")

    nonce = body[5:17]
    ct = body[17:]
    aead = AESGCM(aes_key)
    return aead.decrypt(nonce, ct, aad)
