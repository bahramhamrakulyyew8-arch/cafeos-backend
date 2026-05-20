"""
Парные сертификаты для POS / Mobile / Desktop клиентов.

Логика:
  1. Сервер при первом запуске генерирует свою серверную пару Ed25519
     (server_key.pem -- приватный, server_pub.pem -- публичный).
  2. Клиент при первом запуске генерирует pairing PIN (4 цифры) и шлёт
     POST /api/devices/pair {pin, device_type, hwid_short, name}.
  3. Сервер показывает ожидающие запросы админу в UI; админ подтверждает.
  4. Сервер выдаёт клиенту device_token (Ed25519 JWT, подписан server_key).
  5. Клиент сохраняет токен и шлёт его в каждом запросе как Bearer.

Лимиты по плану лицензии:
  - max_pos устройств одновременно может быть подключено к серверу.
  - Если лимит превышен -- новое pairing отклоняется с message "limit exceeded".
"""
from __future__ import annotations

import base64
import json
import secrets
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


SERVER_KEY_FILE = "server_pairing_key.pem"


def _server_key_path() -> Path:
    import sys
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / SERVER_KEY_FILE
    return Path(__file__).resolve().parent.parent / SERVER_KEY_FILE


def get_or_create_server_key() -> Ed25519PrivateKey:
    p = _server_key_path()
    if p.exists():
        return serialization.load_pem_private_key(p.read_bytes(), password=None)  # type: ignore
    sk = Ed25519PrivateKey.generate()
    p.write_bytes(
        sk.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return sk


def server_public_key_bytes() -> bytes:
    sk = get_or_create_server_key()
    return sk.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass
class DeviceToken:
    device_id: str
    device_type: str  # "pos" | "mobile" | "desktop"
    name: str
    issued_at: int
    expires_at: int

    def to_dict(self) -> dict:
        return asdict(self)


def issue_device_token(*, device_id: str, device_type: str, name: str,
                       ttl_seconds: int = 365 * 86400) -> str:
    sk = get_or_create_server_key()
    now = int(time.time())
    payload = DeviceToken(
        device_id=device_id, device_type=device_type, name=name,
        issued_at=now, expires_at=now + ttl_seconds,
    ).to_dict()
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    sig = sk.sign(body.encode("ascii"))
    return f"{body}.{_b64e(sig)}"


def verify_device_token(token: str) -> Optional[DeviceToken]:
    try:
        body_b64, sig_b64 = token.split(".")
        sk = get_or_create_server_key()
        pk = sk.public_key()
        pk.verify(_b64d(sig_b64), body_b64.encode("ascii"))
        d = json.loads(_b64d(body_b64))
        if int(d.get("expires_at", 0)) < int(time.time()):
            return None
        return DeviceToken(**d)
    except Exception:
        return None


# =============================================================================
# Учёт устройств (in-memory + persisted JSON)
# =============================================================================

@dataclass
class DeviceRecord:
    device_id: str
    device_type: str
    name: str
    hwid_short: str
    paired_at: int
    last_seen: int
    revoked: bool = False


class DeviceRegistry:
    """Хранит список спаренных устройств в JSON рядом с серверным ключом."""

    def __init__(self, path: Optional[Path] = None):
        self.path = path or (_server_key_path().parent / "paired_devices.json")
        self._cache: Dict[str, DeviceRecord] = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._cache = {k: DeviceRecord(**v) for k, v in raw.items()}
            except Exception:
                self._cache = {}

    def _save(self) -> None:
        try:
            self.path.write_text(
                json.dumps({k: asdict(v) for k, v in self._cache.items()},
                          ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def register(self, *, device_type: str, name: str, hwid_short: str) -> DeviceRecord:
        device_id = secrets.token_hex(16)
        rec = DeviceRecord(
            device_id=device_id, device_type=device_type, name=name,
            hwid_short=hwid_short, paired_at=int(time.time()),
            last_seen=int(time.time()),
        )
        self._cache[device_id] = rec
        self._save()
        return rec

    def revoke(self, device_id: str) -> bool:
        rec = self._cache.get(device_id)
        if not rec:
            return False
        rec.revoked = True
        self._save()
        return True

    def touch(self, device_id: str) -> None:
        rec = self._cache.get(device_id)
        if rec:
            rec.last_seen = int(time.time())
            self._save()

    def list_active(self, device_type: Optional[str] = None) -> List[DeviceRecord]:
        out = [r for r in self._cache.values() if not r.revoked]
        if device_type:
            out = [r for r in out if r.device_type == device_type]
        return out

    def count_active(self, device_type: str) -> int:
        return len(self.list_active(device_type))


# Singleton
_registry: Optional[DeviceRegistry] = None


def registry() -> DeviceRegistry:
    global _registry
    if _registry is None:
        _registry = DeviceRegistry()
    return _registry


# =============================================================================
# Лимиты из лицензии
# =============================================================================

def can_pair(device_type: str) -> tuple[bool, str]:
    """
    Проверяет лимиты по лицензии.

    Логика:
      - device_type ∈ {"pos", "mobile"} считаются вместе как "терминалы"
        и сравниваются с max_terminals.
      - device_type == "desktop" сравнивается с max_desktop отдельно.
    """
    from .guard import current_state
    state = current_state()
    if state is None:
        return False, "license not loaded"

    reg = registry()

    if device_type == "desktop":
        current = reg.count_active("desktop")
        limit = state.payload.max_desktop
        if current >= limit:
            return False, f"limit exceeded for desktop: {current}/{limit}"
        return True, "ok"

    if device_type in ("pos", "mobile"):
        # Считаем POS + Mobile вместе как "терминалы"
        current = reg.count_active("pos") + reg.count_active("mobile")
        limit = state.payload.max_terminals
        if current >= limit:
            return False, f"limit exceeded for terminals (pos+mobile): {current}/{limit}"
        return True, "ok"

    return False, f"unknown device_type: {device_type}"
