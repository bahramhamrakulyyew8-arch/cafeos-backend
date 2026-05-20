"""
Ed25519-подписанный лицензионный токен (JWT-подобный, но проще).

Формат:  base64url(header).base64url(payload).base64url(signature)

Header:  {"alg":"EdDSA","typ":"OGZLIC","v":1}
Payload:
{
  "license_id":  "uuid",
  "client":      "Cafe XYZ",
  "hwid":        "<sha256 hex>",       # к какому HWID привязана лицензия
  "factors":     {"mb":"...", ...},    # хеши факторов для fuzzy-match
  "issued_at":   1730000000,
  "expires_at":  1733800000 | null,    # null = lifetime
  "plan":        "trial_10d" | "month" | "3month" | "6month" | "year" | "lifetime",
  "max_pos":     5,
  "max_mobile":  20,
  "max_desktop": 2,
  "features":    ["pos","mobile","reports"],
  "nonce":       "<random>"            # против повторного использования
}

Подпись: Ed25519 приватным ключом вендора.
Публичный ключ вшит в сервер (см. vendor_key.py).
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives import serialization


# =============================================================================
# Базовые b64url утилиты
# =============================================================================

def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


# =============================================================================
# Payload
# =============================================================================

PLAN_DURATIONS = {
    "trial_10d": 10 * 86400,
    "month": 30 * 86400,
    "3month": 90 * 86400,
    "6month": 180 * 86400,
    "year": 365 * 86400,
    "lifetime": None,
}


@dataclass
class LicensePayload:
    """
    Структура лицензии.

    max_terminals -- общее количество терминалов (кассы POS + мобильные
                     устройства официантов). Считается как сумма всех
                     спаренных устройств типа "pos" и "mobile".
    max_desktop   -- количество администраторских десктопов (для владельца,
                     управляющего, бухгалтера).
    """
    license_id: str
    client: str
    hwid: str
    factors: Dict[str, str]
    issued_at: int
    expires_at: Optional[int]
    plan: str
    max_terminals: int
    max_desktop: int
    features: List[str]
    nonce: str

    # --- alias-свойства для обратной совместимости ---
    @property
    def max_pos(self) -> int:
        return self.max_terminals

    @property
    def max_mobile(self) -> int:
        return self.max_terminals

    def to_dict(self) -> Dict[str, Any]:
        return {
            "license_id": self.license_id,
            "client": self.client,
            "hwid": self.hwid,
            "factors": self.factors,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "plan": self.plan,
            "max_terminals": self.max_terminals,
            "max_desktop": self.max_desktop,
            "features": self.features,
            "nonce": self.nonce,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "LicensePayload":
        # Поддержка старых токенов с max_pos/max_mobile
        if "max_terminals" in d:
            max_terminals = int(d["max_terminals"])
        else:
            max_terminals = max(int(d.get("max_pos", 5)), int(d.get("max_mobile", 20)))

        return cls(
            license_id=d["license_id"],
            client=d["client"],
            hwid=d["hwid"],
            factors=d.get("factors", {}),
            issued_at=int(d["issued_at"]),
            expires_at=int(d["expires_at"]) if d.get("expires_at") is not None else None,
            plan=d["plan"],
            max_terminals=max_terminals,
            max_desktop=int(d.get("max_desktop", 2)),
            features=list(d.get("features", [])),
            nonce=d["nonce"],
        )

    def is_expired(self, now_ts: Optional[int] = None) -> bool:
        if self.expires_at is None:
            return False
        now = now_ts if now_ts is not None else int(time.time())
        return now > self.expires_at

    def days_remaining(self, now_ts: Optional[int] = None) -> Optional[int]:
        if self.expires_at is None:
            return None
        now = now_ts if now_ts is not None else int(time.time())
        return max(0, (self.expires_at - now) // 86400)


# =============================================================================
# Подпись / проверка
# =============================================================================

_HEADER = {"alg": "EdDSA", "typ": "OGZLIC", "v": 1}


def sign_token(payload: LicensePayload, private_key_pem: bytes) -> str:
    """Используется License Issuer'ом у вендора."""
    sk = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(sk, Ed25519PrivateKey):
        raise TypeError("private key must be Ed25519")

    header_b64 = _b64e(json.dumps(_HEADER, separators=(",", ":"), sort_keys=True).encode())
    payload_b64 = _b64e(
        json.dumps(payload.to_dict(), separators=(",", ":"), sort_keys=True).encode()
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = sk.sign(signing_input)
    return f"{header_b64}.{payload_b64}.{_b64e(sig)}"


def verify_token(token: str, public_key_pem: bytes) -> LicensePayload:
    """Вызывается сервером при старте. Возвращает payload или кидает исключение."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise ValueError("malformed token")

    header_b64, payload_b64, sig_b64 = parts
    header = json.loads(_b64d(header_b64))
    if header.get("alg") != "EdDSA" or header.get("typ") != "OGZLIC":
        raise ValueError("bad header")

    pk = serialization.load_pem_public_key(public_key_pem)
    if not isinstance(pk, Ed25519PublicKey):
        raise TypeError("public key must be Ed25519")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        pk.verify(_b64d(sig_b64), signing_input)
    except InvalidSignature:
        raise ValueError("signature mismatch")

    payload_dict = json.loads(_b64d(payload_b64))
    return LicensePayload.from_dict(payload_dict)
