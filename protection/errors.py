class LicenseError(Exception):
    """Базовая ошибка лицензирования."""


class LicenseNotFoundError(LicenseError):
    """Лицензия не найдена ни в одном из источников хранения."""


class LicenseCorruptedError(LicenseError):
    """Файл лицензии повреждён / не проходит HMAC."""


class LicenseSignatureError(LicenseError):
    """Подпись Ed25519 не совпала — значит, ключ подделан или не от этого вендора."""


class LicenseExpiredError(LicenseError):
    """Срок лицензии истёк."""


class HWIDMismatchError(LicenseError):
    """HWID текущей машины не совпадает с HWID в лицензии (клонирование)."""


class ClockRollbackError(LicenseError):
    """Обнаружен перевод системных часов назад."""


class TamperError(LicenseError):
    """Обнаружена попытка вмешательства (отладчик, подмена файла, изменение exe)."""


class DeviceLimitError(LicenseError):
    """Превышено количество устройств для данного плана (POS/Mobile)."""
