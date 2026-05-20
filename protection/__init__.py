"""
Oguzon Protection Layer
=======================
Бесплатная многослойная защита сервера:
  - HWID (привязка к железу)
  - Ed25519 JWT лицензия
  - AES-256-GCM хранилище лицензии (тройное дублирование + HMAC)
  - Монотонный таймер против перевода даты
  - Anti-debug / integrity check
  - Парные сертификаты для POS и мобильных клиентов

Публичный API:
  protection.guard.enforce_license_or_die(app)  -- вызывать из main.py
  protection.device_pairing.DevicePairingService -- для POS/Mobile pairing
"""

from .guard import enforce_license_or_die, LicenseState, current_state
from .hwid import compute_hwid, hwid_short
from .errors import LicenseError, TamperError, HWIDMismatchError, LicenseExpiredError

__all__ = [
    "enforce_license_or_die",
    "LicenseState",
    "current_state",
    "compute_hwid",
    "hwid_short",
    "LicenseError",
    "TamperError",
    "HWIDMismatchError",
    "LicenseExpiredError",
]
