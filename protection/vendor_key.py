"""
Публичный ключ вендора (Ed25519) — вшит в код сервера.

Этот файл генерируется один раз скриптом `tools/keygen/generate_keys.py`.
Приватный ключ хранится только у вас и НИКОГДА не попадает в установщик.

ВАЖНО: при первом использовании замените значение VENDOR_PUBLIC_KEY_PEM
на свой реальный публичный ключ. Текущее значение -- placeholder и не работает
с реальными лицензиями.
"""

# REPLACE ME -- run `python tools/keygen/generate_keys.py` and paste the public key here
VENDOR_PUBLIC_KEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAYZpTac56vrUc7yOHDhVXjJIIks/K9DYJfUXEeZ7glQA=
-----END PUBLIC KEY-----
"""
